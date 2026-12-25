"""Process isolation for agent trials at the `score` tier, built on bubblewrap.

Two layers, both bwrap:

- The trial sandbox wraps the agent process. Its root is empty apart from the read-only system
  directories (`/usr`, `/etc` and the merged-`/usr` links), a private `/proc`, `/dev` and `/tmp`,
  and the mounts the runner lists: the case's clone and the trial `HOME` read-write, the agent
  executable and any declared read-only paths, and declared credentials read-only. Other
  repositories, the record store, the sealed store and every other transcript are never mounted,
  and only the environment the runner passes reaches the process.
- The shell guard wraps every shell command the agent starts. Claude Code runs each Bash tool
  call, hook and stdio MCP server through `CLAUDE_CODE_SHELL_PREFIX`; the guard re-enters bwrap
  with no network, a private PID namespace and `/proc`, tmpfs or `/dev/null` over every hidden
  path, the agent's own config directory read-only, and the hidden environment names removed
  before bwrap starts, so neither `/proc/*/environ` nor a credential file nor a network-served
  credential (an instance metadata endpoint) is readable from the agent's shell.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from togi.errors import EnvironmentRefused, IntegrityRefused

SYSTEM_RO = ("/usr", "/etc")
MERGED_USR = ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
RESOLVER = Path("/etc/resolv.conf")
GUARD_NAME = "s"  # trial-visible names stay neutral (vocabulary blinding)
PROBE_TIMEOUT_S = 30.0
REAP_GRACE_S = 2.0
_probed: dict[str, str] = {}


def run_probe(
    argv: list[str], timeout: float, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run argv in its own process group; on timeout the whole group is stopped, not only argv[0].

    Raises subprocess.TimeoutExpired after the group is gone.
    """
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop_group(proc)
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _stop_group(proc: subprocess.Popen[str]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.communicate(timeout=REAP_GRACE_S)
        except subprocess.TimeoutExpired:
            continue
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            break
    proc.wait()


@dataclass(frozen=True)
class Mount:
    source: Path
    target: Path
    writable: bool = False


@dataclass(frozen=True)
class Jail:
    mounts: tuple[Mount, ...]
    cwd: Path
    hidden: tuple[Path, ...] = ()  # targets the agent's shell must not read
    hidden_env: tuple[str, ...] = ()  # names the agent's shell must not see
    protected: tuple[Path, ...] = ()  # targets the agent's shell may read but never change


@dataclass(frozen=True)
class Protected:
    """Absolute host paths: `write` no trial process may change, `read` none may read."""

    write: tuple[Path, ...]
    read: tuple[Path, ...]


# Runs inside the trial sandbox before the trial: one line per protected path it could reach.
# A directory counts as writable when a file can be created in it, a file when it opens for
# append; readable when it lists or yields a byte.
_REACH_PROBE = r"""
for arg; do
  mode=${arg%%:*}; p=${arg#*:}
  if [ "$mode" = w ]; then
    if [ -d "$p" ]; then t=$(mktemp -p "$p" 2>/dev/null) && { rm -f "$t"; echo "w:$p"; }
    elif [ -e "$p" ]; then (: >> "$p") 2>/dev/null && echo "w:$p"; fi
  else
    if [ -d "$p" ]; then ls -A "$p" >/dev/null 2>&1 && echo "r:$p"
    elif [ -e "$p" ]; then head -c 1 "$p" >/dev/null 2>&1 && echo "r:$p"; fi
  fi
done
echo "probe-complete"
"""


def _system(path: Path) -> bool:
    return any(path.is_relative_to(d) for d in (*SYSTEM_RO, *MERGED_USR))


def forbidden(protected: Protected | None) -> tuple[Path, ...]:
    """Every protected path, write or read: no installation mount may hold one."""
    return () if protected is None else (*protected.write, *protected.read)


# python, python3, python3.N, python3.Nt, pypy, pypy3, pypy3.N; never python3-config and the like
INTERPRETER_NAME = re.compile(r"python(3(\.\d+t?)?)?|pypy(3(\.\d+)?)?")


def _python_named(name: str) -> bool:
    return INTERPRETER_NAME.fullmatch(name) is not None


def _interpreter(path: Path) -> bool:
    """The file path resolves to is named like a Python interpreter."""
    return _python_named(Path(os.path.realpath(path)).name)


def python_shim(name: str, path: Path) -> str | None:
    """Why executable `name`, found at path, is a script standing in for Python, or None.

    It is one when `name` or the file path resolves to is named like a Python interpreter and
    that file starts with `#!`. The shim is never run or followed: what it starts depends on the
    trial's environment and working directory, so its target cannot be mounted ahead of time.
    """
    real = Path(os.path.realpath(path))
    if not (_python_named(Path(name).name) or _python_named(real.name)):
        return None
    try:
        with real.open("rb") as fh:
            head = fh.readline(256)
    except OSError:
        return None
    if not head.startswith(b"#!"):
        return None
    shebang = head.decode("utf-8", "replace").strip()
    return f"{name} resolves to {real}, a script ({shebang}), not a Python interpreter"


def refuse_python_shims(shims: list[str], who: str, fixes: str) -> None:
    """Refuse before any trial when an executable the trial starts is a Python shim script."""
    if shims:
        raise EnvironmentRefused(
            f"{who}: {'; '.join(shims)}. The trial sandbox mounts an interpreter's installation "
            f"only for the interpreter itself, so whatever the shim starts would be missing. "
            f"{fixes}"
        )


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _stdlib_prefix(directory: Path) -> bool:
    """A standard library installation: `lib/python3.N/os.py` is a regular file, not a link."""
    return any(_regular(p) for p in directory.glob("lib/python3.*/os.py"))


def _venv_home(prefix: Path) -> Path | None:
    """The `home` of a venv: its `pyvenv.cfg` is a regular file naming exactly one absolute one."""
    cfg = prefix / "pyvenv.cfg"
    if not _regular(cfg):
        return None
    try:
        lines = cfg.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    pairs = (line.partition("=") for line in lines)
    homes = [value.strip() for key, sep, value in pairs if sep and key.strip() == "home"]
    if len(homes) != 1 or not Path(homes[0]).is_absolute():
        return None
    return Path(os.path.normpath(homes[0]))


def _widenable(prefix: Path, forbid: tuple[Path, ...]) -> bool:
    """A prefix may be mounted whole only when it holds neither the user's home nor a forbidden
    path (the record store, a sealed case, any protected target)."""
    real = prefix.resolve()
    return not any(p.resolve().is_relative_to(real) for p in (Path.home(), *forbid))


def _venv_base(venv: Path, home: Path, forbid: tuple[Path, ...]) -> Path | None:
    """The base installation a venv's `home` names, when it really is the venv interpreter's base
    (a `bin/python*` resolves into home, or for `--copies` home holds a regular interpreter of
    the same name) and a widenable stdlib prefix."""
    base = home.parent
    if not (_stdlib_prefix(base) and _widenable(base, forbid)):
        return None
    real_home = home.resolve()
    pythons = [p for p in (venv / "bin").glob("python*") if p.is_file() and _python_named(p.name)]
    linked = any(p.resolve().is_relative_to(real_home) for p in pythons)
    copied = any(
        _regular(p) and p.name.startswith("python3.") and _regular(home / p.name) for p in pythons
    )
    return base if linked or copied else None


def visible_at(
    path: Path, directory: bool = False, install: bool = False, forbid: tuple[Path, ...] = ()
) -> list[Mount]:
    """Read-only mounts that make path usable inside the sandbox under the name it has here.

    A directory is mounted from its real location at its own name. For a file, the directory of
    each hop of its symlink chain is, so an executable reached through links (a venv's python, a
    launcher in ~/.local/bin) runs under the same name. With `install`, and when path resolves
    to a file named like a Python interpreter (`INTERPRETER_NAME`), a hop in a `bin` directory
    brings the installation above it only when that directory is an interpreter prefix
    (`lib/python3.N/os.py` is a regular file, or a regular `pyvenv.cfg` names one absolute
    `home`) that holds neither the user's home nor any `forbid` path; a venv also brings the base
    installation its `home` names, under the same test. Any other `bin` (a home-level
    `~/.local/bin`) is mounted alone. System directories are already mounted.
    """
    mounts: list[Mount] = []
    hop = Path(os.path.abspath(path))
    widen = install and not directory and _interpreter(hop)
    for _ in range(40):
        target = hop if directory else hop.parent
        if widen and target.name == "bin":
            prefix = target.parent
            home = _venv_home(prefix)
            if (home is not None or _stdlib_prefix(prefix)) and _widenable(prefix, forbid):
                target = prefix
                base = _venv_base(prefix, home, forbid) if home is not None else None
                if base is not None and not _system(base):
                    mounts.append(Mount(base.resolve(), base))
        if not _system(target) and target.exists():
            mounts.append(Mount(target.resolve(), target))
        if directory or not hop.is_symlink():
            break
        hop = Path(os.path.abspath(hop.parent / os.readlink(hop)))
    return mounts


def aliases(jail: Jail, path: Path) -> list[Path]:
    """Every path inside the sandbox where host path (or part of it) is visible.

    Only the system directories and the jail's mounts show host files; any other path inside the
    sandbox (a directory bwrap made on its own tmpfs to hold a mount point) is the sandbox's own.
    """
    system = [Path(d) for d in (*SYSTEM_RO, *MERGED_USR)]
    found = [path] if any(path.is_relative_to(d) for d in system) else []
    for m in jail.mounts:
        source = m.source.resolve()
        if path.is_relative_to(source):
            found.append(m.target / path.relative_to(source))
        elif source.is_relative_to(path):
            found.append(m.target)
    return list(dict.fromkeys(found))


def _sandbox_args(bwrap_path: str, jail: Jail, guard: Path | None) -> list[str]:
    args = [bwrap_path, "--unshare-all", "--share-net", "--die-with-parent", "--new-session"]
    args += system_args()
    for m in jail.mounts:
        flag = "--bind" if m.writable else "--ro-bind"
        args += [flag, str(m.source), str(m.target)]
    if guard is not None:
        args += ["--ro-bind", str(guard), str(guard)]
    if not any(Path(bwrap_path).is_relative_to(d) for d in SYSTEM_RO):
        args += ["--ro-bind", bwrap_path, bwrap_path]
    return [*args, "--chdir", str(jail.cwd)]


def probe_reach(prefix: list[str], targets: list[str], who: str) -> None:
    """Run the reach probe under prefix (a launcher argv ending where the command goes).

    targets are `w:<path>` and `r:<path>`. Raises IntegrityRefused naming every reachable path,
    and also when the probe cannot run or does not finish: nothing passes unchecked.
    """
    argv = [*prefix, "/bin/sh", "-c", _REACH_PROBE, "sh", *dict.fromkeys(targets)]
    try:
        out = run_probe(argv, 120, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IntegrityRefused(f"the reach check for {who} could not run: {exc}") from exc
    lines = out.stdout.splitlines()
    if out.returncode != 0 or not lines or lines[-1] != "probe-complete":
        raise IntegrityRefused(
            f"the reach check for {who} did not complete: {out.stderr.strip()[:200]}"
        )
    hits = lines[:-1]
    if hits:
        named = ", ".join(("writable " if h[0] == "w" else "readable ") + h[2:] for h in hits)
        raise IntegrityRefused(f"{who} could reach protected paths: {named}")


def check_reach(
    bwrap_path: str, jail: Jail, guard: Path | None, protected: Protected | None
) -> None:
    """Probe, inside this exact sandbox, every protected path; refuse when any is reachable.

    The probe runs with the trial's own mounts, so it tests what the trial process can do, not
    what the mount list claims. A probe that cannot run refuses too: no trial runs unchecked.
    """
    if protected is None:
        raise IntegrityRefused("no protected paths were given, so the trial cannot be checked")
    targets = [f"w:{a}" for p in protected.write for a in aliases(jail, p.resolve())]
    targets += [f"r:{a}" for p in protected.read for a in aliases(jail, p.resolve())]
    prefix = [*_sandbox_args(bwrap_path, jail, guard), "--"]
    probe_reach(prefix, targets, "a trial process")


HARD_LINK_WALK_LIMIT = 100_000  # files per walked root; past it the check refuses


def _files(root: Path, limit: int) -> Iterator[Path]:
    if not root.is_dir():
        yield from [root] if root.is_file() else []
        return
    count = 0
    for dirpath, _, names in os.walk(root):
        for name in names:
            count += 1
            if count > limit:
                raise IntegrityRefused(
                    f"more than {limit} files under {root}, so its hard links cannot be checked"
                )
            yield Path(dirpath) / name


def refuse_hard_links(
    writable: list[Path], protected: Protected, limit: int = HARD_LINK_WALK_LIMIT
) -> None:
    """Refuse a writable mount holding a hard link to a protected file.

    A mount path check cannot see that two names share one inode, so every multiply-linked
    regular file under the writable mounts is matched by (st_dev, st_ino) against the files under
    the protected write paths. Raises IntegrityRefused naming each pair.
    """
    linked: dict[tuple[int, int], Path] = {}
    for root in writable:
        for path in _files(root, limit):
            st = path.lstat()
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                linked[(st.st_dev, st.st_ino)] = path
    if not linked:
        return
    hits = []
    for target in protected.write:
        for path in _files(target, limit):
            st = path.lstat()
            if (st.st_dev, st.st_ino) in linked:
                hits.append(f"{linked[(st.st_dev, st.st_ino)]} is a hard link to {path}")
    if hits:
        raise IntegrityRefused("the trial could write protected files: " + "; ".join(hits))


def bwrap() -> str:
    """The bwrap binary, after one probe that it can build a namespace on this host."""
    path = shutil.which("bwrap")
    if path is None:
        raise EnvironmentRefused("bubblewrap (bwrap) is required to isolate an agent trial")
    path = os.path.realpath(path)
    if path not in _probed:
        # Both layers: the trial sandbox, and the shell guard's sandbox nested inside it.
        visible = [] if any(Path(path).is_relative_to(d) for d in SYSTEM_RO) else [
            "--ro-bind", path, path
        ]  # fmt: skip
        inner = [path, "--dev-bind", "/", "/", "--unshare-net", "--unshare-pid"]
        inner += ["--proc", "/proc", "--", "/bin/sh", "-c", "exit 0"]
        try:
            probe = run_probe(
                [
                    path,
                    "--unshare-all",
                    "--die-with-parent",
                    *system_args(),
                    *visible,
                    "--",
                    *inner,
                ],
                PROBE_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EnvironmentRefused(
                f"the bubblewrap namespace probe did not finish on this host: {exc}"
            ) from exc
        if probe.returncode != 0:
            raise EnvironmentRefused(
                "bubblewrap cannot create the trial sandbox and its nested shell sandbox here: "
                f"{probe.stderr.strip()[:200]}"
            )
        _probed[path] = path
    return path


def system_args() -> list[str]:
    args: list[str] = []
    for d in SYSTEM_RO:
        if Path(d).is_dir():
            args += ["--ro-bind", d, d]
    for d in MERGED_USR:
        p = Path(d)
        if p.is_symlink():
            args += ["--symlink", os.readlink(p), d]
        elif p.is_dir():
            args += ["--ro-bind", d, d]
    resolver = RESOLVER.resolve()
    if resolver.exists() and not any(resolver.is_relative_to(d) for d in SYSTEM_RO):
        args += ["--ro-bind", str(resolver.parent), str(resolver.parent)]
    return [*args, "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]


def write_guard(path: Path, bwrap_path: str, jail: Jail) -> Path:
    """Write the shell guard script the agent's shell commands run through."""
    sources = {m.target: m.source for m in jail.mounts}
    inner = [bwrap_path, "--dev-bind", "/", "/", "--unshare-net", "--unshare-pid"]
    inner += ["--die-with-parent", "--proc", "/proc"]
    for target in jail.hidden:
        source = sources.get(target, target)
        if source.is_dir():
            inner += ["--tmpfs", str(target)]
        else:
            inner += ["--ro-bind", "/dev/null", str(target)]
    for target in jail.protected:
        inner += ["--ro-bind", str(target), str(target)]
    unset = [part for name in jail.hidden_env for part in ("-u", name)]
    command = ["/usr/bin/env", *unset, *inner, "--", "bash", "-c"]
    body = " ".join(shlex.quote(p) for p in command) + ' "$1"\n'
    path.write_text("#!/bin/sh\nexec " + body, encoding="utf-8")
    path.chmod(0o555)
    return path


def wrap(
    bwrap_path: str,
    jail: Jail,
    guard: Path | None,
    argv: list[str],
    protected: Protected | None,
) -> list[str]:
    """The argv that runs argv inside the trial sandbox, after the reach check passed."""
    check_reach(bwrap_path, jail, guard, protected)
    return [*_sandbox_args(bwrap_path, jail, guard), "--", *argv]
