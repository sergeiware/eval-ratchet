"""What the two Claude Code runners share: settings, the sandboxed launch, and credential errors.

A trial's agent process starts inside `togi.sandbox`'s trial sandbox with only the
environment built here: `PATH`, `LANG`, a fresh `HOME`, the case's enumerated names, the
runner's `pass_env` and `credential_env` names and its literal `set_env` values. Every shell the
agent starts runs through the shell guard, which removes the `credential_env` names and hides the
`credential_paths` mounts. The trial's user settings deny the file tools those same paths, the
agent's own config directory and `/proc`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from togi import sandbox
from togi.config import expand_home, home_path
from togi.errors import EnvironmentRefused
from togi.protocols import RunnerIdentity, TrialWorkspace
from togi.runners.command import run_process

ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Text Claude Code prints when its own login fails; a host-specific route adds its own patterns.
DEFAULT_CREDENTIAL_ERRORS = [
    "authentication_error",
    "Invalid API key",
    "Please run /login",
    "OAuth token has expired",
]
BASE_PATH = "/usr/local/bin:/usr/bin:/bin"
ENGINE_SET = (
    "PATH",
    "HOME",
    "LANG",
    "TMPDIR",
    "CLAUDE_CODE_SHELL_PREFIX",
    "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
)


class AgentSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    executable: str = "claude"
    model: str = Field(min_length=1)
    effort: str | None = None
    max_turns: int = Field(ge=1)
    per_trial_cap_usd: float = Field(gt=0)
    max_input_tokens_per_call: int = Field(ge=1)
    max_output_tokens_per_call: int = Field(ge=1)
    timeout_s: float = Field(default=600, gt=0)
    pass_env: list[str] = Field(default_factory=list)
    set_env: dict[str, str] = Field(default_factory=dict)
    credential_env: list[str] = Field(default_factory=list)
    credential_paths: list[str] = Field(default_factory=list)
    ro_paths: list[str] = Field(default_factory=list)
    credential_error_patterns: list[str] = Field(
        default_factory=lambda: list(DEFAULT_CREDENTIAL_ERRORS)
    )
    settings: dict[str, Any] = Field(default_factory=dict)

    @field_validator("pass_env", "credential_env")
    @classmethod
    def _names(cls, names: list[str]) -> list[str]:
        bad = [n for n in names if not ENV_NAME.match(n)]
        if bad:
            raise ValueError(f"not environment variable names: {bad}")
        return names

    @field_validator("credential_paths", "ro_paths")
    @classmethod
    def _absolute(cls, paths: list[str]) -> list[str]:
        bad = [p for p in paths if not home_path(p).is_absolute()]
        if bad:
            raise ValueError(f"paths must be absolute or start with ~ or $HOME: {bad}")
        return paths

    @model_validator(mode="after")
    def _no_engine_names(self) -> AgentSettings:
        names = [*self.set_env, *self.pass_env, *self.credential_env]
        clash = sorted(set(names) & set(ENGINE_SET))
        if clash:
            raise ValueError(f"the engine sets {clash} itself")
        overlap = sorted(set(self.credential_env) & set([*self.set_env, *self.pass_env]))
        if overlap:
            raise ValueError(f"{overlap} are credentials and also passed to the agent's shell")
        return self


def agent_identity(
    settings: AgentSettings,
    version: str,
    overshoot_calls: int,
    limits: dict[str, Any],
    plugin_arm: str | None = None,
) -> RunnerIdentity:
    return RunnerIdentity(
        agent_model=settings.model,
        effort=settings.effort,
        runner_version=version,
        resource_limits={
            "max_turns": settings.max_turns,
            "per_trial_cap_usd": settings.per_trial_cap_usd,
            "timeout_s": settings.timeout_s,
            **limits,
        },
        spends=True,
        per_trial_cap_usd=settings.per_trial_cap_usd,
        call_max_input_tokens=settings.max_input_tokens_per_call,
        call_max_output_tokens=settings.max_output_tokens_per_call,
        overshoot_calls=overshoot_calls,
        plugin_arm=plugin_arm,  # type: ignore[arg-type]
    )


def trial_base(workspace: TrialWorkspace) -> Path:
    """The neutral directory holding the clone and HOME; never mounted into the sandbox."""
    return workspace.home.parent


def _credential_mounts(paths: list[str], home: Path) -> list[sandbox.Mount]:
    real_home = Path.home().resolve()
    mounts = []
    for raw in paths:
        source = home_path(raw).resolve()
        if not source.exists():
            raise EnvironmentRefused(f"credential path {raw} does not exist")
        target = (
            home / source.relative_to(real_home) if source.is_relative_to(real_home) else source
        )
        mounts.append(sandbox.Mount(source, target))
    return mounts


def _deny_rules(paths: list[Path], sources: dict[Path, Path]) -> list[str]:
    rules = []
    for target in paths:
        pattern = f"/{target}/**" if sources.get(target, target).is_dir() else f"/{target}"
        rules += [f"Read({pattern})", f"Edit({pattern})"]
    return rules


def write_user_settings(home: Path, extra: dict[str, Any], deny: list[str]) -> Path:
    settings = json.loads(json.dumps(extra))
    permissions = settings.setdefault("permissions", {})
    permissions["deny"] = [*permissions.get("deny", []), *deny]
    path = home / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return path


def launch(
    settings: AgentSettings,
    workspace: TrialWorkspace,
    argv_tail: list[str],
    stdout_path: Path,
    stderr_path: Path,
    stdin_path: Path | None = None,
    writable: tuple[Path, ...] = (),
    hidden: tuple[Path, ...] = (),
) -> tuple[str, int | None, int | None]:
    """Run `<executable> <argv_tail>` inside the trial sandbox; return run_process's tuple.

    `writable` directories are mounted read-write for the agent process and hidden from its
    shell, for runner output the agent must not change.
    """
    found = shutil.which(expand_home(settings.executable))
    if found is None:
        raise EnvironmentRefused(f"agent executable {settings.executable!r} is not on PATH")
    exe = Path(os.path.realpath(found))
    bwrap_path = sandbox.bwrap()
    home = workspace.home
    creds = _credential_mounts(settings.credential_paths, home)
    ro = []
    for raw in settings.ro_paths:
        path = home_path(raw).resolve()
        if not path.exists():
            raise EnvironmentRefused(f"ro_paths entry {raw} does not exist")
        ro.append(sandbox.Mount(path, path))
    mounts = (
        sandbox.Mount(workspace.path, workspace.path, writable=True),
        sandbox.Mount(home, home, writable=True),
        sandbox.Mount(exe.parent, exe.parent),
        *ro,
        *creds,
        *(sandbox.Mount(p, p, writable=True) for p in writable),
    )
    secret_targets = tuple(m.target for m in creds)
    config_dir = home / ".claude"
    jail = sandbox.Jail(
        mounts=mounts,
        cwd=workspace.path,
        hidden=(*secret_targets, *writable, *hidden),
        hidden_env=tuple(settings.credential_env),
        protected=(config_dir,),
    )
    sources = {m.target: m.source for m in mounts}
    deny = _deny_rules([*jail.hidden], sources)
    deny += ["Read(//proc/**)", f"Edit(/{config_dir}/**)"]
    write_user_settings(home, settings.settings, deny)
    guard = sandbox.write_guard(trial_base(workspace) / sandbox.GUARD_NAME, bwrap_path, jail)

    env = {
        "PATH": f"{exe.parent}:{BASE_PATH}",
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "HOME": str(home),
        "TMPDIR": "/tmp",
    }
    for name in (*workspace.env, *settings.pass_env, *settings.credential_env):
        if name in os.environ:
            env[name] = os.environ[name]
    env.update(settings.set_env)
    env["CLAUDE_CODE_SHELL_PREFIX"] = str(guard)
    env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
    env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(settings.max_output_tokens_per_call)
    argv = sandbox.wrap(bwrap_path, jail, guard, [str(exe), *argv_tail], workspace.protected)
    return run_process(
        argv, workspace.path, env, stdout_path, stderr_path, settings.timeout_s, stdin_path
    )


def credential_error(patterns: list[str], *texts: str) -> str | None:
    """The first credential-error pattern found in texts, case-insensitively."""
    for pattern in patterns:
        for text in texts:
            if pattern.lower() in text.lower():
                return pattern
    return None


def read_text(path: Path, limit: int = 200_000) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as fh:
        return fh.read(limit).decode("utf-8", "replace")
