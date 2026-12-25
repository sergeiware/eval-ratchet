"""`togi run --draft`: unadmitted cases run, and nothing accepts what a draft writes."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.conftest import REPO_ROOT
from tests.helpers import cli, write_case, write_config
from togi.records import Comparison
from togi.store import Store

PASSING = 'prompt = "true"\n[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
NO_BLOCKING = (
    'prompt = "true"\n[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\nblocking = false\n'
)
HUMAN = '\n[waivers]\nauthorities = [{ id = "maintainer", kind = "human" }]\n'
LABELS = REPO_ROOT / "tests" / "fixtures" / "calibration" / "labels.jsonl"


def project(tmp_path: Path, *, admitted: bool, body: str = PASSING, extra: str = "") -> Path:
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra=extra)
    write_case(tmp_path / "p", "a", body, admitted=admitted)
    return cfg


def run(cfg: Path, *args: str) -> tuple[int, dict, str]:
    result = cli("run", "--suite", "s", *args, "--config", str(cfg), "--json")
    return result.exit_code, json.loads(result.stdout), result.stderr


def draft_candidate(cfg: Path) -> str:
    code, data, _ = run(
        cfg, "--draft", "--arm", "candidate", "--candidate-dimension", "artifact_digest",
        "--artifact-digest", "f" * 64,
    )  # fmt: skip
    assert code == 0, data
    return data["run"]["run_id"]


def baseline(cfg: Path) -> str:
    code, data, _ = run(cfg)
    assert code == 0, data
    return data["run"]["run_id"]


def forge_comparison(store: Store, base: str, cand: str, verdict: str = "keep") -> str:
    """A comparison naming a draft run, as only a hand edit could write one."""
    cid = f"{base}__{cand}"
    cmp = Comparison(
        comparison_id=cid,
        baseline_run_id=base,
        candidate_run_id=cand,
        candidate_dimension="artifact_digest",
        key_diff=["artifact_digest"],
        arms_key="0" * 64,
        verdict=verdict,
        promotable=verdict == "keep",
        confirmation_plan=None,
        confirmation_attempts=[],
        reduction=None,
        compared_at=datetime.now(UTC),
    )
    store.write_json(store.comparison_path(cid), cmp)
    return cid


@needs_bwrap
def test_given_an_unadmitted_case_when_run_as_a_draft_then_exit_0_and_the_run_and_every_record_are_marked_draft(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path, admitted=False)
    code, data, stderr = run(cfg, "--draft", "--trials", "2")
    assert code == 0, data
    assert data["run"]["draft"] is True
    assert "draft run" in data["draft_notice"]
    assert "draft run" in stderr
    records = Store(tmp_path / "rec").read_records(data["run"]["run_id"])
    assert len(records) == 2
    assert all(r.draft for r in records)
    assert all(r.outcome == "pass" for r in records)
    report = cli("report", data["run"]["run_id"], "--config", str(cfg))
    assert report.exit_code == 0 and "draft" in report.stdout.splitlines()[0]


def test_given_an_unadmitted_case_when_run_without_draft_then_it_is_still_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path, admitted=False)
    code, data, _ = run(cfg)
    assert code == 2
    assert "not admitted" in data["error"]
    assert not (tmp_path / "rec" / "runs").exists()


def test_given_a_case_with_no_blocking_grader_when_run_as_a_draft_then_refused_as_admit_would(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path, admitted=False, body=NO_BLOCKING)
    code, data, _ = run(cfg, "--draft")
    assert code == 2
    assert "needs at least one blocking deterministic grader" in data["error"]
    assert not (tmp_path / "rec" / "runs").exists()


@needs_bwrap
def test_given_a_draft_run_when_its_sandbox_can_reach_a_protected_path_then_it_aborts_like_a_scored_run(
    tmp_path: Path,
) -> None:
    records = tmp_path / "rec"
    records.mkdir()
    cfg = project(
        tmp_path, admitted=False, extra=f'\n[runners.command]\nro_paths = ["{records}"]\n'
    )
    code, data, _ = run(cfg, "--draft")
    assert code == 2
    assert "could reach protected paths" in data["error"]
    runs = sorted((records / "runs").glob("*"))
    assert all(not Store(records).read_records(r.name) for r in runs)


@needs_bwrap
@pytest.mark.parametrize("draft_arm", ["candidate", "baseline"])
def test_given_a_draft_run_when_compared_then_refused_with_exit_2_naming_it_and_nothing_written(
    tmp_path: Path, draft_arm: str
) -> None:
    cfg = project(tmp_path, admitted=True)
    if draft_arm == "candidate":
        base = baseline(cfg)
        cand = draft_candidate(cfg)
        drafted = cand
    else:
        code, data, _ = run(cfg, "--draft")
        assert code == 0, data
        base = drafted = data["run"]["run_id"]
        code, data, _ = run(
            cfg, "--arm", "candidate", "--candidate-dimension", "artifact_digest",
            "--artifact-digest", "f" * 64,
        )  # fmt: skip
        cand = data["run"]["run_id"]
    result = cli("compare", base, cand, "--config", str(cfg), "--json")
    assert result.exit_code == 2
    error = json.loads(result.stdout)["error"]
    assert f"run {drafted} is a draft run" in error
    assert not (tmp_path / "rec" / "comparisons").exists()
    store = Store(tmp_path / "rec")
    assert store.read_suite_run(cand).state == "complete"


@needs_bwrap
def test_given_only_a_draft_baseline_when_latest_is_compared_then_the_draft_is_never_selected(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path, admitted=True)
    code, data, _ = run(cfg, "--draft")
    assert code == 0, data
    code, data, _ = run(
        cfg, "--arm", "candidate", "--candidate-dimension", "artifact_digest",
        "--artifact-digest", "f" * 64,
    )  # fmt: skip
    result = cli("compare", "latest", data["run"]["run_id"], "--config", str(cfg), "--json")
    assert result.exit_code == 2
    assert "no kept baseline" in json.loads(result.stdout)["error"]


@needs_bwrap
def test_given_a_draft_run_with_its_flag_stripped_when_verified_or_compared_then_refused(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path, admitted=True)
    base = baseline(cfg)
    cand = draft_candidate(cfg)
    store = Store(tmp_path / "rec")
    for path in (store.records_path(cand), store.suite_run_path(cand)):
        text = path.read_text()
        stripped = text.replace('"draft":true', '"draft":false').replace(
            '"draft": true', '"draft": false'
        )
        assert stripped != text
        path.write_text(stripped)
    verify = cli("verify", cand, "--config", str(cfg), "--json")
    assert verify.exit_code == 2
    assert "payload digest changed" in json.loads(verify.stdout)["error"]
    result = cli("compare", base, cand, "--config", str(cfg), "--json")
    assert result.exit_code == 2
    assert not store.comparison_path(f"{base}__{cand}").exists()


@needs_bwrap
def test_given_a_comparison_naming_a_draft_run_when_rerun_marked_reviewed_or_counted_then_each_refuses_or_skips_it(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path, admitted=True, extra=HUMAN)
    base = baseline(cfg)
    cand = draft_candidate(cfg)
    store = Store(tmp_path / "rec")
    cid = forge_comparison(store, base, cand)

    rerun = cli("verify", "--rerun", cid, "--config", str(cfg), "--json")
    assert rerun.exit_code == 2
    assert f"run {cand} is a draft run" in json.loads(rerun.stdout)["error"]

    mark = cli(
        "mark-useful", cid, "--by", "maintainer", "--reason", "r", "--config", str(cfg), "--json"
    )
    assert mark.exit_code == 2
    assert f"names draft run(s) {cand}" in json.loads(mark.stdout)["error"]

    rounds = cli("rounds", "--config", str(cfg), "--json")
    assert rounds.exit_code == 0
    assert json.loads(rounds.stdout)["rounds"] == 0

    forge_comparison(store, base, cand, verdict="revert")
    review = cli(
        "review-revert", cid, "--outcome", "upheld", "--by", "maintainer",
        "--config", str(cfg), "--json",
    )  # fmt: skip
    assert review.exit_code == 2
    assert "draft" in json.loads(review.stdout)["error"]


@needs_bwrap
def test_given_a_draft_run_when_a_judge_is_calibrated_on_it_then_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path, admitted=False)
    code, data, _ = run(cfg, "--draft")
    assert code == 0, data
    result = cli(
        "calibrate", "judge-" + "0" * 16, "--labels", str(LABELS), "--run", data["run"]["run_id"],
        "--config", str(cfg), "--json",
    )  # fmt: skip
    assert result.exit_code == 2
    assert "is a draft run" in json.loads(result.stdout)["error"]
    assert not (tmp_path / "rec" / "calibrations").exists()
