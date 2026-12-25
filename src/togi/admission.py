"""Case admission (design T-1.1) and config/case validation.

A case is admitted when its reference solution passes, its null solution and every adversarial
solution fail for their intended reason, and a task-validity review by a human or an agent of a
different model family found no unstated requirement. `admit` writes the `[validation]` table only
when every check holds.
"""

from __future__ import annotations

import json
import re
import secrets
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from togi import families, judges, plugins
from togi.budget import Ledger
from togi.cases import (
    CANDIDATE_COMMIT,
    CASE_FILE,
    SELF_REPO,
    LoadedCase,
    find_case_suite,
    load_case,
    load_suite,
)
from togi.config import Config
from togi.engine import OVERLAY_IGNORE as EXPECTED_FILE
from togi.engine import build_runner, counted
from togi.errors import AdmissionRefused, CaseError, ConfigError, Refusal, describe
from togi.protocols import TrialSpec
from togi.records import AdversarialResult, EvalCase, TaskValidityReview, Validation
from togi.seal import SealStore, seal_store
from togi.store import Store
from togi.vocabulary import vocabulary_hits

REFERENCE_DIR = "reference"
NULL_DIR = "null"
ADVERSARIAL_DIR = "adversarial"


# Validation of config and cases ---------------------------------------------------------------


def review_problems(
    cfg: Config, author_kind: str, author_family: str | None, review: TaskValidityReview | None
) -> list[str]:
    if review is None:
        return ["task-validity review is absent"]
    problems = []
    if not review.no_unstated_requirements:
        problems.append("task-validity review found an unstated requirement")
    if review.reviewer_kind == "agent":
        if not review.reviewer_family:
            problems.append("an agent reviewer must name its model family")
        elif author_kind == "agent" and families.same(
            review.reviewer_family, author_family, cfg.families.table
        ):
            problems.append(
                f"reviewer family {review.reviewer_family!r} is the case author's family "
                f"({author_family!r}), or one is not in the family table"
            )
    return problems


def validation_problems(cfg: Config, case: EvalCase) -> list[str]:
    v = case.validation
    if v is None:
        return ["not admitted (no [validation] table; run `togi admit`)"]
    problems = []
    if not v.reference_passes:
        problems.append("reference solution does not pass")
    if not v.null_fails:
        problems.append("null solution does not fail")
    for adv in v.adversarial_solutions:
        observed = (adv.observed_failure or "").split(",")
        if adv.expected_failure not in observed:
            problems.append(f"adversarial {adv.id!r} did not fail for {adv.expected_failure!r}")
    problems += review_problems(cfg, case.author.kind, case.author.family, v.task_validity_review)
    return problems


def require_admitted(cfg: Config, case: LoadedCase) -> None:
    problems = validation_problems(cfg, case.record)
    if problems:
        raise AdmissionRefused(f"case {case.case_id}: " + "; ".join(problems))


def case_problems(cfg: Config, case: LoadedCase) -> list[str]:
    rec = case.record
    problems = []
    try:
        plugins.runner_class(case.runner)
    except ConfigError as exc:
        problems.append(str(exc))
    blocking_deterministic = False
    for g in rec.graders:
        try:
            grader = plugins.grader(g.type)
        except ConfigError as exc:
            problems.append(str(exc))
            continue
        validate = getattr(grader, "validate_spec", None)
        if validate is not None:
            try:
                validate(g.spec)
            except ValidationError as exc:
                problems.append(describe(f"grader {g.type!r} spec", exc))
            except (ValueError, re.error) as exc:
                problems.append(f"grader {g.type!r} spec: {exc}")
        named = g.spec.get("judge")
        unknown = isinstance(named, str) and named not in cfg.judges.models
        if g.type == judges.JUDGE_TYPE and unknown:
            problems.append(f"grader 'llm' names {named!r}, which is not under [judges.models]")
        ref = g.spec.get("reference")
        contained = not isinstance(ref, str) or not ref
        contained = contained or judges.reference_path(case.case_dir, ref) is not None
        if g.type == judges.JUDGE_TYPE and not contained:
            problems.append(
                f"grader 'llm' reference {ref!r} is not a regular file inside the case directory"
            )
        if g.blocking and getattr(grader, "deterministic", False):
            blocking_deterministic = True
    if not blocking_deterministic and not cfg.suite(rec.suite).advisory:
        problems.append(
            "needs at least one blocking deterministic grader (only an advisory suite's "
            "cases may have none)"
        )
    ws = rec.workspace
    if ws.repo == SELF_REPO and cfg.repo_root is None:
        problems.append("workspace repo '@self' needs the config inside a git repository")
    if ws.commit == CANDIDATE_COMMIT and ws.repo != SELF_REPO:
        problems.append("workspace commit '@candidate' is only valid with repo '@self'")
    return [f"case {case.case_id}: {p}" for p in problems]


def validate(cfg: Config) -> dict[str, Any]:
    """Check the config and every case of every suite; return a summary with any problems."""
    problems: list[str] = []
    installed = plugins.runners()
    for name in cfg.runners:
        if name not in installed:
            problems.append(f"{cfg.path}: runners.{name}: unknown runner {name!r}")
    for suite in cfg.suites:
        if suite.runner not in installed:
            problems.append(
                f"{cfg.path}: suites.{suite.name}.runner: unknown runner {suite.runner!r}"
            )
    for name in sorted(set(cfg.runners) & set(installed)):
        try:
            build_runner(cfg, name)
        except ConfigError as exc:
            problems.append(str(exc))
    counts: dict[str, int] = {}
    for suite in cfg.suites:
        try:
            cases = load_suite(cfg, suite.name)
        except CaseError as exc:
            problems.append(str(exc))
            continue
        counts[suite.name] = len(cases)
        for case in cases:
            problems += case_problems(cfg, case)
            problems += [f"case {case.case_id}: {p}" for p in validation_problems(cfg, case.record)]
    problems += anchor_problems(cfg)
    return {"config": str(cfg.path), "suites": counts, "problems": problems, "ok": not problems}


def anchor_problems(cfg: Config) -> list[str]:
    """Every anchor set must load and classify its anchors correctly."""
    from togi import anchors

    root = cfg.anchors_path
    if not root.is_dir():
        return []
    found: list[str] = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        try:
            check = anchors.check(cfg, folder.name)
        except ConfigError as exc:
            found.append(str(exc))
            continue
        found += [f"anchor set {folder.name}: {f}" for f in check.failures]
    return found


# Admission ------------------------------------------------------------------------------------


def _expected_failure(solution_dir: Path, required: bool) -> str | None:
    path = solution_dir / EXPECTED_FILE
    if not path.is_file():
        if required:
            raise AdmissionRefused(f"{solution_dir}: missing {EXPECTED_FILE} with expected_failure")
        return None
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    unknown = set(data) - {"expected_failure"}
    if unknown or not isinstance(data.get("expected_failure"), str):
        raise AdmissionRefused(f"{path}: needs exactly one string key, expected_failure")
    return data["expected_failure"]


def trial_evidence(label: str, out: Any) -> dict[str, Any]:
    """What one admission trial did, kept so a refused case can be diagnosed without a rerun."""
    result = out.result
    return {
        "label": label,
        "outcome": out.outcome,
        "exit_state": result.exit_state if result else None,
        "exit_code": result.exit_code if result else None,
        "detail": out.detail or None,
        "graders": [
            g.model_dump(include={"type", "passed", "blocking", "detail"})
            for g in out.grader_results
        ],  # fmt: skip
        "stdout_path": str(result.stdout_path) if result and result.stdout_path else None,
        "stderr_path": str(result.stderr_path) if result and result.stderr_path else None,
    }


def evidence_line(e: dict[str, Any], advisory: bool = False) -> str:
    failed = [
        g["type"] for g in e["graders"] if (advisory or g["blocking"]) and g["passed"] is not True
    ]
    return (
        f"{e['label']}: {e['outcome']} (exit {e['exit_code']}; failed: {failed or 'none'}"
        + (f"; {e['detail']}" if e["detail"] else "")
        + f") stdout={e['stdout_path']} stderr={e['stderr_path']}"
    )


def _failed_types(outcome: Any, advisory: bool = False) -> list[str]:
    """The grader types a trial's outcome failed on (`engine.counted`)."""
    return [g.type for g in counted(outcome.grader_results, advisory) if g.passed is not True]


def _render_validation(v: Validation) -> str:
    def s(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, datetime):
            return json.dumps(value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
        if value is None:
            raise ValueError("None has no TOML form")
        return json.dumps(value)

    def inline(d: dict[str, Any]) -> str:
        return "{ " + ", ".join(f"{k} = {s(val)}" for k, val in d.items() if val is not None) + " }"

    lines = [
        "[validation]",
        f"reference_passes = {s(v.reference_passes)}",
        f"null_fails = {s(v.null_fails)}",
    ]
    advs = [
        inline(
            {
                "id": a.id,
                "expected_failure": a.expected_failure,
                "observed_failure": a.observed_failure,
            }
        )
        for a in v.adversarial_solutions
    ]
    lines.append("adversarial_solutions = [" + ", ".join(advs) + "]")
    if v.task_validity_review is not None:
        lines.append("task_validity_review = " + inline(dict(v.task_validity_review)))
    lines.append(f"validated_at = {s(v.validated_at)}")
    return "\n".join(lines) + "\n"


def _strip_validation(text: str) -> str:
    out, skipping = [], False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("["):
            skipping = stripped == "[validation]"
        if not skipping:
            out.append(line)
    return "".join(out).rstrip() + "\n"


def write_validation(case_dir: Path, validation: Validation) -> None:
    """Replace the [validation] table, then re-read the file; restore it if it does not load."""
    path = case_dir / CASE_FILE
    original = path.read_text(encoding="utf-8")
    updated = _strip_validation(original) + "\n" + _render_validation(validation)
    path.write_text(updated, encoding="utf-8")
    try:
        loaded = tomllib.loads(path.read_text(encoding="utf-8"))
        if Validation.model_validate(loaded["validation"]) != validation:
            raise ValueError("validation table did not round-trip")
    except Exception:
        path.write_text(original, encoding="utf-8")
        raise


def admit(cfg: Config, case_dir: Path, review: TaskValidityReview | None) -> Validation:
    """Run reference, null and adversarial solutions; write [validation] only if all hold.

    Every solution's trial is its own copy of one sealed template of the case's commit.
    """
    with seal_store() as seals:
        return _admit(cfg, case_dir, review, seals)


def _admit(
    cfg: Config, case_dir: Path, review: TaskValidityReview | None, seals: SealStore
) -> Validation:
    from togi.engine import check_case, execute_trial, resolve_harness_commit

    case_dir = case_dir.resolve()
    suite = find_case_suite(cfg, case_dir)
    case = load_case(case_dir, suite)
    problems = case_problems(cfg, case) + vocabulary_hits(cfg, case)
    if problems:
        raise AdmissionRefused("; ".join(problems))
    reference = case_dir / REFERENCE_DIR
    if not reference.is_dir():
        raise AdmissionRefused(f"case {case.case_id}: no {REFERENCE_DIR}/ solution")
    if review is None and case.record.validation is not None:
        review = case.record.validation.task_validity_review
    runner = build_runner(cfg, case.runner)
    check_case(runner, case)
    harness_commit = resolve_harness_commit(cfg, None)
    store = Store(cfg.records_dir())
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    round_id = f"admit-{case.case_id}-{stamp}-{secrets.token_hex(4)}"
    ledger = None
    judged = judges.check_round(cfg, [case.record], runner.identity().batch_trials)
    if runner.identity().spends or judged:
        ledger = Ledger(store.ledger_path(round_id), cfg.budget, round_id)
    reasons: list[str] = []
    evidence: list[dict[str, Any]] = []

    def details() -> dict[str, Any]:
        return {"admission_id": round_id, "trials": evidence}

    def trial(label: str, overlay: Path | None) -> Any:
        artifacts = store.admission_dir(round_id) / label
        artifacts.mkdir(parents=True)
        spec = TrialSpec(f"admit-{case.case_id}", case.case_id, 1, 0, 0)
        out = execute_trial(
            cfg, case, runner, spec, artifacts, harness_commit, overlay, ledger=ledger, seals=seals
        )
        evidence.append(trial_evidence(label, out))
        if out.stop is not None:
            out.stop.details = details()
            raise out.stop
        return out

    ref = trial("reference", reference)
    reference_passes = ref.outcome == "pass"
    if not reference_passes:
        reasons.append(
            f"reference solution did not pass ({ref.outcome}: {_failed_types(ref, suite.advisory)})"
        )

    null_dir = case_dir / NULL_DIR
    null_expected = _expected_failure(null_dir, required=False) if null_dir.is_dir() else None
    null = trial("null", null_dir if null_dir.is_dir() else None)
    null_failed = _failed_types(null, suite.advisory)
    null_fails = null.outcome == "fail" and (null_expected is None or null_expected in null_failed)
    if not null_fails:
        reasons.append(f"null solution did not fail as intended ({null.outcome}: {null_failed})")

    adversarial: list[AdversarialResult] = []
    adv_root = case_dir / ADVERSARIAL_DIR
    for adv_dir in sorted(p for p in adv_root.iterdir() if p.is_dir()) if adv_root.is_dir() else []:
        expected = _expected_failure(adv_dir, required=True) or ""
        res = trial(f"adversarial-{adv_dir.name}", adv_dir)
        failed = _failed_types(res, suite.advisory)
        observed = ",".join(failed) if res.outcome == "fail" else None
        adversarial.append(
            AdversarialResult(id=adv_dir.name, expected_failure=expected, observed_failure=observed)
        )
        if res.outcome != "fail":
            reasons.append(f"adversarial {adv_dir.name!r} did not fail ({res.outcome})")
        elif expected not in failed:
            reasons.append(f"adversarial {adv_dir.name!r} failed for {failed}, not {expected!r}")

    reasons += review_problems(cfg, case.record.author.kind, case.record.author.family, review)
    if reasons:
        lines = [f"case {case.case_id} not admitted: " + "; ".join(reasons)]
        lines += [evidence_line(e, suite.advisory) for e in evidence]
        raise AdmissionRefused("\n  ".join(lines), details=details())
    validation = Validation(
        reference_passes=True,
        null_fails=True,
        adversarial_solutions=adversarial,
        task_validity_review=review,
        validated_at=datetime.now(UTC).replace(microsecond=0),
    )
    write_validation(case_dir, validation)
    return validation


def review_from_args(
    reviewer: str | None,
    kind: str | None,
    family: str | None,
    rubric_version: str,
    no_unstated_requirements: bool,
) -> TaskValidityReview | None:
    if reviewer is None:
        return None
    if kind not in ("human", "agent"):
        raise Refusal("--reviewer-kind must be human or agent")
    return TaskValidityReview(
        reviewer=reviewer,
        reviewer_kind=kind,
        reviewer_family=family,
        rubric_version=rubric_version,
        no_unstated_requirements=no_unstated_requirements,
        reviewed_at=datetime.now(UTC).replace(microsecond=0),
    )
