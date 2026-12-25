from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT, make_repo

HYGIENE = REPO_ROOT / "scripts" / "hygiene.py"

# Built by concatenation so this tracked file never matches the patterns it tests.
KEY_HEADER = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
ACCESS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"
HOME_PATH = "/home/" + "alice/projects/x"
MAC_HOME = "/Users/" + "bob/code"


def run_hygiene(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(HYGIENE), str(repo)], capture_output=True, text=True)


def test_given_clean_tracked_files_when_hygiene_runs_then_exit_zero(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    make_repo(repo, {"a.txt": "nothing private here\n", "b/c.md": "/home/<user>/ placeholder\n"})
    out = run_hygiene(repo)
    assert out.returncode == 0, out.stdout
    assert "hygiene: clean" in out.stdout


def test_given_a_denylisted_name_in_a_tracked_file_when_hygiene_runs_then_exit_one_naming_file_and_line(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "r"
    make_repo(repo, {"docs/notes.md": "line one\nwe deploy to Contoso-Prod\n"})
    (repo / ".hygiene-denylist").write_text("# comment\ncontoso-prod\n", encoding="utf-8")
    out = run_hygiene(repo)
    assert out.returncode == 1
    assert "docs/notes.md:2: denylisted name" in out.stdout
    assert "contoso" not in out.stdout.lower()


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (KEY_HEADER, "private key header"),
        ("id=" + ACCESS_KEY, "cloud access key id"),
        ("cd " + HOME_PATH, "absolute home path"),
        ("cd " + MAC_HOME, "absolute home path"),
    ],
)
def test_given_a_private_pattern_in_a_tracked_file_when_hygiene_runs_then_exit_one_naming_it(
    tmp_path: Path, text: str, reason: str
) -> None:
    repo = tmp_path / "r"
    make_repo(repo, {"src/x.py": f"# ok\n{text}\n"})
    out = run_hygiene(repo)
    assert out.returncode == 1
    assert f"src/x.py:2: {reason}" in out.stdout


def test_given_an_untracked_file_with_a_private_pattern_when_hygiene_runs_then_it_is_ignored(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "r"
    make_repo(repo, {"a.txt": "fine\n"})
    (repo / "scratch.txt").write_text(KEY_HEADER + "\n", encoding="utf-8")
    assert run_hygiene(repo).returncode == 0


@pytest.mark.wheel
def test_given_the_built_wheel_installed_outside_the_checkout_when_version_is_asked_then_it_prints_and_exits_0(
    tmp_path: Path,
) -> None:
    from togi import __version__

    dist = tmp_path / "dist"
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(dist), str(REPO_ROOT)],
        check=True,
        capture_output=True,
    )
    wheel = next(dist.glob("togi-*.whl"))
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", "-q", str(venv)], check=True, capture_output=True, cwd=tmp_path)
    subprocess.run(
        ["uv", "pip", "install", "-q", "--python", str(venv / "bin" / "python"), str(wheel)],
        check=True,
        capture_output=True,
        cwd=tmp_path,
    )
    out = subprocess.run(
        [str(venv / "bin" / "togi"), "--version"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == f"togi {__version__}"
    import zipfile

    names = zipfile.ZipFile(wheel).namelist()
    assert "togi/templates/togi.toml" in names
    assert any(n.endswith("schemas/round_record.json") for n in names)


def test_given_this_repository_when_hygiene_runs_then_it_is_clean() -> None:
    out = run_hygiene(REPO_ROOT)
    assert out.returncode == 0, out.stdout
