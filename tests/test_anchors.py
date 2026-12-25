"""Anchor sets (design T-2.2): a changed grader must still classify its anchors before the rounds
it scores are comparable, and a failing anchor set marks those rounds not comparable."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, cli_json, write_case, write_config
from togi import anchors
from togi.graders.deterministic import ExitCodeGrader
from togi.records import GraderResult
from togi.store import Store

EXIT_CASE = 'prompt = "true"\n[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
REGEX_CASE = (
    'prompt = "echo ok"\n[[graders]]\ntype = "regex"\n'
    'spec = { target = "stdout", pattern = "ok" }\n'
)
ANCHORS = {
    "exit-0-passes.toml": 'schema_version = 1\nanchor_id = "exit-0-passes"\n'
    "spec = { equals = 0 }\nexpected = true\nexit_code = 0\n",
    "exit-1-fails.toml": 'schema_version = 1\nanchor_id = "exit-1-fails"\n'
    "spec = { equals = 0 }\nexpected = false\nexit_code = 1\n",
}


def project(tmp_path: Path, with_anchors: bool = True) -> Path:
    root = tmp_path / "p"
    cfg = write_config(root, tmp_path / "rec")
    write_case(root, "exits", EXIT_CASE)
    write_case(root, "prints", REGEX_CASE)
    if with_anchors:
        folder = root / "evals" / ".anchors" / "exit_code"
        folder.mkdir(parents=True)
        for name, text in ANCHORS.items():
            (folder / name).write_text(text, encoding="utf-8")
    return cfg


def run(cfg: Path, arm: str, digest: str) -> str:
    args = ["run", "--suite", "s", "--arm", arm, "--trials", "2", "--artifact-digest", digest]
    if arm == "candidate":
        args += ["--candidate-dimension", "artifact_digest"]
    _, data = cli_json(*args, "--config", str(cfg))
    return data["run"]["run_id"]


def versions(tmp_path: Path, run_id: str) -> dict[str, str]:
    records = Store(tmp_path / "rec").read_records(run_id)
    return {r.case_id: r.comparability_key.anchor_set_version for r in records}


def changed_grader(monkeypatch: pytest.MonkeyPatch, changed: str = "exit_code") -> None:
    """Make one grader's code read as changed; the others keep their real digest."""
    real = anchors.grader_digest
    monkeypatch.setattr(anchors, "grader_digest", lambda t: "f" * 64 if t == changed else real(t))


@needs_bwrap
def test_given_a_changed_grader_that_still_classifies_its_anchors_when_its_rounds_are_compared_then_they_are_comparable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = project(tmp_path)
    base = run(cfg, "baseline", "1" * 64)
    assert versions(tmp_path, base)["exits"].startswith("sha256:")
    changed_grader(monkeypatch)
    cand = run(cfg, "candidate", "2" * 64)
    assert versions(tmp_path, cand) == versions(tmp_path, base)
    code, data = cli_json("compare", base, cand, "--config", str(cfg))
    assert (code, data["verdict"]) == (0, "keep")


@needs_bwrap
def test_given_a_changed_grader_that_fails_its_anchor_set_when_its_rounds_are_compared_then_every_round_it_scores_is_not_comparable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = project(tmp_path)
    base = run(cfg, "baseline", "1" * 64)

    def always_pass(self, case, spec, result, workspace) -> GraderResult:
        return GraderResult(type="exit_code", passed=True, blocking=True)

    monkeypatch.setattr(ExitCodeGrader, "grade", always_pass)
    cand = run(cfg, "candidate", "2" * 64)
    marked = versions(tmp_path, cand)
    assert marked["exits"] == "not-comparable:exit_code"
    assert marked["prints"].startswith("sha256:")

    code, data = cli_json("compare", base, cand, "--config", str(cfg))
    assert code == 2
    assert "grader 'exit_code' failed its anchor set (case(s) exits)" in data["error"]
    assert not Store(tmp_path / "rec").comparison_path(f"{base}__{cand}").exists()

    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 2
    assert "anchor set exit_code: exit-1-fails: want passed=False, got True" in result.stderr


@needs_bwrap
def test_given_a_grader_with_no_anchor_set_when_it_changes_then_the_key_changes_and_compare_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = project(tmp_path, with_anchors=False)
    base = run(cfg, "baseline", "1" * 64)
    changed_grader(monkeypatch)
    cand = run(cfg, "candidate", "2" * 64)
    code, data = cli_json("compare", base, cand, "--config", str(cfg))
    assert code == 2
    assert "anchor_set_version differs outside the candidate dimension" in data["error"]


def test_given_an_anchor_file_that_does_not_load_when_validated_then_it_is_named(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path)
    bad = tmp_path / "p" / "evals" / ".anchors" / "exit_code" / "bad.toml"
    bad.write_text('schema_version = 1\nanchor_id = "bad"\n', encoding="utf-8")
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 2
    assert "bad.toml: expected: Field required" in result.stderr
