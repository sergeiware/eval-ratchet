from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from tests.conftest import REPO_ROOT

RELEASE_NOTES = REPO_ROOT / "scripts" / "release_notes.py"

CHANGELOG = """# Changelog

## Unreleased

- not yet released

## 1.2.0 (2026-12-09)

- the 1.2.0 change

## 1.1.0

- an older change
"""


def make_tree(root: Path, version: str, changelog: str = CHANGELOG) -> Path:
    (root / "src" / "togi").mkdir(parents=True)
    (root / "src" / "togi" / "__init__.py").write_text(
        f'"""doc."""\n\n__version__ = "{version}"\n', encoding="utf-8"
    )
    (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    return root


def run_notes(tag: str, root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(RELEASE_NOTES), tag, str(root)], capture_output=True, text=True
    )


def test_given_a_tag_matching_the_version_when_notes_run_then_only_that_section_prints(
    tmp_path: Path,
) -> None:
    out = run_notes("v1.2.0", make_tree(tmp_path, "1.2.0"))
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "- the 1.2.0 change"


def test_given_a_tag_that_differs_from_the_version_when_notes_run_then_exit_1_with_no_notes(
    tmp_path: Path,
) -> None:
    out = run_notes("v1.1.0", make_tree(tmp_path, "1.2.0"))
    assert out.returncode == 1
    assert out.stdout == ""
    assert "not v1.2.0" in out.stderr


def test_given_no_changelog_section_for_the_version_when_notes_run_then_exit_1_with_no_notes(
    tmp_path: Path,
) -> None:
    out = run_notes("v1.3.0", make_tree(tmp_path, "1.3.0"))
    assert out.returncode == 1
    assert out.stdout == ""
    assert "'## 1.3.0'" in out.stderr


def test_given_an_empty_changelog_section_when_notes_run_then_exit_1(tmp_path: Path) -> None:
    root = make_tree(tmp_path, "2.0.0", "# Changelog\n\n## 2.0.0\n\n## 1.0.0\n\n- old\n")
    assert run_notes("v2.0.0", root).returncode == 1


def test_given_this_repository_when_notes_run_for_its_version_then_a_section_prints() -> None:
    from togi import __version__

    out = run_notes(f"v{__version__}", REPO_ROOT)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip()
