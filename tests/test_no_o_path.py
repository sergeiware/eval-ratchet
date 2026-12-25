"""The engine on a platform whose `os` has no O_PATH, such as macOS.

Each test runs Python in a subprocess that deletes `os.O_PATH` before anything imports
togi, because the flag is read when a module loads.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import togi
from tests.conftest import IDENTITY, git, make_repo
from tests.runs import compare_project, fixture_run
from togi.config import resolve_chain

STUB = 'import os\nif hasattr(os, "O_PATH"):\n    del os.O_PATH\n'
# A module whose optional extra is not installed is skipped (directly or through the engine's
# install-line ImportError); any other import failure is not.
IMPORT_ALL = """
import importlib, pkgutil, togi
names = [m.name for m in pkgutil.walk_packages(togi.__path__, "togi.")]
for name in names:
    try:
        importlib.import_module(name)
    except ImportError as exc:
        missing = exc if isinstance(exc, ModuleNotFoundError) else exc.__context__
        if not isinstance(missing, ModuleNotFoundError) or (missing.name or "").startswith("togi"):
            raise
print(len(names))
"""


def without_o_path(
    code: str, cwd: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", STUB + code],
        cwd=cwd,
        env={**os.environ, **IDENTITY, "GIT_CONFIG_GLOBAL": os.devnull, **(env or {})},
        capture_output=True,
        text=True,
        timeout=120,
    )


def cli_without_o_path(
    cwd: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    code = f"import sys\nsys.argv = ['togi', *{list(args)!r}]\nfrom togi.cli import main\nmain()\n"
    return without_o_path(code, cwd, env)


def test_given_no_o_path_when_every_engine_module_is_imported_then_none_raises(
    tmp_path: Path,
) -> None:
    out = without_o_path(IMPORT_ALL, tmp_path)
    assert out.returncode == 0, out.stderr
    assert int(out.stdout) > 20


def test_given_no_o_path_when_version_init_validate_and_report_run_then_each_succeeds(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home)}
    version = cli_without_o_path(tmp_path, "--version", env=env)
    assert (version.returncode, version.stdout.strip()) == (
        0,
        f"togi {togi.__version__}",
    ), version.stderr
    work = tmp_path / "empty"
    work.mkdir()
    init = cli_without_o_path(work, "init", env=env)
    assert init.returncode == 0, init.stderr
    validate = cli_without_o_path(work, "validate", env=env)
    assert validate.returncode == 0, validate.stderr

    cfg, store = compare_project(tmp_path)
    fixture_run(store, "r1", {"c": "ppf"})
    report = cli_without_o_path(tmp_path, "report", "r1", "--config", str(cfg), env=env)
    assert report.returncode == 0, report.stderr
    assert "2/3" in report.stdout


def chain_tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "checks" / "sub").mkdir(parents=True)
    (root / "checks" / "sub" / "real.sh").write_text("exit 0\n")
    (root / "checks" / "hop").symlink_to("sub")
    (root / "checks" / "run.sh").symlink_to("hop/real.sh")
    (root / "checks" / "out.sh").symlink_to("../../outside.sh")
    (root / "checks" / "abs.sh").symlink_to("/etc/passwd")
    (root / "checks" / "via").symlink_to("../..")
    (tmp_path / "outside.sh").write_text("exit 0\n")
    return root


def chains_without_o_path(root: Path, rels: list[str]) -> list[object]:
    code = (
        "import json\nfrom pathlib import Path\nfrom togi.config import resolve_chain\n"
        f"print(json.dumps([resolve_chain(Path({str(root)!r}), r) for r in {rels!r}]))\n"
    )
    out = without_o_path(code, root)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_given_no_o_path_when_an_in_tree_chain_is_resolved_then_it_matches_the_o_path_result(
    tmp_path: Path,
) -> None:
    root = chain_tree(tmp_path)
    rels = ["checks/run.sh", "checks/hop/real.sh", "checks/sub/missing.sh", "checks/sub/real.sh"]
    got = chains_without_o_path(root, rels)
    assert got == [json.loads(json.dumps(resolve_chain(root, r))) for r in rels]
    assert got[0] == ["checks/sub/real.sh", ["checks/run.sh", "checks/hop"], True]


def test_given_no_o_path_when_a_chain_escapes_the_tree_then_it_is_refused(tmp_path: Path) -> None:
    root = chain_tree(tmp_path)
    rels = ["checks/out.sh", "checks/abs.sh", "checks/via/outside.sh", "../outside.sh"]
    assert chains_without_o_path(root, rels) == [None, None, None, None]
    assert [resolve_chain(root, r) for r in rels] == [None, None, None, None]


def test_given_no_o_path_when_a_chain_passes_a_directory_with_no_read_bit_then_a_config_refusal_names_it(
    tmp_path: Path,
) -> None:
    root = chain_tree(tmp_path)
    (root / "checks" / "sub").chmod(0o100)
    try:
        code = (
            "from pathlib import Path\nfrom togi.config import resolve_chain\n"
            "from togi.errors import ConfigError\n"
            f"try:\n    resolve_chain(Path({str(root)!r}), 'checks/run.sh')\n"
            "except ConfigError as exc:\n    print(exc.exit_code, exc)\n"
        )
        out = without_o_path(code, tmp_path)
    finally:
        (root / "checks" / "sub").chmod(0o755)
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith("2 ") and "'checks/sub'" in out.stdout and "O_PATH" in out.stdout


def test_given_no_o_path_when_a_restore_meets_a_directory_with_no_read_bit_then_an_environment_refusal_names_it(
    tmp_path: Path,
) -> None:
    template = tmp_path / "template"
    commit = make_repo(template, {"checks/a.sh": "exit 0\n"})
    clone = tmp_path / "clone"
    (clone / "checks").mkdir(parents=True)
    (clone / "checks" / "a.sh").write_text("exit 1\n")
    (clone / "checks").chmod(0o100)
    code = (
        "from pathlib import Path\nfrom togi.errors import EnvironmentRefused\n"
        "from togi.seal import SealedClone, restore_protected\n"
        f"clone = SealedClone(base=Path({str(tmp_path)!r}), path=Path({str(clone)!r}), "
        f"home=Path({str(tmp_path)!r}), commit={commit!r}, sealed_commit={commit!r}, template=Path({str(template)!r}))\n"
        "try:\n    restore_protected(clone, ['checks'], [])\n"
        "except EnvironmentRefused as exc:\n    print(type(exc).__name__, exc.exit_code, exc)\n"
    )
    try:
        out = without_o_path(code, tmp_path)
    finally:
        (clone / "checks").chmod(0o755)
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith("EnvironmentRefused 2 ") and "'checks'" in out.stdout
    assert "O_PATH" in out.stdout
    assert (clone / "checks" / "a.sh").read_text() == "exit 1\n"
    assert git(template, "rev-parse", "HEAD") == commit
