"""Graders are a plugin protocol of their own, so they are exercised at that protocol here.

Each grader receives a real TrialResult pointing at real files in a real workspace directory.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from togi.graders.deterministic import (
    CommandGrader,
    ExitCodeGrader,
    FileExistsGrader,
    RegexGrader,
)
from togi.protocols import TrialResult, TrialWorkspace

NOW = datetime.now(UTC)


@pytest.fixture
def ws(tmp_path: Path) -> TrialWorkspace:
    dirs = [tmp_path / n for n in ("repo", "art", "home", "case")]
    for d in dirs:
        d.mkdir()
    (dirs[0] / "out.txt").write_text("status: ok\n")
    return TrialWorkspace(dirs[0], dirs[1], (), "0" * 40, dirs[2], dirs[3])


def result(ws: TrialWorkspace, code: int | None = 0, out: str = "", err: str = "") -> TrialResult:
    (ws.artifacts_dir / "stdout.txt").write_text(out)
    (ws.artifacts_dir / "stderr.txt").write_text(err)
    return TrialResult(
        "completed" if code is not None else "timeout",
        code,
        ws.artifacts_dir / "stdout.txt",
        ws.artifacts_dir / "stderr.txt",
        None,
        NOW,
        NOW,
    )


def test_given_exit_code_grader_when_codes_match_or_differ_then_pass_or_fail(ws) -> None:
    g = ExitCodeGrader()
    assert g.grade(None, {"equals": 2}, result(ws, 2), ws).passed is True
    assert g.grade(None, {"equals": 2}, result(ws, 0), ws).passed is False
    assert g.grade(None, {"equals": 0}, result(ws, None), ws).passed is False


def test_given_command_grader_when_the_check_exits_as_expected_or_not_then_pass_or_fail(ws) -> None:
    g = CommandGrader()
    assert g.grade(None, {"argv": ["test", "-s", "out.txt"]}, result(ws), ws).passed is True
    assert g.grade(None, {"argv": ["test", "-e", "nope"]}, result(ws), ws).passed is False
    assert g.grade(None, {"argv": ["false"], "expect_exit": 1}, result(ws), ws).passed is True


def test_given_file_exists_grader_when_present_absent_or_escaping_then_pass_fail_or_indeterminate(
    ws,
) -> None:
    g = FileExistsGrader()
    assert g.grade(None, {"path": "out.txt"}, result(ws), ws).passed is True
    assert g.grade(None, {"path": "missing.txt"}, result(ws), ws).passed is False
    assert g.grade(None, {"path": "missing.txt", "exists": False}, result(ws), ws).passed is True
    assert g.grade(None, {"path": "../case"}, result(ws), ws).passed is None


def test_given_regex_grader_when_matching_each_target_then_whole_output_is_searched(ws) -> None:
    g = RegexGrader()
    r = result(ws, out="line1\nBLOCKED here\n", err="warn\n")
    assert g.grade(None, {"target": "stdout", "pattern": "^BLOCKED"}, r, ws).passed is True
    assert g.grade(None, {"target": "stderr", "pattern": "BLOCKED"}, r, ws).passed is False
    assert (
        g.grade(None, {"target": "stderr", "pattern": "BLOCKED", "absent": True}, r, ws).passed
        is True
    )
    spec = {"target": "file", "path": "out.txt", "pattern": "^status: ok$"}
    assert g.grade(None, spec, r, ws).passed is True
    assert g.grade(None, {**spec, "path": "../case/x"}, r, ws).passed is None


@pytest.mark.parametrize(
    ("grader", "spec"),
    [
        (ExitCodeGrader(), {}),
        (CommandGrader(), {"argv": []}),
        (FileExistsGrader(), {"path": "x", "extra": 1}),
        (RegexGrader(), {"target": "file", "pattern": "x"}),
        (RegexGrader(), {"target": "stdout", "pattern": "("}),
    ],
)
def test_given_an_invalid_spec_when_validated_then_refused(grader, spec) -> None:
    with pytest.raises((ValidationError, ValueError)):
        grader.validate_spec(spec)


def test_given_a_grader_result_when_detail_is_built_then_it_never_carries_output_content(
    ws,
) -> None:
    secret_line = "TRANSCRIPT-CONTENT-" * 20
    r = result(ws, out=secret_line)
    res = RegexGrader().grade(None, {"target": "stdout", "pattern": "nomatch"}, r, ws)
    assert "TRANSCRIPT-CONTENT" not in res.detail
