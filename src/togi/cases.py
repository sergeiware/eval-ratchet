"""Case directories and `case.toml` (contract section 2)."""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from togi.config import Config, Suite
from togi.errors import CaseError, describe
from togi.records import (
    Author,
    CommandSpec,
    EvalCase,
    GraderSpec,
    InspectSpec,
    Origin,
    PluginSpec,
    Validation,
    Workspace,
    canonical_json,
    sha256_text,
)

CASE_FILE = "case.toml"
SELF_REPO = "@self"
CANDIDATE_COMMIT = "@candidate"
SKIP_DIRS = {"__pycache__", ".pytest_cache"}


class CaseFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    case_id: str
    summary: str = ""
    summary_id: str | None = None
    kind: Literal["capability", "regression"] | None = None
    runner: str | None = None
    origin: Origin
    author: Author
    prompt: str | None = None
    prompt_file: str | None = None
    workspace: Workspace
    grants: list[str] = Field(default_factory=list)
    graders: list[GraderSpec] = Field(min_length=1)
    command: CommandSpec | None = None
    plugin: PluginSpec | None = None
    inspect: InspectSpec | None = None
    vocabulary_exempt: list[str] = Field(default_factory=list)
    validation: Validation | None = None

    @model_validator(mode="after")
    def _one_prompt(self) -> CaseFile:
        if (self.prompt is None) == (self.prompt_file is None):
            raise ValueError("give exactly one of prompt or prompt_file")
        return self


@dataclass(frozen=True)
class LoadedCase:
    record: EvalCase
    case_dir: Path
    content_sha256: str

    @property
    def case_id(self) -> str:
        return self.record.case_id

    @property
    def runner(self) -> str:
        return self.record.runner or "command"


def _inside(base: Path, rel: str, what: str, case_dir: Path) -> Path:
    target = (base / rel).resolve()
    if not target.is_relative_to(base.resolve()):
        raise CaseError(f"{case_dir}: {what} {rel!r} escapes its directory")
    return target


def inspect_task_file(task: str) -> str | None:
    """The task file an `[inspect].task` names beside case.toml, or None for a registry name."""
    file = task.split("@", 1)[0]
    return file if file.endswith(".py") else None


def dir_digest(path: Path) -> str:
    h = hashlib.sha256()
    for file in sorted(p for p in path.rglob("*") if p.is_file()):
        rel = file.relative_to(path)
        if SKIP_DIRS.intersection(rel.parts):
            continue
        h.update(rel.as_posix().encode() + b"\0")
        h.update(hashlib.sha256(file.read_bytes()).digest())
    return h.hexdigest()


def read_case_file(case_dir: Path) -> dict[str, Any]:
    path = case_dir / CASE_FILE
    if not path.is_file():
        raise CaseError(f"{case_dir}: no {CASE_FILE}")
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise CaseError(f"{path}: not valid TOML: {exc}") from exc


def load_case(case_dir: Path, suite: Suite) -> LoadedCase:
    case_dir = case_dir.resolve()
    data = read_case_file(case_dir)
    try:
        parsed = CaseFile.model_validate(data)
    except ValidationError as exc:
        raise CaseError(describe(str(case_dir / CASE_FILE), exc)) from exc
    if parsed.case_id != case_dir.name:
        raise CaseError(
            f"{case_dir / CASE_FILE}: case_id {parsed.case_id!r} differs from its directory name"
        )
    prompt = parsed.prompt
    if parsed.prompt_file is not None:
        prompt_path = _inside(case_dir, parsed.prompt_file, "prompt_file", case_dir)
        if not prompt_path.is_file():
            raise CaseError(f"{case_dir}: prompt_file {parsed.prompt_file!r} not found")
        prompt = prompt_path.read_text(encoding="utf-8")
    ws = parsed.workspace
    if ws.fixture is not None:
        fixture = _inside(case_dir, ws.fixture, "workspace.fixture", case_dir)
        if not fixture.is_dir():
            raise CaseError(f"{case_dir}: workspace.fixture {ws.fixture!r} is not a directory")
    if parsed.command is not None:
        cmd = parsed.command
        if cmd.stdin_file is not None:
            stdin = _inside(case_dir, cmd.stdin_file, "command.stdin_file", case_dir)
            if not stdin.is_file():
                raise CaseError(f"{case_dir}: command.stdin_file {cmd.stdin_file!r} not found")
        if cmd.cwd is not None and (Path(cmd.cwd).is_absolute() or ".." in Path(cmd.cwd).parts):
            raise CaseError(f"{case_dir}: command.cwd {cmd.cwd!r} must stay inside the clone")
    if parsed.plugin is not None:
        rel = Path(parsed.plugin.path)
        if rel.is_absolute() or ".." in rel.parts:
            raise CaseError(
                f"{case_dir}: plugin.path {parsed.plugin.path!r} must stay in the clone"
            )
    if parsed.inspect is not None:
        task_file = inspect_task_file(parsed.inspect.task)
        if task_file is not None:
            path = _inside(case_dir, task_file, "inspect.task", case_dir)
            if not path.is_file():
                raise CaseError(f"{case_dir}: inspect.task file {task_file!r} not found")
    try:
        record = EvalCase(
            case_id=parsed.case_id,
            suite=suite.name,
            kind=parsed.kind or suite.kind,
            split=suite.split,
            summary_id=parsed.summary_id,
            summary=parsed.summary,
            runner=parsed.runner or suite.runner,
            author=parsed.author,
            origin=parsed.origin,
            prompt=prompt or "",
            workspace=ws,
            grants=parsed.grants,
            graders=parsed.graders,
            command=parsed.command,
            plugin=parsed.plugin,
            inspect=parsed.inspect,
            vocabulary_exempt=parsed.vocabulary_exempt,
            validation=parsed.validation,
        )
    except ValidationError as exc:
        raise CaseError(f"{case_dir}: {exc}") from exc
    return LoadedCase(record=record, case_dir=case_dir, content_sha256=dir_digest(case_dir))


def suite_dir(cfg: Config, suite: Suite) -> Path:
    return cfg.cases_path / suite.name


def load_suite(cfg: Config, suite_name: str, case_ids: list[str] | None = None) -> list[LoadedCase]:
    suite = cfg.suite(suite_name)
    base = suite_dir(cfg, suite)
    if not base.is_dir():
        raise CaseError(f"suite {suite_name!r}: no directory {base}")
    cases = [
        load_case(d, suite)
        for d in sorted(base.iterdir())
        if d.is_dir() and d.name not in SKIP_DIRS
    ]
    if not cases:
        raise CaseError(f"suite {suite_name!r}: no cases under {base}")
    if case_ids:
        known = {c.case_id for c in cases}
        unknown = [c for c in case_ids if c not in known]
        if unknown:
            raise CaseError(f"suite {suite_name!r}: unknown case id(s) {unknown}")
        cases = [c for c in cases if c.case_id in case_ids]
    return cases


def case_set_sha256(cases: list[LoadedCase]) -> str:
    return sha256_text(canonical_json(sorted([c.case_id, c.content_sha256] for c in cases)))


def find_case_suite(cfg: Config, case_dir: Path) -> Suite:
    case_dir = case_dir.resolve()
    for suite in cfg.suites:
        if case_dir.parent == suite_dir(cfg, suite):
            return suite
    raise CaseError(f"{case_dir} is not a case directory of any configured suite")
