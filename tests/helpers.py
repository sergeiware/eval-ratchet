from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from togi.cli import app

VALIDATION = """
[validation]
reference_passes = true
null_fails = true
adversarial_solutions = []
task_validity_review = { reviewer = "tester", reviewer_kind = "human", rubric_version = "1", no_unstated_requirements = true, reviewed_at = "2026-12-09T00:00:00Z" }
validated_at = "2026-12-09T00:00:00Z"
"""


def write_config(root: Path, records: Path, extra: str = "", suite_extra: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    text = f"""
    schema_version = 1

    [project]
    name = "t"
    cases_dir = "evals"
    records_dir = "{records}"

    [[suites]]
    name = "s"
    trials = 1
    {suite_extra}

    [seal]
    min_free_mb = 0
    """
    path = root / "togi.toml"
    path.write_text(textwrap.dedent(text) + textwrap.dedent(extra), encoding="utf-8")
    return path


def write_case(
    root: Path,
    case_id: str,
    body: str,
    files: dict[str, str] | None = None,
    admitted: bool = True,
    suite: str = "s",
    workspace: str = 'workspace = { fixture = "fixture" }',
    author: str = 'author = { id = "a", kind = "agent", family = "claude" }',
) -> Path:
    case_dir = root / "evals" / suite / case_id
    (case_dir / "fixture").mkdir(parents=True, exist_ok=True)
    for rel, text in (files or {}).items():
        target = case_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    head = f"""
    schema_version = 1
    case_id = "{case_id}"
    origin = {{ type = "lesson", ref = "test" }}
    {author}
    {workspace}
    """
    text = textwrap.dedent(head) + textwrap.dedent(body)
    if admitted:
        text += VALIDATION
    (case_dir / "case.toml").write_text(text, encoding="utf-8")
    return case_dir


def cli(*args: str, env: dict[str, str] | None = None) -> Any:
    return CliRunner().invoke(app, list(args), env=env, catch_exceptions=False)


def cli_json(*args: str) -> tuple[int, Any]:
    result = cli(*args, "--json")
    return result.exit_code, json.loads(result.stdout)
