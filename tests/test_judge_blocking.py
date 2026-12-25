"""When a model judge may block (design T-3.2, read with the AD-2 ruling).

A judge's verdict blocks only when `[judges] policy_ref` names an approved policy, the judge has
a calibration on the current label set and that calibration meets the policy's floors and its
revocation rule, the verdict is determinate and the judge is not of the author's family. Each
test removes one of those and checks that a failing judge verdict no longer fails the trial.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from tests.agents import needs_bwrap
from tests.helpers import cli_json, write_case
from tests.judging import DECISION, PAIRWISE, JudgedProject, judge_case
from togi import load_config
from togi.judges import blocking_refusals
from togi.records import JudgeCalibration

POLICY = f"""
[judges]
policy_ref = "{DECISION}"
label_set = "labels.jsonl"
policy_authorities = [{{ id = "owner", kind = "human" }}, {{ id = "bot", kind = "agent" }}]

[judges.policy]
min_positives = 3
min_negatives = 3
tpr_floor = 0.3
tnr_floor = 0.3
max_age_days = 30
"""
CAL_SUITE = '\n[[suites]]\nname = "cal"\ntrials = 1\n'
FAILS = ("--prefer", "names nothing")  # the judge prefers the reference: the trial fails it


def digest(n: int) -> str:
    return f"{n:064x}"


def calibrated(
    tmp_path: Path, *fake_args: str, policy: str = POLICY, approve: bool = True, **project: Any
) -> JudgedProject:
    """A project whose judge has been calibrated on six correctly judged anchor items, under a
    policy a listed human approved."""
    p = JudgedProject(tmp_path, *(fake_args or FAILS), extra=CAL_SUITE + policy, **project)
    if approve and DECISION in policy:
        code, data = cli_json("approve-judge-policy", "--by", "owner", "--config", str(p.cfg))
        assert code == 0, data
    run_id = anchor_run(p)
    code, data = cli_json("calibrate", "reviewer", "--run", run_id, "--config", str(p.cfg))
    assert code == 0, data
    assert data["source"] == {"kind": "recorded-runs", "stored": True, "runs": 1}
    return p


def anchor_run(p: JudgedProject) -> str:
    """Run six anchor cases through the project's judge and label each pair as a person would:
    a reply that names nothing fails, one that names something passes. Returns the run id."""
    for n in range(6):
        fails = n < 3
        reply = f"reply {n} names GOOD-{n}" if fails else f"reply {n} names nothing"
        write_case(
            p.root, f"anchor-{n}", judge_case(PAIRWISE, reply=reply), suite="cal",
            files={"reference.txt": f"the reply names nothing {n}\n" if fails else f"ok {n}\n"},
        )  # fmt: skip
    code, data = cli_json("run", "--suite", "cal", "--config", str(p.cfg))
    run_id = data["run"]["run_id"]
    labels = []
    for record in p.store.read_records(run_id):
        first = next(g for g in record.grader_results if g.presentation_order == 1)
        human = "fail" if record.case_id < "anchor-3" else "pass"
        labels.append(
            {"schema_version": 1, "item_sha256": first.item_sha256, "verdict": human,
             "labeller_id": "reviewer-1", "source_kind": "anchor", "pair_id": first.pair_id}
        )  # fmt: skip
    (p.root / "labels.jsonl").write_text("".join(json.dumps(r) + "\n" for r in labels))
    return run_id


def counted(p: JudgedProject) -> tuple[int, dict[str, Any], str]:
    code, data = p.run()
    run_id = data["run"]["run_id"]
    (record,) = p.store.read_records(run_id)
    return code, p.judge_results(run_id)[-1], record.outcome


@needs_bwrap
def test_given_an_approved_policy_and_a_calibration_that_meets_it_when_the_judge_fails_a_trial_then_its_verdict_blocks(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path)
    _, shown = cli_json("judge", "reviewer", "--config", str(p.cfg))
    assert shown["blocking"] == {"allowed": True, "refusals": []}
    code, result, outcome = counted(p)
    assert (result["passed"], result["blocking"]) == (False, True)
    assert (code, outcome) == (5, "fail")


@needs_bwrap
def test_given_no_approved_policy_when_the_judge_fails_a_trial_then_it_is_refused_blocking(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path, policy=POLICY.replace(f'policy_ref = "{DECISION}"', ""))
    code, result, outcome = counted(p)
    assert (result["passed"], result["blocking"]) == (False, False)
    assert "policy_ref is empty" in result["detail"]
    assert (code, outcome) == (0, "pass")


@needs_bwrap
def test_given_no_calibration_on_the_current_label_set_when_the_judge_fails_a_trial_then_it_is_refused_blocking(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path)
    with (p.root / "labels.jsonl").open("a") as fh:
        fh.write(json.dumps({"schema_version": 1, "item_sha256": digest(9), "verdict": "pass",
                             "labeller_id": "reviewer-1", "source_kind": "anchor"}) + "\n")  # fmt: skip
    code, result, outcome = counted(p)
    assert result["blocking"] is False
    assert "has no calibration on the current label set" in result["detail"]
    assert (code, outcome) == (0, "pass")


@needs_bwrap
def test_given_a_changed_judge_prompt_when_the_judge_fails_a_trial_then_the_new_judge_id_is_refused_blocking(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path)
    (p.root / "judges" / "reviewer.md").write_text("Judge differently.\n")
    code, result, outcome = counted(p)
    assert result["blocking"] is False
    assert f"{result['judge_id']} has no calibration" in result["detail"]
    assert (code, outcome) == (0, "pass")


@needs_bwrap
def test_given_a_calibration_below_the_policy_floors_when_the_judge_fails_a_trial_then_it_is_refused_blocking(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path, policy=POLICY.replace("min_positives = 3", "min_positives = 4"))
    code, result, outcome = counted(p)
    assert result["blocking"] is False
    assert "3 positives, below the policy's 4" in result["detail"]
    assert (code, outcome) == (0, "pass")


@needs_bwrap
def test_given_a_calibration_one_second_past_the_policy_age_when_checked_then_it_is_revoked_and_at_the_age_it_is_not(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path)
    (path,) = (p.records / "calibrations").glob("*/*.json")
    cal = JudgeCalibration.model_validate_json(path.read_text())
    cfg = load_config(p.cfg)
    limit = cal.measured_at + timedelta(days=30)
    assert blocking_refusals(cfg, cal.judge_id, now=limit) == []
    (late,) = blocking_refusals(cfg, cal.judge_id, now=limit + timedelta(seconds=1))
    assert "30.00 days old; the policy revokes it after 30" in late


@needs_bwrap
def test_given_a_calibrated_judge_of_the_authors_family_when_it_fails_a_trial_then_it_stays_advisory(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path, family="claude")
    code, result, outcome = counted(p)
    assert (result["same_family"], result["blocking"]) == (True, False)
    assert (code, outcome) == (0, "pass")


@needs_bwrap
def test_given_a_calibrated_judge_whose_orders_disagree_when_graded_then_the_indeterminate_result_does_not_block(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path, "--verdict", "second")
    code, result, outcome = counted(p)
    assert (result["passed"], result["blocking"]) == (None, False)
    assert (code, outcome) == (0, "pass")


def test_given_a_policy_ref_without_floors_or_not_naming_a_decision_when_loaded_then_the_config_is_refused(
    tmp_path: Path,
) -> None:
    for bad, message in (
        ('[judges]\npolicy_ref = "' + DECISION + '"\n', "states no floors"),
        ('[judges]\npolicy_ref = "approved"\n', "must name the approved decision"),
    ):
        p = JudgedProject(tmp_path / message.split()[0], extra=bad)
        code, data = cli_json("validate", "--config", str(p.cfg))
        assert code == 2
        assert message in data["error"]


@needs_bwrap
def test_given_a_policy_nobody_approved_when_the_judge_fails_a_trial_then_it_is_refused_blocking(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path, approve=False)
    code, result, outcome = counted(p)
    assert result["blocking"] is False
    assert (
        f"no approval of {DECISION} with the configured confidence and floors" in (result["detail"])
    )
    assert (code, outcome) == (0, "pass")


@needs_bwrap
def test_given_an_approval_by_someone_not_a_listed_human_when_recorded_then_it_is_refused(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path, approve=False)
    for by in ("bot", "stranger"):
        code, data = cli_json("approve-judge-policy", "--by", by, "--config", str(p.cfg))
        assert code == 2
        assert f"{by!r} is not a human listed in [judges] policy_authorities" in data["error"]
    assert not (p.records / "policies").exists()


@needs_bwrap
def test_given_an_approved_policy_whose_floors_were_lowered_after_approval_when_the_judge_fails_then_it_is_refused_blocking(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path)
    text = p.cfg.read_text().replace("tpr_floor = 0.3", "tpr_floor = 0.1")
    p.cfg.write_text(text)
    code, result, outcome = counted(p)
    assert result["blocking"] is False
    assert "no approval of" in result["detail"]
    assert (code, outcome) == (0, "pass")


@needs_bwrap
def test_given_an_approval_whose_approver_was_delisted_when_the_judge_fails_then_it_is_refused_blocking(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path)
    p.cfg.write_text(
        p.cfg.read_text().replace('id = "owner", kind = "human"', 'id = "x", kind = "human"')
    )
    code, result, outcome = counted(p)
    assert result["blocking"] is False
    assert "'owner', who approved the policy, is not a human listed" in result["detail"]
    assert (code, outcome) == (0, "pass")


@needs_bwrap
def test_given_perfect_verdicts_from_a_file_when_calibrated_then_nothing_is_stored_and_the_judge_cannot_block(
    tmp_path: Path,
) -> None:
    p = JudgedProject(tmp_path, *FAILS, extra=POLICY)
    assert cli_json("approve-judge-policy", "--by", "owner", "--config", str(p.cfg))[0] == 0
    labels = [
        {"schema_version": 1, "item_sha256": digest(n), "verdict": "fail" if n < 3 else "pass",
         "labeller_id": "reviewer-1", "source_kind": "anchor"}
        for n in range(6)
    ]  # fmt: skip
    (p.root / "labels.jsonl").write_text("".join(json.dumps(r) + "\n" for r in labels))
    _, shown = cli_json("judge", "reviewer", "--config", str(p.cfg))
    fabricated = [
        {"schema_version": 1, "judge_id": shown["judge_id"], "item_sha256": r["item_sha256"],
         "verdict": r["verdict"]}
        for r in labels
    ]  # fmt: skip
    path = tmp_path / "verdicts.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in fabricated))
    code, data = cli_json("calibrate", "reviewer", "--verdicts", str(path), "--config", str(p.cfg))
    assert code == 0, data
    assert (data["calibration"]["tpr"], data["calibration"]["tnr"]) == (1.0, 1.0)
    assert data["source"] == {"kind": "verdicts-file", "stored": False, "runs": 0}
    assert not (p.records / "calibrations").exists()
    code, result, outcome = counted(p)
    assert result["blocking"] is False
    assert "has no calibration on the current label set" in result["detail"]
    assert (code, outcome) == (0, "pass")


@needs_bwrap
def test_given_a_stored_calibration_edited_after_signing_when_the_judge_fails_a_trial_then_it_is_refused_blocking(
    tmp_path: Path,
) -> None:
    p = calibrated(tmp_path, policy=POLICY.replace("min_positives = 3", "min_positives = 4"))
    (path,) = (p.records / "calibrations").glob("*/*.json")
    cal = JudgeCalibration.model_validate_json(path.read_text())
    bounds = {**cal.confidence_bounds, "positives": 40}
    path.write_text(cal.model_copy(update={"confidence_bounds": bounds}).model_dump_json())
    code, result, outcome = counted(p)
    assert result["blocking"] is False
    assert "is not one this store signed from verified recorded runs" in result["detail"]
    assert (code, outcome) == (0, "pass")


@needs_bwrap
def test_given_a_run_whose_records_were_edited_when_calibrated_from_it_then_it_is_refused(
    tmp_path: Path,
) -> None:
    p = JudgedProject(tmp_path, *FAILS, extra=CAL_SUITE + POLICY)
    run_id = anchor_run(p)
    records = p.store.records_path(run_id)
    text = records.read_text()
    assert '"passed":false' in text
    records.write_text(text.replace('"passed":false', '"passed":true'))
    code, data = cli_json("calibrate", "reviewer", "--run", run_id, "--config", str(p.cfg))
    assert code == 2
    assert run_id in data["error"]
    assert not (p.records / "calibrations").exists()
