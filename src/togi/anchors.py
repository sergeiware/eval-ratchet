"""Anchor sets: each grader's versioned cases with known verdicts (design T-2.2).

An anchor is `<anchors dir>/<grader type>/<anchor id>.toml`: a grader spec, the trial result to
grade (exit state and code, stdout and stderr text, tool calls, workspace files) and the verdict
the grader must return. Every round grades each anchor set its cases use before any trial starts.

The comparability key's `anchor_set_version` for a case comes from the graders it uses:

- a grader with an anchor set that passes contributes the set's content digest, so a changed
  grader that still classifies its anchors stays comparable with earlier rounds;
- a grader with no anchor set contributes its code digest, so any change to it changes the key;
- a grader whose anchor set fails makes the version `not-comparable:<types>`, and `compare`
  refuses every round carrying it.
"""

from __future__ import annotations

import hashlib
import inspect
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from togi import plugins
from togi.config import Config
from togi.errors import ConfigError, describe
from togi.judges import JUDGE_TYPE
from togi.protocols import TrialResult, TrialWorkspace
from togi.records import (
    Author,
    EvalCase,
    GraderSpec,
    Origin,
    Workspace,
    canonical_json,
    sha256_text,
)

NOT_COMPARABLE = "not-comparable:"


class Anchor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    anchor_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    spec: dict[str, Any] = Field(default_factory=dict)
    expected: bool  # the `passed` verdict the grader must return
    exit_state: Literal["completed", "timeout", "error"] = "completed"
    exit_code: int | None = 0
    stdout: str = ""
    stderr: str = ""
    tool_calls: list[str] = Field(default_factory=list)
    files: dict[str, str] = Field(default_factory=dict)  # workspace path -> text


@dataclass(frozen=True)
class AnchorCheck:
    grader_type: str
    component: str  # what the grader contributes to anchor_set_version
    passed: bool
    anchors: int
    failures: tuple[str, ...]


def grader_digest(grader_type: str) -> str:
    """SHA-256 of the source file that defines the grader, so any edit to it is a change."""
    grader = plugins.grader(grader_type)
    source = inspect.getsourcefile(type(grader))
    if source is None:
        return sha256_text(f"{type(grader).__module__}.{type(grader).__qualname__}")
    return hashlib.sha256(Path(source).read_bytes()).hexdigest()


def anchor_dir(cfg: Config, grader_type: str) -> Path:
    return cfg.anchors_path / grader_type


def _load(path: Path) -> Anchor:
    try:
        return Anchor.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: not valid TOML: {exc}") from exc
    except ValidationError as exc:
        raise ConfigError(describe(str(path), exc)) from exc


def _grade(cfg: Config, grader_type: str, anchor: Anchor, folder: Path) -> bool | None:
    grader = plugins.grader(grader_type)
    case = EvalCase(
        case_id=f"anchor-{anchor.anchor_id}",
        suite="anchors",
        kind="regression",
        split="development",
        author=Author(id="anchors", kind="human"),
        origin=Origin(type="lesson", ref=f"anchor set {grader_type}"),
        prompt="",
        workspace=Workspace(fixture="."),
        graders=[GraderSpec(type=grader_type, spec=anchor.spec)],
    )
    with tempfile.TemporaryDirectory(dir=cfg.scratch_path) as scratch:
        base = Path(scratch)
        ws_path, art, home = base / "w", base / "a", base / "h"
        for path in (ws_path, art, home):
            path.mkdir()
        for rel, text in anchor.files.items():
            target = (ws_path / rel).resolve()
            if not target.is_relative_to(ws_path.resolve()):
                raise ConfigError(f"anchor {anchor.anchor_id}: file {rel!r} escapes its workspace")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        (art / "stdout.txt").write_text(anchor.stdout, encoding="utf-8")
        (art / "stderr.txt").write_text(anchor.stderr, encoding="utf-8")
        now = datetime.now(UTC)
        result = TrialResult(
            exit_state=anchor.exit_state,
            exit_code=anchor.exit_code,
            stdout_path=art / "stdout.txt",
            stderr_path=art / "stderr.txt",
            transcript_path=None,
            started_at=now,
            ended_at=now,
            tool_calls=list(anchor.tool_calls),
        )
        ws = TrialWorkspace(
            path=ws_path, artifacts_dir=art, env=(), commit="0" * 40, home=home, case_dir=folder
        )
        try:
            return grader.grade(case, anchor.spec, result, ws).passed
        except Exception:  # a crash is a misclassification, never a pass
            return None


def check(cfg: Config, grader_type: str) -> AnchorCheck:
    """Grade one grader's anchor set and say what it contributes to the key."""
    folder = anchor_dir(cfg, grader_type)
    files = sorted(folder.glob("*.toml")) if folder.is_dir() else []
    if files and grader_type == JUDGE_TYPE:
        raise ConfigError(
            f"{folder}: a model judge is anchored by the anchor items of its label set, which "
            "calibration grades within the budget; engine anchors would call it unbudgeted"
        )
    if not files:
        return AnchorCheck(grader_type, f"code:{grader_digest(grader_type)}", True, 0, ())
    failures = []
    digests = []
    for path in files:
        anchor = _load(path)
        digests.append([path.name, hashlib.sha256(path.read_bytes()).hexdigest()])
        got = _grade(cfg, grader_type, anchor, folder)
        if got is not anchor.expected:
            failures.append(f"{anchor.anchor_id}: want passed={anchor.expected}, got {got}")
    component = f"anchors:{sha256_text(canonical_json(digests))}"
    return AnchorCheck(grader_type, component, not failures, len(files), tuple(failures))


def check_all(cfg: Config, grader_types: set[str]) -> dict[str, AnchorCheck]:
    return {t: check(cfg, t) for t in sorted(grader_types)}


def version(checks: list[AnchorCheck]) -> str:
    """A case's anchor_set_version from the checks of the graders it uses."""
    failed = sorted(c.grader_type for c in checks if not c.passed)
    if failed:
        return NOT_COMPARABLE + ",".join(failed)
    parts = sorted([c.grader_type, c.component] for c in checks)
    return "sha256:" + sha256_text(canonical_json(parts))


def not_comparable(anchor_set_version: str | None) -> list[str]:
    """The grader types whose failed anchor set made a round not comparable."""
    if anchor_set_version and anchor_set_version.startswith(NOT_COMPARABLE):
        return anchor_set_version.removeprefix(NOT_COMPARABLE).split(",")
    return []
