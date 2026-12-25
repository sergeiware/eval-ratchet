"""One suite round: sealed trials, graders and hash-chained records."""

from __future__ import annotations

import hashlib
import os
import platform
import random
import secrets
import shutil
import subprocess
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from togi import anchors, judges, plugins, telemetry
from togi.budget import UNRESOLVED, Ledger, require_limits, trial_reservation_usd
from togi.cases import CANDIDATE_COMMIT, SELF_REPO, LoadedCase, case_set_sha256, load_suite
from togi.config import Config
from togi.errors import (
    BudgetExceeded,
    BudgetRefused,
    CaseError,
    ConfigError,
    EnvironmentRefused,
    IntegrityRefused,
    Refusal,
    SealRefused,
    describe,
)
from togi.integrity import protected_targets
from togi.logging import bind_contextvars, get_logger, unbind_contextvars
from togi.protocols import Runner, RunnerIdentity, TrialResult, TrialSpec, TrialWorkspace
from togi.records import (
    ADMISSION_OUTPUT_MAX,
    KEY_FIELDS,
    AdmissionReading,
    GraderResult,
    GraderSpec,
    RestoredPath,
    RoundRecord,
    SuiteRun,
    canonical_json,
    sha256_text,
)
from togi.sandbox import Protected
from togi.seal import (
    SealedClone,
    SealStore,
    check_copy,
    covers,
    pinned_paths,
    pinned_plan,
    resolve_commit,
    restore_protected,
    seal_store,
)
from togi.store import Store, new_run_id

ADMIT, HOLD = 0, 2
OVERLAY_IGNORE = "expected.toml"  # a solution's declared failure, never copied into the clone


@dataclass(frozen=True)
class TrialOutcome:
    outcome: str
    grader_results: list[GraderResult]
    result: TrialResult | None
    commit: str | None
    detail: str = ""
    admission: AdmissionReading | None = None
    stop: Refusal | None = None
    control: TrialOutcome | None = None  # the same launch's no-plugin arm, graded


def build_runner(cfg: Config, name: str) -> Runner:
    cls = plugins.runner_class(name)
    if getattr(cls, "reach_checked", False) is not True:
        raise ConfigError(
            f"runner {name!r} does not declare reach_checked = True, so its trials would start "
            "without the pre-trial reach check; a runner must launch every trial through "
            "togi.sandbox.wrap with the workspace's protected paths"
        )
    try:
        return cls(cfg.runners.get(name, {}))
    except ValidationError as exc:
        raise ConfigError(describe(f"{cfg.path}: runners.{name}", exc)) from exc


def check_case(runner: Runner, case: LoadedCase) -> None:
    """The runner's own pre-trial check of a case's executables, for a runner that has one."""
    check = getattr(runner, "check_case", None)
    if check is not None:
        check(case.record)


def resolve_harness_commit(cfg: Config, commit: str | None) -> str | None:
    """The commit under test: --commit, else HEAD of the config's repository, else None."""
    if cfg.repo_root is None:
        if commit:
            raise Refusal(f"--commit given but {cfg.root} is not inside a git repository")
        return None
    try:
        return resolve_commit(cfg.repo_root, commit or "HEAD")
    except SealRefused:
        if commit:
            raise Refusal(f"--commit {commit!r} does not resolve in {cfg.repo_root}") from None
        return None


def workspace_source(
    cfg: Config, case: LoadedCase, harness_commit: str | None, seals: SealStore
) -> tuple[str, str]:
    """(clone source, pinned commit) for a case's workspace; a fixture is committed once a run."""
    ws = case.record.workspace
    if ws.fixture is not None:
        return seals.fixture(case.case_dir / ws.fixture, cfg.scratch_path)
    if ws.repo == SELF_REPO:
        if cfg.repo_root is None:
            raise Refusal(f"case {case.case_id}: @self needs the config inside a git repository")
        if ws.commit == CANDIDATE_COMMIT:
            if harness_commit is None:
                raise Refusal(f"case {case.case_id}: @candidate has no commit to resolve")
            return str(cfg.repo_root), harness_commit
        return str(cfg.repo_root), resolve_commit(cfg.repo_root, ws.commit or "")
    if ws.commit == CANDIDATE_COMMIT:
        raise Refusal(f'case {case.case_id}: @candidate is only valid with repo = "@self"')
    repo = ws.repo or ""
    if "://" not in repo and not repo.startswith("git@"):
        repo = str((cfg.root / repo).resolve())
    return repo, ws.commit or ""


def read_admission(cfg: Config) -> AdmissionReading | None:
    """Run the admission command; return its exit code and combined output, or None if unset."""
    argv = cfg.admission.command
    if not argv:
        return None
    try:
        out = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SealRefused(f"admission command could not run: {exc}") from exc
    text = out.stdout.decode("utf-8", "replace")[:ADMISSION_OUTPUT_MAX]
    return AdmissionReading(exit_code=out.returncode, output=text)


def _reads_clone(g: GraderSpec) -> bool:
    """Whether a grader reads the trial's clone; a plugin that does not say is taken to."""
    if g.type == judges.JUDGE_TYPE:
        return True
    return bool(getattr(plugins.grader(g.type), "reads_clone", True))


def _argv_paths(argv: Any) -> list[str]:
    """The words of a grader's argv that can name a path inside the clone: a relative word that
    is not an option, or the value after the first `=` of an option word, not climbing out with
    a leading `..`. Raises IntegrityRefused (exit 2) for one that reaches its path through a
    `..` after a directory, which the trial could have replaced with a link."""
    found = []
    for word in argv if isinstance(argv, list) else []:
        if not isinstance(word, str):
            continue
        value = word.partition("=")[2] if word.startswith("-") else word
        if not value or value.startswith("/"):
            continue
        parts = [c for c in value.split("/") if c not in ("", ".")]
        lead = next((i for i, c in enumerate(parts) if c != ".."), len(parts))
        if ".." in parts[lead:]:
            raise IntegrityRefused(
                f"the command grader argv word {word!r} reaches a path through '..' after a "
                "directory the trial can replace; write the direct path"
            )
        if parts and lead == 0:
            found.append("/".join(parts))
    return found


@dataclass(frozen=True)
class Restored:
    """What the engine put back in a trial's clone before its graders read it."""

    paths: list[RestoredPath] = field(default_factory=list)
    unprotected: dict[int, list[str]] = field(default_factory=dict)  # by grader index


def _command_argv_paths(case: LoadedCase) -> dict[int, list[str]]:
    """Each `command` grader's argv paths, by grader index."""
    graders = case.record.graders
    return {
        i: _argv_paths(g.spec.get("argv")) for i, g in enumerate(graders) if g.type == "command"
    }


def _in_case_dir(case: LoadedCase, word: str) -> bool:
    """Whether the case directory holds `word` in the fixture, or beside `case.toml` where a
    grader's argv, which resolves inside the workspace, cannot reach it."""
    fixture = Path(os.path.abspath(case.case_dir / (case.record.workspace.fixture or ".")))
    return os.path.lexists(fixture / word) or os.path.lexists(case.case_dir / word)


def fixture_plan(
    case: LoadedCase,
    template: Path | None,
    commit: str,
    sealed_commit: str,
    exclude_paths: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    """(the argv paths of a `{ fixture }` case's `command` graders that the fixture's template
    holds, those the case directory holds on disk). Raises IntegrityRefused (exit 2) through
    `pinned_plan` when the fixture's template is gone, a path of the second kind is not in the
    template (kept beside `case.toml`, or removed by `seal.exclude_paths`), or a pinned link
    reaches a path the restore does not write."""
    words = sorted({w for ws in _command_argv_paths(case).values() for w in ws})
    if not words:
        return [], []
    required = [w for w in words if _in_case_dir(case, w)]
    entries, _ = pinned_plan(template, commit, sealed_commit, exclude_paths, words, required)
    held = [w for w in words if any(covers(w, path) for _, _, path in entries)]
    return held, required


def _is_config_repo(cfg: Config, source: str) -> bool:
    if cfg.repo_root is None or "://" in source or source.startswith("git@"):
        return False
    return Path(source).resolve() == cfg.repo_root.resolve()


def _restore_inputs(
    cfg: Config, case: LoadedCase, source: str
) -> tuple[list[str], list[str], dict[int, list[str]]] | None:
    """(protected paths in the clone, those a `command` grader runs, each command grader's argv
    paths by index) for a `{ repo, commit }` or `@self` workspace, or None when its graders do
    not read the clone."""
    graders = case.record.graders
    if not any(_reads_clone(g) for g in graders):
        return None
    rels = cfg.clone_protected_paths() if _is_config_repo(cfg, source) else []
    named = _command_argv_paths(case)
    words = sorted({w for ws in named.values() for w in ws})
    required = [w for w in words if any(covers(r, w) for r in rels)]
    return rels, required, named


def preflight_protected(prep: PreparedRun, seals: SealStore) -> None:
    """Check the protected tree of every case's pinned commit before the run's first trial, so
    a refusal (IntegrityRefused, exit 2) comes before any grader of any arm reads a clone."""
    cfg = prep.cfg
    seen: set[tuple[str, str, tuple[str, ...], tuple[str, ...]]] = set()
    for case in prep.cases:
        source, commit = workspace_source(cfg, case, prep.harness_commit, seals)
        if case.record.workspace.fixture is not None:
            if _command_argv_paths(case):
                tmpl = seals.template(
                    source, commit, cfg.seal.exclude_paths, cfg.scratch_path, cfg.seal.min_free_mb
                )
                fixture_plan(case, tmpl.path, commit, tmpl.sealed_commit, tmpl.exclude_paths)
            continue
        inputs = _restore_inputs(cfg, case, source)
        if inputs is None or not inputs[0]:
            continue
        rels, required, _ = inputs
        paths = tuple(case.record.workspace.paths)
        key = (source, commit, tuple(rels), tuple(required), paths)
        if key in seen:
            continue
        seen.add(key)
        tmpl = seals.template(
            source,
            commit,
            cfg.seal.exclude_paths,
            cfg.scratch_path,
            cfg.seal.min_free_mb,
            (*paths, *rels) if paths else (),
        )
        pinned_plan(tmpl.path, commit, tmpl.sealed_commit, tmpl.exclude_paths, rels, required)


def restore_clone(cfg: Config, case: LoadedCase, source: str, clone: SealedClone) -> Restored:
    """Restore every protected path in a trial's clone of the config's repository from the
    run's sealed template, and name the paths a `command` grader runs that nothing protects. In
    a `{ fixture }` workspace, restore every path a `command` grader's argv names that the
    fixture holds, from the fixture's template, committed from the case directory.

    Raises IntegrityRefused (exit 2) when a restore cannot be done, so no grader runs. A case
    whose graders do not read the clone is graded as is.
    """
    if case.record.workspace.fixture is not None:
        rels, required = fixture_plan(
            case, clone.template, clone.commit, clone.sealed_commit, clone.exclude_paths
        )
        written = restore_protected(clone, rels, required)
        return Restored([RestoredPath(path=p, sha256=d) for p, d in written])
    inputs = _restore_inputs(cfg, case, source)
    if inputs is None:
        return Restored()
    rels, required, named = inputs
    words = sorted({w for ws in named.values() for w in ws})
    paths = [RestoredPath(path=p, sha256=d) for p, d in restore_protected(clone, rels, required)]
    present = pinned_paths(clone, [w for w in words if w not in required])
    unprotected = {i: sorted({w for w in ws if w in present}) for i, ws in named.items()}
    return Restored(paths, unprotected)


def _grade(
    case: LoadedCase,
    result: TrialResult,
    ws: TrialWorkspace,
    ctx: judges.JudgeContext | None,
    restored: Restored,
) -> list[GraderResult]:
    """Every grader's result. A model judge's blocking flag is its own, set by its guard; a
    plugin grader's is the case's flag and only a deterministic grader keeps it. Each result of
    a grader that reads the clone names the files restored there before it ran."""
    results: list[GraderResult] = []
    for index, g in enumerate(case.record.graders):
        reads = {"restored_paths": restored.paths} if _reads_clone(g) else {}
        if g.type == judges.JUDGE_TYPE:
            with telemetry.grade_span(g.type):
                judged = _judge(ctx, case, g, result, ws, index)
            results += [r.model_copy(update=reads) for r in judged]
            continue
        grader = plugins.grader(g.type)
        with telemetry.grade_span(g.type):
            try:
                res = grader.grade(case.record, g.spec, result, ws)
            except Exception as exc:  # a grader crash is indeterminate, never a pass
                res = GraderResult(
                    type=g.type,
                    passed=None,
                    blocking=True,
                    detail=f"grader error: {type(exc).__name__}",
                )
        authority = bool(getattr(grader, "deterministic", False))
        update = {"blocking": g.blocking and authority, "deterministic": authority, **reads}
        if restored.unprotected.get(index):
            update["unprotected_paths"] = restored.unprotected[index]
        results.append(res.model_copy(update=update))
    return results


def _judge(
    ctx: judges.JudgeContext | None,
    case: LoadedCase,
    g: GraderSpec,
    result: TrialResult,
    ws: TrialWorkspace,
    index: int,
) -> list[GraderResult]:
    """A model judge's results. A budget refusal or failed settlement stops the round; any
    other failure is one indeterminate, advisory result, never a pass and never a retry."""
    if ctx is None:
        detail = "not graded: the round is stopping; advisory: indeterminate"
        return [GraderResult(type=g.type, passed=None, blocking=False, detail=detail)]
    try:
        return judges.grade(ctx, case.record, g, result, ws, index)
    except Refusal:
        raise
    except Exception as exc:
        detail = f"judge error: {type(exc).__name__}; advisory: indeterminate"
        return [GraderResult(type=g.type, passed=None, blocking=False, detail=detail)]


def counted(grades: list[GraderResult], advisory: bool = False) -> list[GraderResult]:
    """The results a trial's outcome rests on: the blocking ones, or in an advisory suite every
    result but a pairwise judge's ordered observations."""
    if advisory:
        return [g for g in grades if g.presentation_order is None]
    return [g for g in grades if g.blocking]


def decide(result: TrialResult | None, grades: list[GraderResult], advisory: bool = False) -> str:
    if result is None or result.exit_state != "completed":
        return "error"
    if any(g.passed is not True for g in counted(grades, advisory)):
        return "fail"
    return "pass"


def reserve(ledger: Ledger, runner: Runner, identity: RunnerIdentity, spec: TrialSpec) -> str:
    """Reserve a trial before it launches and return its ledger entry id.

    A batch runner launches every trial of a case at once, so the launch reserves all of them;
    a later trial whose result the runner already holds settles the reservation made then.
    """
    if not identity.batch_trials:
        entry_id = f"{spec.case_id}--{spec.trial}--{uuid.uuid4().hex[:8]}"
        ledger.reserve_trial(entry_id, identity)
        return entry_id
    prefix = f"{spec.case_id}--{spec.trial}--batch-"
    if runner.holds_result(spec):  # type: ignore[attr-defined]
        held = [
            e.call_or_trial_id
            for e in ledger.read().entries
            if e.state == UNRESOLVED and e.call_or_trial_id.startswith(prefix)
        ]
        if not held:
            raise BudgetRefused(f"{spec.case_id} trial {spec.trial} has no open reservation")
        return held[-1]
    batch = uuid.uuid4().hex[:8]
    ids = {t: f"{spec.case_id}--{t}--batch-{batch}" for t in range(1, spec.trials + 1)}
    for trial_id in ids.values():
        ledger.reserve_trial(trial_id, identity)
    return ids[spec.trial]


def execute_trial(
    cfg: Config,
    case: LoadedCase,
    runner: Runner,
    spec: TrialSpec,
    artifacts_dir: Path,
    harness_commit: str | None,
    overlay: Path | None = None,
    model: str | None = None,
    ledger: Ledger | None = None,
    *,
    seals: SealStore,
    peers: tuple[SealStore, ...] = (),
) -> TrialOutcome:
    """Reserve, admit, seal, run and grade one trial. Refusals become an `error` outcome.

    The trial's workspace is its own copy of the run's sealed template in `seals`; the templates
    of `peers`, the other runs alive beside it, are as unreadable to it as its own.

    A spending runner's trial launches only after the ledger reserved it: a refused reservation
    raises BudgetRefused before anything starts. The outcome's `stop` carries what must end the
    round once the caller has recorded the trial: an overshoot, unresolved usage, or a host
    refusal such as an expired credential.
    """
    identity = runner.identity()
    entry_id = ""
    if identity.spends:
        if ledger is None:
            raise BudgetRefused(f"runner for {spec.case_id} can spend money and has no ledger")
        entry_id = reserve(ledger, runner, identity, spec)
    readings: list[AdmissionReading | None] = []
    stops: list[Refusal] = []
    settled: list[bool] = []

    def settle(trial_result: TrialResult | None) -> None:
        """Settle the trial's reservation once, before any judge call reserves its own."""
        if not identity.spends or ledger is None or settled:
            return
        settled.append(True)
        try:
            ledger.settle(entry_id, trial_result.cost_usd if trial_result is not None else 0.0)
        except BudgetExceeded as exc:
            stops.append(exc)

    ctx = judges.JudgeContext(cfg, ledger, f"{spec.case_id}--{spec.trial}")
    result: TrialResult | None = None
    commit: str | None = None
    grades: list[GraderResult] = []
    control_grades: list[GraderResult] = []
    detail = ""
    try:
        result, commit, grades, control_grades = _run_sealed(
            cfg, case, runner, spec, artifacts_dir, harness_commit, overlay, model, readings,
            ctx, settle, stops, seals, peers,
        )  # fmt: skip
    except Refusal as exc:
        detail = str(exc)[:300]
        if isinstance(exc, EnvironmentRefused | BudgetRefused | BudgetExceeded):
            stops.append(exc)
    reading = readings[0] if readings else None
    settle(result)
    stop: Refusal | None = stops[0] if stops else None
    if result is None:
        return TrialOutcome("error", [], None, None, detail=detail, admission=reading, stop=stop)
    if result.refusal:
        refused = EnvironmentRefused(f"{spec.case_id} trial {spec.trial}: {result.refusal}")
        return TrialOutcome(
            "error", [], result, commit, str(refused)[:300], reading, stop or refused
        )
    advisory = cfg.suite(case.record.suite).advisory
    control = None
    if result.control is not None:
        control = TrialOutcome(
            decide(result.control, control_grades, advisory),
            control_grades,
            result.control,
            commit,
            admission=reading,
        )
    return TrialOutcome(
        decide(result, grades, advisory), grades, result, commit, admission=reading, stop=stop,
        control=control,
    )  # fmt: skip


def _run_sealed(
    cfg: Config,
    case: LoadedCase,
    runner: Runner,
    spec: TrialSpec,
    artifacts_dir: Path,
    harness_commit: str | None,
    overlay: Path | None,
    model: str | None,
    readings: list[AdmissionReading | None],
    ctx: judges.JudgeContext,
    settle: Callable[[TrialResult | None], None],
    stops: list[Refusal],
    seals: SealStore,
    peers: tuple[SealStore, ...],
) -> tuple[TrialResult, str, list[GraderResult], list[GraderResult]]:
    log = get_logger()
    reading = read_admission(cfg)
    readings.append(reading)
    if reading is not None and reading.exit_code == HOLD:
        log.info("admission.hold", detail="trials run one at a time")
    elif reading is not None and reading.exit_code != ADMIT:
        raise SealRefused(f"admission command refused the trial (exit {reading.exit_code})")
    source, commit = workspace_source(cfg, case, harness_commit, seals)
    inputs = None
    if case.record.workspace.paths and case.record.workspace.fixture is None:
        inputs = _restore_inputs(cfg, case, source)
    with seals.trial(
        source,
        commit,
        cfg.seal.exclude_paths,
        cfg.scratch_path,
        cfg.seal.min_free_mb,
        paths=tuple(case.record.workspace.paths),
        keep=tuple(inputs[0]) if inputs else (),
    ) as clone:
        if overlay is not None:
            named = [
                rel
                for rel in (*clone.exclude_paths, ".git")
                if (overlay / rel).exists() or (overlay / rel).is_symlink()
            ]
            if named:
                raise SealRefused(f"the overlay {overlay} writes {named[0]!r}, which is excluded")
            shutil.copytree(
                overlay,
                clone.path,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(OVERLAY_IGNORE),
            )
            check_copy(clone)
        env = tuple(case.record.command.env) if case.record.command else ()
        ws = TrialWorkspace(
            path=clone.path,
            artifacts_dir=artifacts_dir,
            env=env,
            commit=clone.sealed_commit,
            home=clone.home,
            case_dir=case.case_dir,
            protected=_with_store(protected_targets(cfg, case.case_dir), (seals, *peers)),
        )
        with telemetry.trial_span(case.case_id, spec.trial, model):
            result = runner.run_trial(case.record, ws, spec)
            settle(result)
            gradable = result.exit_state == "completed" and not result.refusal
            judging = None if stops else ctx  # a stopping round makes no further calls
            # Every grader is unreachable until the restore has succeeded: it raises otherwise.
            restored = restore_clone(cfg, case, source, clone) if gradable else Restored()
            grades = _grade(case, result, ws, judging, restored) if gradable else []
            control = result.control
            control_grades = (
                _grade(case, control, ws, judging, restored)
                if gradable and control is not None and control.exit_state == "completed"
                else []
            )
    return result, commit, grades, control_grades


def _with_store(protected: Protected, stores: tuple[SealStore, ...]) -> Protected:
    """The trial's protected paths plus every live run's templates, which no trial may read.

    Unreadable covers every mount that exposes them, writable ones included. They stay out of
    the write set, which `refuse_hard_links` walks file by file on every `rw_paths` trial; a
    template is made in this run, so no hard link into it can predate the trial.
    """
    held = tuple(path for store in stores for path in store.paths)
    return Protected(write=protected.write, read=protected.read + held)


def comparability_key(
    identity: RunnerIdentity,
    runner_name: str,
    case: LoadedCase,
    case_set: str,
    harness_commit: str | None,
    artifact_digest: str | None,
    seal_tier: str,
    anchor_set_version: str | None = None,
    judge_id: str | None = None,
) -> dict[str, Any]:
    return {
        "agent_model": identity.agent_model,
        "effort": identity.effort,
        "harness_commit": harness_commit,
        "context_generation": None,
        "artifact_digest": artifact_digest,
        "grants_digest": sha256_text(canonical_json(sorted(case.record.grants))),
        "resource_limits": {
            "runner": f"{runner_name}@{identity.runner_version}",
            **identity.resource_limits,
        },
        "judge_id": judge_id,
        "case_set_sha256": case_set,
        "anchor_set_version": anchor_set_version,
        "seal_tier": seal_tier,
    }


def case_judge_id(cfg: Config, case: LoadedCase) -> str | None:
    """The comparability key's judge_id: the ids of the case's judges, or None without one."""
    ids = sorted({judges.configured_id(cfg, n) for n in judges.case_judges(case.record)})
    return ",".join(ids) or None


def normalized_key(keys: dict[str, dict[str, Any]], dimension: str | None) -> str:
    stripped = {cid: {k: v for k, v in key.items() if k != dimension} for cid, key in keys.items()}
    return sha256_text(canonical_json(stripped))


def _host_id() -> str:
    return "host-" + hashlib.sha256(platform.node().encode()).hexdigest()[:12]


def solved_rates(records: list[RoundRecord]) -> dict[str, Any]:
    """Solved cases (every trial passed) and cost and wall time per solved case."""
    by_case: dict[str, list[RoundRecord]] = {}
    for rec in records:
        by_case.setdefault(rec.case_id, []).append(rec)
    solved = sum(all(r.outcome == "pass" for r in recs) for recs in by_case.values())
    costs = [r.cost_usd for r in records]
    known_cost = None if any(c is None for c in costs) else sum(c for c in costs if c is not None)
    wall = sum(r.wall_seconds for r in records)
    return {
        "solved_cases": solved,
        "cost_per_solved_case_usd": known_cost / solved
        if solved and known_cost is not None
        else None,
        "wall_seconds_per_solved_case": wall / solved if solved else None,
    }


@dataclass
class PreparedRun:
    """One arm of a round: checked, keyed and with its trial order drawn, not yet started."""

    cfg: Config
    run: SuiteRun
    cases: list[LoadedCase]
    runners: dict[str, Runner]
    identities: dict[str, RunnerIdentity]
    keys: dict[str, dict[str, Any]]
    store: Store
    harness_commit: str | None
    order: list[tuple[LoadedCase, int]]
    rng: random.Random
    spends: bool
    ledger: Ledger | None = None
    members: list[str] = field(default_factory=list)
    written: list[RoundRecord] = field(default_factory=list)
    control: SuiteRun | None = None  # the no-plugin arm's sibling run, made on first use
    control_members: list[str] = field(default_factory=list)
    control_written: list[RoundRecord] = field(default_factory=list)

    def runs(self) -> list[tuple[SuiteRun, list[str], list[RoundRecord]]]:
        found = [(self.run, self.members, self.written)]
        if self.control is not None:
            found.append((self.control, self.control_members, self.control_written))
        return found


def key_differences(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    """The comparability-key fields whose values differ between two keys."""
    return sorted(f for f in KEY_FIELDS if a.get(f) != b.get(f))


def prepare_run(
    cfg: Config,
    suite: str,
    arm: str = "baseline",
    candidate_dimension: str | None = None,
    trials: int | None = None,
    case_ids: list[str] | None = None,
    artifact_digest: str | None = None,
    commit: str | None = None,
    *,
    purpose: str = "round",
    comparison_id: str | None = None,
    full_case_set: bool = False,
    expect_keys: dict[str, dict[str, Any]] | None = None,
    draft: bool = False,
) -> PreparedRun:
    """Check a run request and build its keys and trial order. Nothing is written or launched.

    `full_case_set` hashes the whole suite while only `case_ids` run, so a confirmation run over
    a few cases keeps the case-set hash of the round it confirms. `expect_keys` refuses the run,
    before anything starts, when a case's key differs from the one given. `draft` runs cases
    admission has not admitted, after the same case checks `admit` makes first; the run and
    its records are marked draft, and nothing accepts them for a comparison.
    """
    from togi.admission import case_problems, require_admitted

    if arm not in ("baseline", "candidate"):
        raise Refusal(f"arm must be baseline or candidate, not {arm!r}")
    if candidate_dimension is not None and candidate_dimension not in KEY_FIELDS:
        raise Refusal(
            f"candidate dimension {candidate_dimension!r} is not a comparability-key field"
        )
    if arm == "candidate" and candidate_dimension is None:
        raise Refusal("a candidate run must declare --candidate-dimension")
    if cfg.seal.tier != "score":
        raise Refusal("seal tier 'block' is not available in this version; use 'score'")
    suite_cfg = cfg.suite(suite)
    every_case = load_suite(cfg, suite, None if full_case_set else case_ids)
    cases = every_case
    if full_case_set and case_ids is not None:
        cases = load_suite(cfg, suite, case_ids)
    for case in every_case:
        if not draft:
            require_admitted(cfg, case)
    if draft:
        problems = [p for case in every_case for p in case_problems(cfg, case)]
        if problems:
            raise CaseError("; ".join(problems))
    runners: dict[str, Runner] = {}
    identities: dict[str, RunnerIdentity] = {}
    for case in cases:
        if case.runner not in runners:
            runners[case.runner] = build_runner(cfg, case.runner)
            identities[case.runner] = runners[case.runner].identity()
    for case in cases:
        check_case(runners[case.runner], case)
    spending = [i for i in identities.values() if i.spends]
    if spending:
        require_limits(cfg.budget)
        for identity in spending:
            trial_reservation_usd(cfg.budget, identity)
    batch = any(i.batch_trials for i in spending)
    judged = judges.check_round(cfg, [c.record for c in cases], batch)
    if suite_cfg.blocking and any(i.spends and i.per_trial_cap_usd is None for i in spending):
        raise Refusal(
            f"suite {suite!r} is blocking and includes a runner with no per-trial cost cap; "
            "run it in an advisory suite"
        )
    plugin_arms = {i.plugin_arm for i in identities.values()}

    k = trials or suite_cfg.trials
    if k < 1:
        raise Refusal("--trials must be at least 1")
    harness_commit = resolve_harness_commit(cfg, commit)
    case_set = case_set_sha256(every_case)
    checks = anchors.check_all(cfg, {g.type for c in cases for g in c.record.graders})
    for check in checks.values():
        if not check.passed:
            get_logger().warning(
                "anchors.failed", grader=check.grader_type, failures=list(check.failures)
            )
    keys = {
        c.case_id: comparability_key(
            identities[c.runner],
            c.runner,
            c,
            case_set,
            harness_commit,
            artifact_digest,
            cfg.seal.tier,
            anchors.version([checks[g.type] for g in c.record.graders]),
            case_judge_id(cfg, c),
        )  # fmt: skip
        for c in cases
    }
    if expect_keys is not None:
        for case_id, key in sorted(keys.items()):
            diff = key_differences(expect_keys.get(case_id, {}), key)
            if diff:
                raise Refusal(
                    f"case {case_id}: this config does not reproduce the recorded key; "
                    f"differs in {', '.join(diff)}"
                )

    run = SuiteRun(
        run_id=new_run_id(cfg.project.name, suite),
        suite=suite,
        arm=arm,
        split=suite_cfg.split,
        candidate_dimension=candidate_dimension,
        case_set_sha256=case_set,
        trial_count=k,
        case_ids=sorted(c.case_id for c in cases),
        member_record_ids=[],
        normalized_key_sha256=normalized_key(keys, candidate_dimension),
        plugin_arm=plugin_arms.pop() if len(plugin_arms) == 1 else None,
        state="running",
        started_at=datetime.now(UTC),
        purpose=purpose,
        comparison_id=comparison_id,
        draft=draft,
        advisory=suite_cfg.advisory,
    )
    rng = random.Random(secrets.randbits(64))
    order = [(c, t) for c in cases for t in range(1, k + 1)]
    rng.shuffle(order)
    return PreparedRun(
        cfg=cfg,
        run=run,
        cases=cases,
        runners=runners,
        identities=identities,
        keys=keys,
        store=Store(cfg.records_dir()),
        harness_commit=harness_commit,
        order=order,
        rng=rng,
        spends=bool(spending) or judged,
    )


def _step(
    prep: PreparedRun,
    case: LoadedCase,
    t: int,
    index: int,
    seals: SealStore,
    peers: tuple[SealStore, ...],
) -> None:
    run = prep.run
    bind_contextvars(run_id=run.run_id, case_id=case.case_id, trial=t)
    spec = TrialSpec(
        run.run_id, case.case_id, t, prep.rng.randrange(2**31), index, trials=run.trial_count
    )
    identity = prep.identities[case.runner]
    out = execute_trial(
        prep.cfg,
        case,
        prep.runners[case.runner],
        spec,
        prep.store.artifacts_dir(run.run_id, case.case_id, t),
        prep.harness_commit,
        model=identity.agent_model,
        ledger=prep.ledger,
        seals=seals,
        peers=peers,
    )
    if not isinstance(out.stop, EnvironmentRefused):
        record = prep.store.append_record(
            run.run_id, _record_fields(run, case, spec, out, prep.keys[case.case_id], identity)
        )
        prep.members.append(record.record_id)
        prep.written.append(record)
        if out.control is not None:
            _record_control(prep, case, spec, out.control, identity)
    get_logger().info("trial.finished", outcome=out.outcome, detail=out.detail or None)
    if out.stop is not None:
        raise out.stop


def control_run_id(run_id: str) -> str:
    return f"{run_id}-without"


def _record_control(
    prep: PreparedRun,
    case: LoadedCase,
    spec: TrialSpec,
    out: TrialOutcome,
    identity: RunnerIdentity,
) -> None:
    """Record the no-plugin arm of a trial in the run's sibling, `<run_id>-without`."""
    if prep.control is None:
        prep.control = prep.run.model_copy(
            update={
                "run_id": control_run_id(prep.run.run_id),
                "arm": "baseline",
                "plugin_arm": "without",
                "candidate_dimension": None,
                "control_of": prep.run.run_id,
                "negative_control_run_id": None,
                "case_ids": sorted(
                    c.case_id for c in prep.cases if prep.identities[c.runner].plugin_arm == "with"
                ),
            }
        )
        prep.store.write_suite_run(prep.control)
    control = prep.control
    without = replace(identity, plugin_arm="without")
    fields = _record_fields(control, case, spec, out, prep.keys[case.case_id], without)
    fields["trace_ref"] = f"runs/{prep.run.run_id}/artifacts/{spec.case_id}/{spec.trial}/without"
    record = prep.store.append_record(control.run_id, fields)
    prep.control_members.append(record.record_id)
    prep.control_written.append(record)


def execute_runs(preps: list[PreparedRun]) -> list[SuiteRun]:
    """Run the trials of one or more arms of a round and return their completed SuiteRuns.

    Several arms run alternately, one trial of each in turn over the lead arm's shuffled order,
    so drift in host load falls on every arm alike. Spending arms share one ledger, kept under
    the lead arm's run id, so the round's hard limit covers all of them.
    """
    from togi.logging import close_run_log, open_run_log

    lead = preps[0]
    for prep in preps:
        prep.store.signer()  # the key exists before any trial, so the reach check covers it
    plan = [(c.case_id, t) for c, t in lead.order]
    for other in preps[1:]:
        if sorted(plan) != sorted((c.case_id, t) for c, t in other.order):
            raise Refusal("the arms of one round must run the same cases and trial counts")
    by_id = [{c.case_id: c for c in p.cases} for p in preps]
    if any(p.spends for p in preps):
        shared = Ledger(lead.store.ledger_path(lead.run.run_id), lead.cfg.budget, lead.run.run_id)
        for p in preps:
            p.ledger = shared if p.spends else None
    for p in preps:
        p.store.write_suite_run(p.run)
    log = get_logger()
    logging_to: str | None = None
    try:
        with ExitStack() as spans:
            # One store per run: its trials share templates, and no two runs share one.
            stores = [spans.enter_context(seal_store()) for _ in preps]
            for p in preps:
                spans.enter_context(telemetry.run_span(p.run.run_id, p.run.suite, p.run.arm))
            for p, seals in zip(preps, stores, strict=True):
                preflight_protected(p, seals)
            for index, (case_id, t) in enumerate(plan):
                for p, cases, seals in zip(preps, by_id, stores, strict=True):
                    if logging_to != p.run.run_id:
                        open_run_log(p.store.log_path(p.run.run_id))
                        logging_to = p.run.run_id
                    if index == 0:
                        log.info(
                            "run.started",
                            run_id=p.run.run_id,
                            suite=p.run.suite,
                            arm=p.run.arm,
                            cases=len(p.cases),
                            trials=p.run.trial_count,
                        )
                    peers = tuple(s for s in stores if s is not seals)
                    _step(p, cases[case_id], t, index, seals, peers)
            unbind_contextvars("case_id", "trial")
            for p in preps:
                done = [
                    run.model_copy(
                        update={
                            "member_record_ids": members,
                            "state": "complete",
                            "ended_at": datetime.now(UTC),
                            **solved_rates(written),
                        }
                    )
                    for run, members, written in p.runs()
                ]
                for run in done:
                    p.store.write_suite_run(run)
                    log.info("run.finished", run_id=run.run_id, records=len(run.member_record_ids))
                p.run = done[0]
                p.control = done[1] if len(done) > 1 else None
    except BaseException:
        for p in preps:
            for run, members, _ in p.runs():
                invalid = run.model_copy(
                    update={
                        "member_record_ids": members,
                        "state": "invalid",
                        "ended_at": datetime.now(UTC),
                    }
                )
                p.store.write_suite_run(invalid)
                log.error("run.invalid", run_id=run.run_id, records=len(members))
        raise
    finally:
        unbind_contextvars("run_id", "case_id", "trial")
        close_run_log()
    return [p.run for p in preps]


def prepare_round(
    cfg: Config,
    suite: str,
    arm: str = "baseline",
    candidate_dimension: str | None = None,
    trials: int | None = None,
    case_ids: list[str] | None = None,
    artifact_digest: str | None = None,
    commit: str | None = None,
    draft: bool = False,
) -> tuple[PreparedRun, PreparedRun | None]:
    """Prepare a round and, for a candidate of a suite naming a `negative_control`, that suite's
    candidate arm on the same commit and artifact, at its own trial count. Both are prepared
    before either starts, so a control that cannot run stops the round before any trial. A
    draft is compared with nothing, so it runs no control."""
    prep = prepare_run(
        cfg, suite, arm, candidate_dimension, trials, case_ids, artifact_digest, commit,
        draft=draft,
    )  # fmt: skip
    control_suite = cfg.suite(suite).negative_control
    control = None
    if arm == "candidate" and control_suite and not draft:
        control = prepare_run(
            cfg, control_suite, arm, candidate_dimension, None, None, artifact_digest, commit
        )
        prep.run = prep.run.model_copy(update={"negative_control_run_id": control.run.run_id})
    return prep, control


def execute_round(prep: PreparedRun, control: PreparedRun | None) -> SuiteRun:
    """Run a round's suite, then its negative control. The control runs after, so its pinned
    protected tree is checked before the round's first trial too, in a store of its own."""
    if control is not None:
        with seal_store() as seals:
            preflight_protected(control, seals)
    (run,) = execute_runs([prep])
    if control is not None:
        execute_runs([control])
    return run


def run_suite(
    cfg: Config,
    suite: str,
    arm: str = "baseline",
    candidate_dimension: str | None = None,
    trials: int | None = None,
    case_ids: list[str] | None = None,
    artifact_digest: str | None = None,
    commit: str | None = None,
    draft: bool = False,
) -> SuiteRun:
    """Run every trial of a suite and return the completed SuiteRun.

    A candidate round of a suite that names a `negative_control` suite then runs that suite's
    candidate arm too (`prepare_round`). A `draft` run skips admission, not the seal, sandbox or
    reach check, and is marked draft in the run and every record.
    """
    return execute_round(
        *prepare_round(
            cfg,
            suite,
            arm,
            candidate_dimension,
            trials,
            case_ids,
            artifact_digest,
            commit,
            draft=draft,
        )
    )


def _record_fields(
    run: SuiteRun,
    case: LoadedCase,
    spec: TrialSpec,
    out: TrialOutcome,
    key: dict[str, Any],
    identity: RunnerIdentity,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    result = out.result
    started = result.started_at if result else now
    usage = result.usage if result else {}
    return {
        "record_id": f"{spec.case_id}--{spec.trial}--{uuid.uuid4().hex[:8]}",
        "arm": run.arm,
        "plugin_arm": identity.plugin_arm,
        "case_id": spec.case_id,
        "trial": spec.trial,
        "invocation_id": uuid.uuid4().hex,
        "author_family": case.record.author.family,
        "seal_tier": key["seal_tier"],
        "dependence": {
            "seed": spec.seed,
            "order_index": spec.order_index,
            "host": _host_id(),
            "time_bucket": started.strftime("%Y-%m-%dT%H"),
            "provider_cache_state": usage.get("provider_cache_state", "none"),
            "process_id": usage.get("process_id"),
            "dependent_group": None,
        },
        "comparability_key": key,
        "outcome": out.outcome,
        "grader_results": [g.model_dump() for g in out.grader_results],
        "trace_ref": f"runs/{run.run_id}/artifacts/{spec.case_id}/{spec.trial}",
        "cost_usd": (result.cost_usd if result else 0.0) if identity.spends else None,
        "wall_seconds": (result.ended_at - result.started_at).total_seconds() if result else 0.0,
        "admission": out.admission.model_dump() if out.admission else None,
        "started_at": started,
        "ended_at": result.ended_at if result else now,
        "draft": run.draft,
        "advisory": run.advisory,
    }


def report(cfg: Config, run_id: str) -> dict[str, Any]:
    """The run, each case's pass count with the bound it supports, and the outcome totals."""
    from togi.bounds import check_report, report_entries

    store = Store(cfg.records_path)
    run = store.read_suite_run(run_id)
    records = store.read_records(run_id)
    entries = report_entries(records)
    check_report(entries)
    totals = {o: sum(1 for r in records if r.outcome == o) for o in ("pass", "fail", "error")}
    return {"run": run.model_dump(mode="json"), "cases": entries, "totals": totals}


def verify_run(cfg: Config, run_id: str) -> dict[str, Any]:
    result = Store(cfg.records_path).verify(run_id)
    return {
        "run_id": result.run_id,
        "records": result.records,
        "state": result.state,
        "chain": "ok",
    }
