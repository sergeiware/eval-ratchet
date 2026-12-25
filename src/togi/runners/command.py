"""The built-in `command` runner: one subprocess per trial in the sealed clone.

The process runs inside the trial sandbox (`togi.sandbox`): the clone and the trial `HOME`
read-write, the system directories, the directories holding its executable and `requires`
executables (with the interpreter installation each belongs to) and any `ro_paths` read-only,
any `rw_paths` read-write, and nothing else of the host's files. The reach
check refuses a trial whose `rw_paths` cover a protected path.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from togi import __version__, sandbox
from togi.config import home_path
from togi.logging import get_logger
from togi.protocols import RunnerIdentity, TrialResult, TrialSpec, TrialWorkspace
from togi.records import EvalCase

BASE_ENV = ("PATH", "LANG")
SHIM_FIXES = (
    "Put a real interpreter first on the run's PATH, name the interpreter by absolute path, or "
    "add its installation prefix to [runners.command] ro_paths."
)


class CommandSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timeout_s: float = Field(default=120, gt=0)
    ro_paths: list[str] = Field(default_factory=list)  # extra read-only mounts for the process
    rw_paths: list[str] = Field(default_factory=list)  # extra read-write mounts, e.g. a state dir


def trial_env(names: tuple[str, ...], home: Path) -> dict[str, str]:
    """PATH and LANG, HOME set to the trial's own directory, and the case's named variables."""
    env = {name: os.environ[name] for name in BASE_ENV if name in os.environ}
    env.setdefault("LANG", "C.UTF-8")
    for name in names:
        if name in os.environ:
            env[name] = os.environ[name]
    env["HOME"] = str(home)
    return env


def trial_argv(case: EvalCase) -> list[str]:
    if case.command is not None:
        return list(case.command.argv)
    return ["bash", "-c", case.prompt]


def executables(case: EvalCase) -> list[str]:
    """The names the trial sandbox resolves and mounts: argv[0] when it is a bare name or an
    absolute path (a relative path lies in the clone, already mounted), then `requires`."""
    argv0 = trial_argv(case)[0]
    first = [argv0] if "/" not in argv0 or os.path.isabs(argv0) else []
    return [*first, *(case.command.requires if case.command else [])]


def run_process(
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    stdout_path: Path,
    stderr_path: Path,
    timeout_s: float,
    stdin_path: Path | None = None,
) -> tuple[str, int | None, int | None]:
    """Run argv in its own process group; return (exit_state, exit_code, pid)."""
    stdin = stdin_path.open("rb") if stdin_path else subprocess.DEVNULL
    try:
        with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=env,
                    stdin=stdin,
                    stdout=out,
                    stderr=err,
                    start_new_session=True,
                )
            except OSError as exc:
                err.write(f"togi: could not start {argv[0]!r}: {exc.strerror}\n".encode())
                return "error", None, None
            try:
                code = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                return "timeout", None, proc.pid
            return "completed", code, proc.pid
    finally:
        if stdin_path:
            stdin.close()


def jail(settings: CommandSettings, workspace: TrialWorkspace, cwd: Path, names: list[str],
         path: str | None) -> sandbox.Jail:  # fmt: skip
    """The trial sandbox: clone, HOME and rw_paths writable; executables and ro_paths read-only."""
    ro: list[sandbox.Mount] = []
    forbid = sandbox.forbidden(workspace.protected)
    for name in names:
        found = shutil.which(name, path=path)
        if found is not None:
            ro += sandbox.visible_at(Path(found), install=True, forbid=forbid)
    for raw in settings.ro_paths:
        extra = home_path(raw)
        ro += sandbox.visible_at(extra, directory=extra.is_dir())
    rw = [home_path(raw) for raw in settings.rw_paths]
    mounts = (
        sandbox.Mount(workspace.path, workspace.path, writable=True),
        sandbox.Mount(workspace.home, workspace.home, writable=True),
        *dict.fromkeys(ro),
        *(sandbox.Mount(extra, extra, writable=True) for extra in rw),
    )
    return sandbox.Jail(mounts=mounts, cwd=cwd)


class CommandRunner:
    reach_checked = True  # it launches every trial through sandbox.wrap, so the reach check runs
    name = "command"

    def __init__(self, settings: dict[str, Any]) -> None:
        self.settings = CommandSettings.model_validate(settings)

    def identity(self) -> RunnerIdentity:
        return RunnerIdentity(
            agent_model=None,
            effort=None,
            runner_version=__version__,
            resource_limits={"timeout_s": self.settings.timeout_s},
        )

    def check_case(self, case: EvalCase) -> None:
        """Before any trial: refuse a Python shim script among the executables, unless
        `ro_paths` is set, when it only warns (those mounts may hold what the shim starts). A
        shim named more than once is reported once, under the first name that found it."""
        path = os.environ.get("PATH")
        by_file: dict[str, str] = {}
        for name in executables(case):
            found = shutil.which(name, path=path)
            shim = sandbox.python_shim(name, Path(found)) if found else None
            if shim is not None:
                by_file.setdefault(os.path.realpath(found), shim)
        shims = list(by_file.values())
        if shims and self.settings.ro_paths:
            get_logger().warning("sandbox.python_shim", case=case.case_id, found="; ".join(shims))
            return
        sandbox.refuse_python_shims(shims, f"case {case.case_id}", SHIM_FIXES)

    def run_trial(self, case: EvalCase, workspace: TrialWorkspace, trial: TrialSpec) -> TrialResult:
        cmd = case.command
        cwd = workspace.path / cmd.cwd if cmd and cmd.cwd else workspace.path
        stdin = workspace.case_dir / cmd.stdin_file if cmd and cmd.stdin_file else None
        stdout_path = workspace.artifacts_dir / "stdout.txt"
        stderr_path = workspace.artifacts_dir / "stderr.txt"
        started = datetime.now(UTC)
        env = trial_env(workspace.env, workspace.home)
        required = cmd.requires if cmd else []
        missing = [n for n in required if shutil.which(n, path=env.get("PATH")) is None]
        if missing:
            reason = f"required executable(s) missing from PATH: {', '.join(missing)}"
            stderr_path.write_text(reason + "\n", encoding="utf-8")
            return TrialResult(
                exit_state="error",
                exit_code=None,
                stdout_path=None,
                stderr_path=stderr_path,
                transcript_path=None,
                started_at=started,
                ended_at=datetime.now(UTC),
                refusal=reason,
            )
        argv = trial_argv(case)
        bare = "/" not in argv[0]
        startable = shutil.which(argv[0], path=env.get("PATH")) if bare else (cwd / argv[0])
        if startable is None or not Path(startable).exists():
            text = f"togi: could not start {argv[0]!r}: No such file or directory\n"
            stderr_path.write_text(text, encoding="utf-8")
            stdout_path.write_text("", encoding="utf-8")
            return TrialResult(
                exit_state="error",
                exit_code=None,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                transcript_path=None,
                started_at=started,
                ended_at=datetime.now(UTC),
            )
        box = jail(self.settings, workspace, cwd, executables(case), env.get("PATH"))
        bwrap_path = sandbox.bwrap()
        if self.settings.rw_paths and workspace.protected is not None:
            rw = [home_path(raw) for raw in self.settings.rw_paths]
            sandbox.refuse_hard_links(rw, workspace.protected)
        state, code, pid = run_process(
            sandbox.wrap(bwrap_path, box, None, argv, workspace.protected),
            cwd,
            env,
            stdout_path,
            stderr_path,
            self.settings.timeout_s,
            stdin,
        )
        return TrialResult(
            exit_state=state,
            exit_code=code,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            transcript_path=None,
            started_at=started,
            ended_at=datetime.now(UTC),
            usage={"process_id": pid},
        )
