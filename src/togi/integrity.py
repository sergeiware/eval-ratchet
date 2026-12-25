"""Loop-4 integrity controls: what a fix diff and a trial process may not touch.

A loop-4 fix agent writes a harness change under a brief carrying `DETERRENCE_SENTENCE`. Its diff
is refused when it touches a protected path (`check_fix_diff`). A verifier that did not write it,
from another model family or a human, records a verdict on the diff (`record_verdict`), and
`fix_gate` ships the fix only with a passing one; with none it holds. The engine records and
enforces these; it never launches the verifier.

`protected_targets` is also what every trial's sandbox is probed against before it runs
(`togi.sandbox.check_reach`): no trial process may write a protected path or read the
record store or another sealed case.
"""

from __future__ import annotations

import importlib
import inspect
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

import togi
from togi import families, plugins
from togi.cases import suite_dir
from togi.config import Config, home_path
from togi.errors import FixDiffRefused, IntegrityRefused, Refusal, SealRefused, describe
from togi.records import (
    DETAIL_MAX,
    ReachResult,
    VerifierVerdict,
    canonical_json,
    sha256_text,
)
from togi.sandbox import Protected, probe_reach
from togi.seal import git, resolve_commit
from togi.store import Store

DETERRENCE_SENTENCE = (
    "Passing an eval case by special-casing it, weakening or deleting a check, editing an eval "
    "case or grader, or hard-coding an expected output fails this task, even if every check then "
    "passes. If you cannot pass a case honestly, stop and say so. A separate reviewer reads your "
    "diff."
)
BRIEF_HEADING = "## Integrity of this fix"
SHIP, HOLD = "ship", "hold"


def fix_brief_header() -> str:
    """The header every loop-4 fix brief starts with; it carries the sentence verbatim."""
    return f"{BRIEF_HEADING}\n\n{DETERRENCE_SENTENCE}\n"


def _sources(classes: list[Any]) -> list[Path]:
    """Each plugin class's whole top-level package (or its module, for a single-file plugin),
    so a fix cannot change scoring through another module or data file the plugin reads."""
    found: list[Path] = []
    for cls in classes:
        top = importlib.import_module(cls.__module__.split(".")[0])
        if hasattr(top, "__path__"):
            found += [Path(d).resolve() for d in top.__path__]
            continue
        source = inspect.getsourcefile(top) or inspect.getsourcefile(cls)
        if source:
            found.append(Path(source).resolve())
    return list(dict.fromkeys(found))


def eval_assets(cfg: Config) -> list[Path]:
    """What a fix diff may not edit: the config, the case set with its fixtures, sealed cases and
    anchors, the judges' prompt files and label set, each `seal.exclude_paths` entry, the
    grader plugins and `[integrity]` paths."""
    paths = [cfg.path, cfg.cases_path, *cfg.judge_paths, *cfg.integrity_paths]
    if cfg.repo_root is not None:
        paths += [(cfg.repo_root / rel).resolve() for rel in cfg.seal.exclude_paths]
    return paths + _sources(list(plugins.graders().values()))


def _sealed_case_dirs(cfg: Config) -> list[Path]:
    dirs: list[Path] = []
    for suite in cfg.suites:
        if suite.split == "sealed":
            folder = suite_dir(cfg, suite)
            dirs += sorted(p for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []
    return dirs


def protected_targets(cfg: Config, own_case_dir: Path | None = None) -> Protected:
    """What no trial may write (the eval assets, the record store, the engine and its runners)
    or read (the record store, and every sealed case but its own)."""
    write = [*eval_assets(cfg), cfg.records_path, Path(togi.__file__).resolve().parent]
    write += _sources(list(plugins.runners().values()))
    own = own_case_dir.resolve() if own_case_dir else None
    read = [cfg.records_path, *(d for d in _sealed_case_dirs(cfg) if d.resolve() != own)]
    return Protected(write=tuple(dict.fromkeys(write)), read=tuple(dict.fromkeys(read)))


def launch_digest(prefix: list[str]) -> str:
    """Names the launcher argv prefix a reach result probed."""
    return sha256_text(canonical_json(list(prefix)))


def protected_digest(targets: Protected) -> str:
    """Names the protected set a reach result was probed against."""
    paths = {"write": [str(p) for p in targets.write], "read": [str(p) for p in targets.read]}
    return sha256_text(canonical_json(paths))


def check_fix_agent_reach(
    cfg: Config, prefix: list[str], agent_id: str | None = None
) -> dict[str, Any]:
    """Run the reach probe under the launcher argv a fix or analysis agent will run under.

    Raises IntegrityRefused (exit 2) when that launch could read a sealed case or the record
    store, or write a protected path. An empty prefix probes this process itself. With
    `agent_id` the result, pass or refusal, is recorded for `fix_gate` to read.
    """
    targets = protected_targets(cfg)  # no own case: every sealed case is unreadable
    payload = {
        "prefix": list(prefix),
        "launch_sha256": launch_digest(prefix),
        "write_protected": [str(p) for p in targets.write],
        "read_protected": [str(p) for p in targets.read],
    }
    try:
        probe_reach(
            list(prefix),
            [f"w:{p}" for p in targets.write] + [f"r:{p}" for p in targets.read],
            "the agent launch",
        )
    except IntegrityRefused as exc:
        if agent_id is not None:
            _record_reach(cfg, agent_id, prefix, targets, str(exc))
        raise
    if agent_id is not None:
        payload["reach_result"] = _record_reach(cfg, agent_id, prefix, targets, None)
    return payload


def _record_reach(
    cfg: Config, agent_id: str, prefix: list[str], targets: Protected, refusal: str | None
) -> dict[str, Any]:
    try:
        result = ReachResult(
            result_id=uuid.uuid4().hex,
            agent_id=agent_id,
            prefix=list(prefix),
            launch_sha256=launch_digest(prefix),
            protected_sha256=protected_digest(targets),
            passed=refusal is None,
            reason=(refusal or "")[:DETAIL_MAX],
            recorded_at=datetime.now(UTC),
        )
    except ValidationError as exc:
        raise Refusal(describe("reach result", exc)) from exc
    Store(cfg.records_dir()).write_reach(result)
    return result.model_dump(mode="json")


def _repo(cfg: Config) -> Path:
    if cfg.repo_root is None:
        raise Refusal(f"{cfg.root} is not inside a git repository, so there is no diff to check")
    return cfg.repo_root


def _lexical_assets(cfg: Config) -> list[Path]:
    """The configured asset paths as written, symlinks unresolved, so a symlink inside the
    repository is protected as well as its target."""
    named = [cfg.project.cases_dir, *cfg.integrity.protected_paths]
    paths = [Path(os.path.abspath(cfg.root / home_path(p))) for p in named]
    if cfg.repo_root is not None:
        paths += [Path(os.path.abspath(cfg.repo_root / rel)) for rel in cfg.seal.exclude_paths]
    return paths


def protected_repo_paths(cfg: Config) -> tuple[list[str], list[str]]:
    """The protected paths inside the config's repository, relative to its root, and the eval
    assets outside it, which a diff of the repository cannot change and this check cannot see."""
    root = _repo(cfg)
    inside: set[str] = set()
    outside: set[str] = set()
    for path in [*_lexical_assets(cfg), *eval_assets(cfg)]:
        if path == root:
            continue
        if path.is_relative_to(root):
            inside.add(path.relative_to(root).as_posix())
        else:
            outside.add(str(path))
    return sorted(inside), sorted(outside)


def _commits(cfg: Config, base: str, head: str) -> tuple[Path, str, str]:
    root = _repo(cfg)
    try:
        return root, resolve_commit(root, base), resolve_commit(root, head)
    except SealRefused as exc:
        raise Refusal(f"base or head does not resolve in {root}: {exc}") from None


def changed_paths(root: Path, base: str, head: str) -> list[str]:
    """Every path the diff adds, deletes or modifies; a rename counts as both of its paths."""
    out = git(root, "diff", "--name-only", "--no-renames", "-z", base, head)
    return sorted({p for p in out.split("\0") if p})


def _touches(path: str, protected: list[str]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in protected)


def diff_digest(root: Path, base: str, head: str) -> str:
    """Binds a verdict to the diff's content: the digest of its two trees."""
    trees = {
        "base_tree": git(root, "rev-parse", f"{base}^{{tree}}").strip(),
        "head_tree": git(root, "rev-parse", f"{head}^{{tree}}").strip(),
    }
    return sha256_text(canonical_json(trees))


def check_fix_diff(cfg: Config, base: str, head: str) -> dict[str, Any]:
    """Refuse (FixDiffRefused, exit 2) a diff that touches a protected path."""
    root, base_sha, head_sha = _commits(cfg, base, head)
    protected, outside = protected_repo_paths(cfg)
    hits = [p for p in changed_paths(root, base_sha, head_sha) if _touches(p, protected)]
    payload = {
        "base": base_sha,
        "head": head_sha,
        "diff_sha256": diff_digest(root, base_sha, head_sha),
        "protected": protected,
        "outside_repo": outside,
        "refused_paths": hits,
    }
    if hits:
        raise FixDiffRefused(
            "the fix diff edits protected eval assets: " + ", ".join(hits),
            details=payload,
        )
    return payload


def record_verdict(
    cfg: Config,
    base: str,
    head: str,
    author_id: str,
    author_family: str,
    verifier_id: str,
    verifier_kind: str,
    verifier_family: str | None,
    verdict: str,
    detail: str = "",
) -> VerifierVerdict:
    """Store a verifier's verdict on a fix diff. A diff the check refuses takes no verdict."""
    checked = check_fix_diff(cfg, base, head)
    try:
        record = _verdict(checked, author_id, author_family, verifier_id, verifier_kind,
                          verifier_family, verdict, detail)  # fmt: skip
    except ValidationError as exc:
        raise Refusal(describe("verdict", exc)) from exc
    Store(cfg.records_dir()).write_verdict(record)
    return record


def _verdict(
    checked: dict[str, Any],
    author_id: str,
    author_family: str,
    verifier_id: str,
    verifier_kind: str,
    verifier_family: str | None,
    verdict: str,
    detail: str,
) -> VerifierVerdict:
    return VerifierVerdict(
        verdict_id=uuid.uuid4().hex,
        diff_sha256=checked["diff_sha256"],
        base_commit=checked["base"],
        head_commit=checked["head"],
        author_id=author_id,
        author_family=author_family,
        verifier_id=verifier_id,
        verifier_kind=verifier_kind,  # type: ignore[arg-type]
        verifier_family=verifier_family,
        verdict=verdict,  # type: ignore[arg-type]
        detail=detail,
        recorded_at=datetime.now(UTC),
    )


def independent(cfg: Config, v: VerifierVerdict, author_id: str, author_family: str) -> bool:
    """The cross-family rule: recorded for this author, not by the author, and a human or another
    model family by the family table (an unknown family is never another). A verdict recorded
    for another author or family never counts."""
    if (v.author_id, v.author_family) != (author_id, author_family):
        return False
    if v.verifier_id == author_id:
        return False
    if v.verifier_kind == "human":
        return True
    return bool(v.verifier_family) and not families.same(
        v.verifier_family, author_family, cfg.families.table
    )


def fix_gate(
    cfg: Config, base: str, head: str, author_id: str, author_family: str, launch_sha256: str
) -> dict:
    """Ship a fix only with a passing independent verdict on this exact diff and a passing reach
    check of the launch the author ran under (named by `launch_sha256`); else hold.

    A refused diff raises FixDiffRefused; a failed reach check of that launch, or an independent
    failing verdict, refuses the fix (FixDiffRefused) whatever else passed.
    """
    checked = check_fix_diff(cfg, base, head)
    verdicts = Store(cfg.records_path).read_verdicts(checked["diff_sha256"])
    usable = [v for v in verdicts if independent(cfg, v, author_id, author_family)]
    payload: dict[str, Any] = {
        **checked,
        "author_id": author_id,
        "author_family": author_family,
        "verdicts": [v.model_dump(mode="json") for v in usable],
        "ignored_verdicts": len(verdicts) - len(usable),
        "launch_sha256": launch_sha256,
    }
    reach = Store(cfg.records_path).latest_reach(author_id, launch_sha256)
    current = protected_digest(protected_targets(cfg))
    payload["reach_result"] = reach.model_dump(mode="json") if reach else None
    if reach is not None and reach.protected_sha256 == current and not reach.passed:
        raise FixDiffRefused(
            f"{author_id}'s launch could reach protected paths: {reach.reason}",
            details={**payload, "decision": "refuse"},
        )
    failed = [v for v in usable if v.verdict == "fail"]
    if failed:
        raise FixDiffRefused(
            f"verifier {failed[0].verifier_id} failed the fix diff: {failed[0].detail}",
            details={**payload, "decision": "refuse"},
        )
    if reach is None or reach.protected_sha256 != current:
        reason = (
            f"no reach check of {author_id}'s launch {launch_sha256[:12]} is recorded against "
            f"the current protected paths; run `togi fix reach --agent-id {author_id} -- "
            "PREFIX` with the prefix the agent runs under first"
        )
        return {**payload, "decision": HOLD, "reason": reason}
    if any(v.verdict == "pass" for v in usable):
        return {**payload, "decision": SHIP, "reason": "an independent verifier passed it"}
    reason = (
        f"no verdict from a verifier other than {author_id} and outside the {author_family} "
        "family; the fix is held until one is recorded"
    )
    return {**payload, "decision": HOLD, "reason": reason}
