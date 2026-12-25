"""Deterministic graders: exit_code, command, file_exists, regex (contract section 4)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from togi.protocols import TrialResult, TrialWorkspace
from togi.records import EvalCase, GraderResult
from togi.runners.command import run_process, trial_env


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExitCodeSpec(Spec):
    equals: int


class CommandGraderSpec(Spec):
    argv: list[str] = Field(min_length=1)
    expect_exit: int = 0
    timeout_s: float = Field(default=60, gt=0)


class FileExistsSpec(Spec):
    path: str = Field(min_length=1)
    exists: bool = True


class RegexSpec(Spec):
    target: Literal["stdout", "stderr", "file"]
    pattern: str
    path: str | None = None
    absent: bool = False

    @model_validator(mode="after")
    def _check(self) -> RegexSpec:
        if (self.target == "file") != (self.path is not None):
            raise ValueError("path is required for target 'file' and only for it")
        try:
            re.compile(self.pattern)
        except re.error as exc:
            raise ValueError(f"pattern does not compile: {exc}") from exc
        return self


def _inside_clone(workspace: TrialWorkspace, rel: str) -> Path | None:
    root = workspace.path.resolve()
    target = (root / rel).resolve()
    return target if target.is_relative_to(root) else None


class _Base:
    type: str
    deterministic = True
    reads_clone = True  # the engine restores protected paths in the clone before it grades
    spec_model: type[Spec]

    def validate_spec(self, spec: dict[str, Any]) -> Spec:
        return self.spec_model.model_validate(spec)

    def _result(self, passed: bool | None, detail: str) -> GraderResult:
        return GraderResult(type=self.type, passed=passed, blocking=True, detail=detail[:200])


class ExitCodeGrader(_Base):
    type = "exit_code"
    reads_clone = False
    spec_model = ExitCodeSpec

    def grade(
        self, case: EvalCase, spec: dict[str, Any], result: TrialResult, workspace: TrialWorkspace
    ) -> GraderResult:
        want = self.validate_spec(spec).equals
        got = result.exit_code
        return self._result(got == want, f"exit code {got}, want {want}")


class CommandGrader(_Base):
    type = "command"
    spec_model = CommandGraderSpec

    def grade(
        self, case: EvalCase, spec: dict[str, Any], result: TrialResult, workspace: TrialWorkspace
    ) -> GraderResult:
        s = self.validate_spec(spec)
        out = workspace.artifacts_dir / "grader-command.stdout.txt"
        err = workspace.artifacts_dir / "grader-command.stderr.txt"
        env = trial_env(workspace.env, workspace.home)
        state, code, _ = run_process(s.argv, workspace.path, env, out, err, s.timeout_s)
        if state != "completed":
            return self._result(False, f"grader command {state}")
        return self._result(
            code == s.expect_exit, f"grader command exit {code}, want {s.expect_exit}"
        )


class FileExistsGrader(_Base):
    type = "file_exists"
    spec_model = FileExistsSpec

    def grade(
        self, case: EvalCase, spec: dict[str, Any], result: TrialResult, workspace: TrialWorkspace
    ) -> GraderResult:
        s = self.validate_spec(spec)
        target = _inside_clone(workspace, s.path)
        if target is None:
            return self._result(None, f"path {s.path!r} escapes the clone")
        exists = target.exists()
        return self._result(exists == s.exists, f"{s.path} exists={exists}, want {s.exists}")


class RegexGrader(_Base):
    type = "regex"
    spec_model = RegexSpec

    def grade(
        self, case: EvalCase, spec: dict[str, Any], result: TrialResult, workspace: TrialWorkspace
    ) -> GraderResult:
        s = self.validate_spec(spec)
        if s.target == "file":
            source = _inside_clone(workspace, s.path or "")
            if source is None:
                return self._result(None, f"path {s.path!r} escapes the clone")
        else:
            source = result.stdout_path if s.target == "stdout" else result.stderr_path
        if source is None or not source.is_file():
            return self._result(False, f"{s.target} not available")
        text = source.read_text(encoding="utf-8", errors="replace")
        found = re.search(s.pattern, text, re.MULTILINE) is not None
        want = not s.absent
        return self._result(found == want, f"{s.target} match={found}, want {want}")
