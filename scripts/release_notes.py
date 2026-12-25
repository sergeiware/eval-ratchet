#!/usr/bin/env python3
"""Check a release tag against the package version and print its CHANGELOG section.

Usage: release_notes.py TAG [REPO_ROOT]

Exits 1, printing nothing on stdout, when TAG is not `v` plus `__version__` from
`src/togi/__init__.py`, or when CHANGELOG.md has no non-empty `## <version>` section.
Otherwise prints that section's body, which the release workflow uses as the release notes.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

VERSION_FILE = Path("src/togi/__init__.py")
CHANGELOG = Path("CHANGELOG.md")
_VERSION = re.compile(r'^__version__ = "([^"]+)"$', re.MULTILINE)


def package_version(root: Path) -> str:
    found = _VERSION.search((root / VERSION_FILE).read_text(encoding="utf-8"))
    if found is None:
        raise ValueError(f"no __version__ in {VERSION_FILE}")
    return found.group(1)


def section(changelog: str, version: str) -> str:
    heading = re.compile(rf"^## {re.escape(version)}(?: \(.*\))?$")
    lines: list[str] = []
    inside = False
    for line in changelog.splitlines():
        if line.startswith("## "):
            if inside:
                break
            inside = heading.match(line) is not None
            continue
        if inside:
            lines.append(line)
    return "\n".join(lines).strip()


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) not in (1, 2):
        print(__doc__, file=sys.stderr)
        return 2
    tag = args[0]
    root = Path(args[1]) if len(args) == 2 else Path.cwd()
    try:
        version = package_version(root)
    except (OSError, ValueError) as exc:
        print(f"release-notes: {exc}", file=sys.stderr)
        return 1
    if tag != f"v{version}":
        print(f"release-notes: tag {tag!r} is not v{version}, the package version", file=sys.stderr)
        return 1
    notes = section((root / CHANGELOG).read_text(encoding="utf-8"), version)
    if not notes:
        print(
            f"release-notes: {CHANGELOG} has no non-empty '## {version}' section", file=sys.stderr
        )
        return 1
    print(notes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
