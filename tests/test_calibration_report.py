"""The calibration report (design T-3.2) through `togi calibrate`, and revert reviews.

The tracked report.json beside the fixture label set, and the example under docs/, are what
this command prints for that fixture; the tests fail when either drifts from the command.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, cli_json, write_config
from tests.judging import JudgedProject
from tests.runs import compare, compare_project, fixture_run, pair_key
from togi import calibrate_judge, load_config
from togi.records import JudgeCalibration
from togi.store import Store

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "tests" / "fixtures" / "calibration"
EXAMPLE = REPO / "docs" / "examples" / "calibration-report.md"
JUDGE = "judge-0123456789abcdef"
HUMANS = '\n[waivers]\nauthorities = [{ id = "maintainer", kind = "human" }]\n'


def fixture_args(cfg: Path) -> list[str]:
    return [
        "calibrate", JUDGE, "--labels", str(FIXTURE / "labels.jsonl"),
        "--verdicts", str(FIXTURE / "verdicts.jsonl"), "--config", str(cfg),
    ]  # fmt: skip


def without_stamp(data: dict[str, Any]) -> dict[str, Any]:
    return {**data, "calibration": {**data["calibration"], "measured_at": "<measured_at>"}}


def test_given_the_fixture_label_set_when_calibrated_then_the_report_matches_the_tracked_one_and_nothing_is_stored(
    tmp_path: Path,
) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    code, data = cli_json(*fixture_args(cfg))
    assert code == 0, data
    tracked = json.loads((FIXTURE / "report.json").read_text())
    assert without_stamp(data) == tracked
    cal = data["calibration"]
    assert (cal["tp"], cal["fp"], cal["tn"], cal["fn"]) == (6, 1, 7, 2)
    assert (cal["tpr"], cal["tnr"]) == (0.75, 0.875)
    assert cal["gwet_ac1"] == pytest.approx(0.62646, abs=5e-6)
    assert data["source"] == {"kind": "verdicts-file", "stored": False, "runs": 0}
    assert Store(tmp_path / "rec").read_calibration(JUDGE, cal["label_set_sha256"]) is None


def test_given_the_fixture_label_set_when_calibrated_as_text_then_it_is_the_tracked_example_report(
    tmp_path: Path,
) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    result = cli(*fixture_args(cfg)[:-2], "--config", str(cfg))
    assert result.exit_code == 0
    example = EXAMPLE.read_text()
    block = re.search(r"```text\n(.*?)```", example, re.DOTALL)
    assert block is not None
    assert block.group(1) == result.stdout
    assert str(tmp_path) not in result.stdout


def test_given_the_report_when_read_then_it_proposes_floors_and_refuses_blocking_without_a_policy(
    tmp_path: Path,
) -> None:
    cfg = load_config(write_config(tmp_path / "p", tmp_path / "rec"))
    data = calibrate_judge(cfg, JUDGE, FIXTURE / "labels.jsonl", FIXTURE / "verdicts.jsonl")
    floors = data["proposed_floors"]
    assert (floors["sample_size"], floors["positives"], floors["negatives"]) == (16, 8, 8)
    assert floors["tpr_floor"] == pytest.approx(0.400311, abs=1e-6)
    assert floors["tnr_floor"] == pytest.approx(0.529321, abs=1e-6)
    assert "proposal" in floors["status"]
    assert data["blocking"]["allowed"] is False
    assert any("policy_ref is empty" in r for r in data["blocking"]["refusals"])


def revert(store: Store, cfg: Path, prefix: str, minute: int) -> str:
    """A regression round whose confirmation reverts it; returns its comparison id."""
    base, cand = f"{prefix}-base", f"{prefix}-cand"
    fixture_run(store, base, {"a": "ppp"}, minute=minute)
    fixture_run(store, cand, {"a": "pff"}, arm="candidate", minute=minute + 1)
    conf = {"purpose": "confirmation", "arms_key": pair_key(store, base, cand)}
    fixture_run(store, f"{base}-conf", {"a": "p" * 10}, minute=minute + 2, **conf)
    fixture_run(store, f"{cand}-conf", {"a": "f" * 10}, arm="candidate", minute=minute + 2, **conf)
    code, data = compare(cfg, base, cand)
    assert (code, data["verdict"]) == (4, "revert"), data
    return data["comparison_id"]


def review(cfg: Path, comparison_id: str, outcome: str, by: str = "maintainer") -> Any:
    return cli_json("review-revert", comparison_id, "--outcome", outcome, "--by", by,
                    "--config", str(cfg))  # fmt: skip


def test_given_reviewed_reverts_when_calibrated_then_the_false_revert_rate_is_overturned_over_reviewed_with_its_sample_size(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path, extra=HUMANS)
    first = revert(store, cfg, "r1", 0)
    second = revert(store, cfg, "r2", 20)
    revert(store, cfg, "r3", 40)
    assert review(cfg, first, "overturned")[0] == 0
    code, data = review(cfg, second, "upheld")
    assert (code, data["review_outcome"], data["reviewed_by"]) == (0, "upheld", "maintainer")
    code, data = cli_json(*fixture_args(cfg))
    assert code == 0, data
    assert data["false_revert"] | {"rate_upper_bound": None} == {
        "reverts": 3,
        "reviewed": 2,
        "overturned": 1,
        "upheld": 1,
        "rate": 0.5,
        "sample_size": 2,
        "rate_upper_bound": None,
        "confidence": 0.95,
    }
    assert data["false_revert"]["rate_upper_bound"] > 0.5


@pytest.mark.parametrize(
    ("outcome", "by", "message"),
    [
        ("overturned", "someone", "'someone' is not a human listed in [waivers] authorities"),
        ("maybe", "maintainer", "--outcome must be upheld or overturned"),
    ],
    ids=["not-a-listed-human", "unknown-outcome"],
)
def test_given_a_review_that_does_not_qualify_when_recorded_then_it_is_refused(
    tmp_path: Path, outcome: str, by: str, message: str
) -> None:
    cfg, store = compare_project(tmp_path, extra=HUMANS)
    cid = revert(store, cfg, "r1", 0)
    code, data = review(cfg, cid, outcome, by)
    assert code == 2
    assert message in data["error"]


def test_given_a_round_that_was_not_reverted_when_reviewed_then_it_is_refused(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path, extra=HUMANS)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5)
    assert compare(cfg, "base", "cand")[0] == 0
    code, data = review(cfg, "base__cand", "overturned")
    assert code == 2
    assert "only a revert is reviewed" in data["error"]


@needs_bwrap
def test_given_a_recorded_pairwise_judgement_when_calibrated_from_its_run_then_the_pair_counts_once(
    tmp_path: Path,
) -> None:
    project = JudgedProject(tmp_path, "--prefer", "names nothing")
    code, data = project.run()
    assert code == 0, data
    run_id = data["run"]["run_id"]
    first, second, counted = project.judge_results(run_id)
    labels = tmp_path / "labels.jsonl"
    rows = [
        {"schema_version": 1, "item_sha256": r["item_sha256"], "verdict": "fail",
         "labeller_id": "reviewer-1", "source_kind": "human-outcome", "pair_id": r["pair_id"]}
        for r in (first, second)
    ]  # fmt: skip
    labels.write_text("".join(json.dumps(r) + "\n" for r in rows))
    code, data = cli_json(
        "calibrate", "reviewer", "--labels", str(labels), "--run", run_id,
        "--config", str(project.cfg),
    )  # fmt: skip
    assert code == 0, data
    cal = data["calibration"]
    assert (cal["judge_id"], cal["sample_size"], cal["tp"]) == (counted["judge_id"], 1, 1)
    assert data["counts"]["labels"] == 2
    assert data["source"] == {"kind": "recorded-runs", "stored": True, "runs": 1}
    stored = project.store.read_calibration(cal["judge_id"], cal["label_set_sha256"])
    assert stored == JudgeCalibration.model_validate(cal)
    assert stored.run_ids == [run_id] and project.store.calibration_signed(stored)

    _, again = project.run()
    code, data = cli_json(
        "calibrate", "reviewer", "--labels", str(labels), "--run", run_id,
        "--run", again["run"]["run_id"], "--config", str(project.cfg),
    )  # fmt: skip
    assert code == 0, data
    assert (data["calibration"]["sample_size"], data["source"]["runs"]) == (1, 2)


def test_given_no_verdicts_from_the_judge_when_calibrated_then_it_is_refused(
    tmp_path: Path,
) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    args = fixture_args(cfg)
    args[1] = "judge-ffffffffffffffff"
    code, data = cli_json(*args)
    assert code == 2
    assert "no verdicts from judge-ffffffffffffffff" in data["error"]
