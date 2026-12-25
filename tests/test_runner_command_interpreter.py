"""A command trial runs an interpreter installed outside the system directories.

The interpreter fixture is built once per session from the test runner's own Python: its binary,
shared library and standard library are copied into a fresh prefix under the session's tmp dir,
so the tests need no network and no interpreter but the one running them.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import sysconfig
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, write_case, write_config
from togi.store import Store

VERSION = f"python{sys.version_info.major}.{sys.version_info.minor}"
SKIP = ("site-packages", "dist-packages", "__pycache__", "test", "idlelib", "tkinter", "turtledemo")


@pytest.fixture(scope="session")
def prefix(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A python-build-standalone style installation: bin/python3.N beside lib/python3.N."""
    root = tmp_path_factory.mktemp("interp") / "install"
    base = Path(sys.base_prefix)
    (root / "bin").mkdir(parents=True)
    shutil.copy2(base / "bin" / VERSION, root / "bin" / VERSION)
    (root / "lib").mkdir()
    for lib in (base / "lib").glob("libpython3*.so*"):
        shutil.copy2(lib, root / "lib" / lib.name)
    shutil.copytree(
        Path(sysconfig.get_path("stdlib")),
        root / "lib" / VERSION,
        ignore=shutil.ignore_patterns(*SKIP),
        dirs_exist_ok=True,
    )
    (root / "bin" / "python3").symlink_to(VERSION)
    return root


def run_argv(
    tmp_path: Path,
    path_dir: Path,
    argv: list[str],
    records: Path | None = None,
    env: dict[str, str] | None = None,
    requires: list[str] | None = None,
    extra: str = "",
):
    root = tmp_path / "p"
    records = records or tmp_path / "rec"
    cfg = write_config(root, records, extra=extra)
    body = (
        f'prompt = "x"\n[command]\nargv = {json.dumps(argv)}\n'
        f"requires = {json.dumps(requires or [])}\n"
        '[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
    )
    write_case(root, "c1", body)
    env = {"PATH": f"{path_dir}:/usr/bin:/bin", **(env or {})}
    result = cli("run", "--suite", "s", "--config", str(cfg), env=env)
    records_list = (
        Store(records).read_records(result.stdout.strip()) if result.exit_code == 0 else []
    )
    return result, records_list


def run_python(tmp_path: Path, path_dir: Path, code: str, **kwargs):
    return run_argv(tmp_path, path_dir, ["python3", "-c", code], **kwargs)


def hidden(*paths: Path) -> str:
    """Trial code that exits non-zero when any of paths is visible inside the sandbox."""
    names = [str(p) for p in paths]
    return f"import os, sys; sys.exit(any(os.path.exists(p) for p in {names!r}))"


def assert_passed(result, records) -> None:
    assert result.exit_code == 0, result.stdout + result.stderr
    assert [r.outcome for r in records] == ["pass"]


def launcher_dir(root: Path, prefix: Path, landmark: bool) -> Path:
    """root/bin/python3 links to the real interpreter; root holds a secret beside it, and with
    landmark a regular lib/python3.N/os.py, so root itself looks like an interpreter prefix."""
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "python3").symlink_to(prefix / "bin" / VERSION)
    (root / "secret").write_text("s", encoding="utf-8")
    if landmark:
        (root / "lib" / VERSION).mkdir(parents=True)
        (root / "lib" / VERSION / "os.py").write_text("", encoding="utf-8")
    return root


def stray_landmark(root: Path, kind: str, elsewhere: Path) -> None:
    stdlib = root / "lib" / VERSION
    cfg = root / "pyvenv.cfg"
    if kind == "os_py_directory":
        (stdlib / "os.py").mkdir(parents=True)
    elif kind == "os_py_dangling_symlink":
        stdlib.mkdir(parents=True)
        (stdlib / "os.py").symlink_to(root / "missing.py")
    elif kind == "os_py_symlink":
        stdlib.mkdir(parents=True)
        (stdlib / "os.py").symlink_to(elsewhere / "lib" / VERSION / "os.py")
    elif kind == "pyvenv_cfg_symlink":
        real = root.parent / "real.cfg"
        real.write_text(f"home = {elsewhere / 'bin'}\n", encoding="utf-8")
        cfg.symlink_to(real)
    elif kind == "pyvenv_cfg_without_home":
        cfg.write_text("include-system-site-packages = false\n", encoding="utf-8")
    elif kind == "pyvenv_cfg_relative_home":
        cfg.write_text("home = bin\n", encoding="utf-8")
    elif kind == "pyvenv_cfg_two_homes":
        cfg.write_text(f"home = {elsewhere / 'bin'}\nhome = {elsewhere / 'bin'}\n", "utf-8")


@needs_bwrap
def test_given_an_interpreter_from_a_non_system_prefix_when_a_command_trial_runs_then_it_finds_its_stdlib(
    tmp_path: Path, prefix: Path
) -> None:
    code = f"import json, sys; sys.exit(sys.prefix != {str(prefix)!r})"
    result, records = run_python(tmp_path, prefix / "bin", code)
    assert result.exit_code == 0, result.stdout + result.stderr
    assert [r.outcome for r in records] == ["pass"]


@needs_bwrap
def test_given_a_launcher_in_a_home_level_bin_when_a_command_trial_runs_then_its_parent_stays_unmounted(
    tmp_path: Path, prefix: Path
) -> None:
    local = tmp_path / "h" / ".local"
    (local / "bin").mkdir(parents=True)
    (local / "bin" / "python3").symlink_to(prefix / "bin" / VERSION)
    records = local / "state" / "rec"
    code = f"import os, sys; sys.exit(os.path.exists({str(local / 'state')!r}))"
    result, records_list = run_python(tmp_path, local / "bin", code, records=records)
    assert result.exit_code == 0, result.stdout + result.stderr
    assert "could reach protected paths" not in result.stdout + result.stderr
    assert [r.outcome for r in records_list] == ["pass"]


@needs_bwrap
@pytest.mark.parametrize("copies", [False, True], ids=["symlinked", "copied"])
def test_given_a_venv_interpreter_when_a_command_trial_runs_then_it_runs_inside_its_venv(
    tmp_path: Path, prefix: Path, copies: bool
) -> None:
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(
        f"home = {prefix / 'bin'}\ninclude-system-site-packages = false\n", encoding="utf-8"
    )
    if copies:
        for name in ("python3", VERSION):
            shutil.copy2(prefix / "bin" / VERSION, venv / "bin" / name)
    else:
        (venv / "bin" / "python3").symlink_to(prefix / "bin" / VERSION)
    code = (
        f"import json, sys; sys.exit(sys.prefix != {str(venv)!r} "
        f"or sys.base_prefix != {str(prefix)!r})"
    )
    result, records = run_python(tmp_path, venv / "bin", code)
    assert result.exit_code == 0, result.stdout + result.stderr
    assert [r.outcome for r in records] == ["pass"]


STRAY = [
    "os_py_directory",
    "os_py_dangling_symlink",
    "os_py_symlink",
    "pyvenv_cfg_symlink",
    "pyvenv_cfg_without_home",
    "pyvenv_cfg_relative_home",
    "pyvenv_cfg_two_homes",
]


@needs_bwrap
@pytest.mark.parametrize("kind", STRAY)
def test_given_a_bin_whose_parent_holds_only_a_stray_landmark_when_a_command_trial_runs_then_the_parent_stays_unmounted(
    tmp_path: Path, prefix: Path, kind: str
) -> None:
    root = launcher_dir(tmp_path / "x", prefix, landmark=False)
    stray_landmark(root, kind, prefix)
    assert_passed(*run_python(tmp_path, root / "bin", hidden(root / "secret")))


@needs_bwrap
@pytest.mark.parametrize("depth", ["home", "ancestor_of_home"])
def test_given_a_prefix_that_holds_the_users_home_when_a_command_trial_runs_then_it_is_not_mounted_whole(
    tmp_path: Path, prefix: Path, depth: str
) -> None:
    root = launcher_dir(tmp_path / "x", prefix, landmark=True)
    home = root if depth == "home" else root / "user"
    home.mkdir(exist_ok=True)
    result = run_python(tmp_path, root / "bin", hidden(root / "secret"), env={"HOME": str(home)})
    assert_passed(*result)


@needs_bwrap
def test_given_a_prefix_that_holds_the_record_store_when_a_command_trial_runs_then_it_is_not_mounted_whole(
    tmp_path: Path, prefix: Path
) -> None:
    root = launcher_dir(tmp_path / "x", prefix, landmark=True)
    result = run_python(tmp_path, root / "bin", hidden(root / "secret"), records=root / "rec")
    assert "could reach protected paths" not in result[0].stdout + result[0].stderr
    assert_passed(*result)


@needs_bwrap
def test_given_a_venv_whose_home_is_not_its_interpreters_base_when_a_command_trial_runs_then_that_home_is_not_mounted(
    tmp_path: Path, prefix: Path
) -> None:
    other = tmp_path / "other"  # a complete installation the venv's interpreter does not come from
    shutil.copytree(prefix, other, symlinks=True, copy_function=os.link)
    (other / "secret").write_text("other-installation-secret", encoding="utf-8")
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(f"home = {other / 'bin'}\n", encoding="utf-8")
    (venv / "bin" / "python3").symlink_to(prefix / "bin" / VERSION)
    code = f"print(open({str(other / 'secret')!r}).read())"
    run_python(tmp_path, venv / "bin", code)
    (run,) = (tmp_path / "rec" / "runs").iterdir()
    stdout = (run / "artifacts" / "c1" / "1" / "stdout.txt").read_text(encoding="utf-8")
    assert "other-installation-secret" not in stdout


@needs_bwrap
def test_given_a_venv_whose_pyvenv_cfg_is_not_utf8_when_a_command_trial_runs_then_it_runs_without_a_base(
    tmp_path: Path, prefix: Path
) -> None:
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_bytes(b"home = \xff\xfe\n")
    (venv / "bin" / "python3").symlink_to(prefix / "bin" / VERSION)
    assert_passed(*run_python(tmp_path, venv / "bin", "import json"))


@needs_bwrap
def test_given_a_non_interpreter_executable_in_an_interpreter_prefix_when_a_command_trial_runs_then_only_its_bin_is_mounted(
    tmp_path: Path, prefix: Path
) -> None:
    root = launcher_dir(tmp_path / "x", prefix, landmark=True)
    tool = root / "bin" / "tool"
    tool.write_text(f"#!/bin/sh\ntest ! -e {root / 'secret'}\n", encoding="utf-8")
    tool.chmod(0o755)
    assert_passed(*run_argv(tmp_path, root / "bin", ["tool"]))


def python_shim(root: Path, prefix: Path, name: str = "python3") -> Path:
    """A `python3` (or `name`) that picks the interpreter at run time: $VIRTUAL_ENV, then the nearest .venv
    above $PWD, then a versioned interpreter by absolute path."""
    (root / "bin").mkdir(parents=True, exist_ok=True)
    shim = root / "bin" / name
    shim.write_text(
        "#!/usr/bin/env bash\n"
        'if [ -n "${VIRTUAL_ENV:-}" ]; then exec "$VIRTUAL_ENV/bin/python" "$@"; fi\n'
        'd=$PWD\nwhile [ "$d" != / ]; do\n'
        '  if [ -x "$d/.venv/bin/python" ]; then exec "$d/.venv/bin/python" "$@"; fi\n'
        '  d=$(dirname "$d")\ndone\n'
        f'exec {prefix / "bin" / VERSION} "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


SHIM_CASES = {
    "argv": (["python3", "-c", "import json"], None),
    "absolute_argv": (None, None),  # argv[0] is the executable's absolute path
    "requires": (["bash", "-c", "python3 -c 'import json'"], ["python3"]),
}


@needs_bwrap
@pytest.mark.parametrize("where", list(SHIM_CASES))
def test_given_a_python_shim_script_when_a_command_round_runs_then_it_refuses_before_any_trial_naming_the_shim_and_the_fixes(
    tmp_path: Path, prefix: Path, where: str
) -> None:
    shim = python_shim(tmp_path / "shim", prefix)
    argv, requires = SHIM_CASES[where]
    argv = argv or [str(shim), "-c", "import json"]
    result, _ = run_argv(tmp_path, shim.parent, argv, requires=requires)
    out = result.stdout + result.stderr
    assert result.exit_code == 2, out
    assert f"resolves to {shim}, a script (#!/usr/bin/env bash)" in out
    for fix in ("real interpreter first on the run's PATH", "absolute path", "ro_paths"):
        assert fix in out
    assert not (tmp_path / "rec" / "runs").exists(), "no trial may start"


@needs_bwrap
@pytest.mark.parametrize("where", list(SHIM_CASES))
def test_given_a_real_interpreter_where_the_shim_was_when_a_command_round_runs_then_it_passes(
    tmp_path: Path, prefix: Path, where: str
) -> None:
    argv, requires = SHIM_CASES[where]
    argv = argv or [str(prefix / "bin" / "python3"), "-c", "import json"]
    assert_passed(*run_argv(tmp_path, prefix / "bin", argv, requires=requires))


def test_given_a_python_shim_script_when_its_case_is_admitted_then_it_refuses_before_any_trial(
    tmp_path: Path, prefix: Path
) -> None:
    shim = python_shim(tmp_path / "shim", prefix)
    root = tmp_path / "p"
    cfg = write_config(root, tmp_path / "rec")
    body = (
        'prompt = "x"\n[command]\nargv = ["python3", "-c", "import json"]\n'
        '[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
    )
    case_dir = write_case(root, "c1", body, {"reference/keep": ""}, admitted=False)
    env = {"PATH": f"{shim.parent}:/usr/bin:/bin"}
    result = cli(
        "admit",
        str(case_dir),
        "--config",
        str(cfg),
        "--reviewer",
        "r",
        "--reviewer-kind",
        "human",
        env=env,
    )
    assert result.exit_code == 2, result.stdout + result.stderr
    assert f"resolves to {shim}" in result.stdout + result.stderr
    assert not (tmp_path / "rec" / "admissions").exists(), "no trial may start"


@needs_bwrap
def test_given_a_python_shim_and_ro_paths_holding_its_target_when_a_command_round_runs_then_it_warns_and_passes(
    tmp_path: Path, prefix: Path
) -> None:
    shim = python_shim(tmp_path / "shim", prefix)
    extra = f"\n[runners.command]\nro_paths = [{json.dumps(str(prefix))}]\n"
    result, records = run_argv(tmp_path, shim.parent, ["python3", "-c", "import json"], extra=extra)
    assert_passed(result, records)
    assert "sandbox.python_shim" in result.stderr


@needs_bwrap
def test_given_one_shim_named_in_argv_and_requires_when_a_command_round_runs_then_its_finding_is_printed_once(
    tmp_path: Path, prefix: Path
) -> None:
    shim = python_shim(tmp_path / "shim", prefix)
    argv = ["python3", "-c", "import json"]
    result, _ = run_argv(tmp_path, shim.parent, argv, requires=["python3"])
    assert result.exit_code == 2, result.stdout + result.stderr
    assert result.stderr.count(f"resolves to {shim}, a script") == 1, result.stderr
    assert "real interpreter first on the run's PATH" in result.stderr


@needs_bwrap
def test_given_two_different_shims_in_argv_and_requires_when_a_command_round_runs_then_both_findings_are_printed(
    tmp_path: Path, prefix: Path
) -> None:
    python = python_shim(tmp_path / "shim", prefix)
    pypy = python_shim(tmp_path / "shim", prefix, "pypy3")
    argv = ["python3", "-c", "import json"]
    result, _ = run_argv(tmp_path, python.parent, argv, requires=["pypy3"])
    assert result.exit_code == 2, result.stdout + result.stderr
    for shim in (python, pypy):
        assert result.stderr.count(f"resolves to {shim}, a script") == 1, result.stderr


@needs_bwrap
@pytest.mark.parametrize(
    "name", ["python", "python3.13", "python3.13t", "pypy", "pypy3", "pypy3.10"]
)
def test_given_a_shim_under_any_interpreter_name_when_a_command_round_runs_then_it_refuses(
    tmp_path: Path, prefix: Path, name: str
) -> None:
    shim = python_shim(tmp_path / "shim", prefix, name)
    result, _ = run_argv(tmp_path, shim.parent, [name, "-c", "import json"])
    assert result.exit_code == 2, result.stdout + result.stderr
    assert f"resolves to {shim}, a script" in result.stdout + result.stderr


@needs_bwrap
@pytest.mark.parametrize(
    "name", ["python3-config", "python3.13-config", "python3-dbg-config", "pypy3-config"]
)
def test_given_a_python_named_tool_script_when_a_command_round_runs_then_it_runs_unrefused(
    tmp_path: Path, name: str
) -> None:
    tool = tmp_path / "tools" / name
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    tool.chmod(0o755)
    assert_passed(*run_argv(tmp_path, tool.parent, [name]))
