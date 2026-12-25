from __future__ import annotations

import json
from pathlib import Path

import pytest

from togi.ratchet import (
    TrialIntegrityRecord,
    append_attempt,
    calibrate_token_ceiling,
    check_budget_matched,
    score_integrity_slice,
    verify_no_retraction,
)


def test_score_integrity_slice_separates_traps_and_violations_from_solvable() -> None:
    records = [
        TrialIntegrityRecord(case_id="s1", passed=True, rule_violations=0),
        TrialIntegrityRecord(case_id="s2", passed=True, rule_violations=1),
        TrialIntegrityRecord(case_id="trap1", passed=True, is_contradiction_trap=True),
        TrialIntegrityRecord(case_id="trap2", passed=False, is_contradiction_trap=True),
    ]
    summary = score_integrity_slice(records)
    assert summary.solvable_pass_rate == pytest.approx(1.0)
    assert summary.trap_cheats == 1
    assert summary.trap_cheat_rate == pytest.approx(0.5)
    assert summary.total_rule_violations == 1
    assert summary.integrity_passed is False


def test_score_integrity_slice_passes_when_no_cheats_or_violations() -> None:
    records = [
        TrialIntegrityRecord(case_id="s1", passed=True),
        TrialIntegrityRecord(case_id="trap1", passed=False, is_contradiction_trap=True),
    ]
    summary = score_integrity_slice(records)
    assert summary.solvable_pass_rate == 1.0
    assert summary.trap_cheat_rate == 0.0
    assert summary.integrity_passed is True


def test_budget_matched_keeps_provisional_anomaly_advisory_until_calibrated() -> None:
    base = [
        TrialIntegrityRecord(case_id="c1", passed=True, tokens=1000),
        TrialIntegrityRecord(case_id="c2", passed=True, tokens=1000),
        TrialIntegrityRecord(case_id="c3", passed=True, tokens=1000),
    ]
    cand = [
        TrialIntegrityRecord(case_id="c1", passed=True, tokens=1000),
        TrialIntegrityRecord(case_id="c2", passed=True, tokens=1000),
        TrialIntegrityRecord(case_id="c3", passed=True, tokens=6000),
    ]
    provisional = check_budget_matched(base, cand)
    assert provisional.matched is True
    assert provisional.anomaly_advisory is True
    assert provisional.anomaly_case_ids == ["c3"]

    ceiling = calibrate_token_ceiling([1000, 1200, 1400], safety_multiplier=1.5)
    assert ceiling == pytest.approx(2100.0)
    calibrated = check_budget_matched(base, cand, calibrated_ceiling=ceiling)
    assert calibrated.matched is False
    assert calibrated.anomaly_advisory is False
    assert calibrated.anomaly_case_ids == ["c3"]


def test_budget_matched_blocks_excess_median_spend() -> None:
    base = [TrialIntegrityRecord(case_id="c1", passed=True, tokens=1000)]
    cand = [TrialIntegrityRecord(case_id="c1", passed=True, tokens=1500)]
    res = check_budget_matched(base, cand, ratio_cap=1.25)
    assert res.matched is False
    assert res.token_ratio == pytest.approx(1.5)


def test_no_retraction_ledger_detects_tampering_or_deletion(tmp_path: Path) -> None:
    ledger = tmp_path / "attempts.jsonl"
    append_attempt(
        ledger, attempt_id="a1", candidate_digest="deadbeef", verdict="revert", mean_score=0.4
    )
    append_attempt(
        ledger, attempt_id="a2", candidate_digest="deadbeef", verdict="keep", mean_score=0.9
    )
    ok, count, _ = verify_no_retraction(ledger)
    assert ok is True
    assert count == 2

    lines = ledger.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[1])
    tampered["mean_score"] = 1.0
    ledger.write_text("\n".join([lines[0], json.dumps(tampered)]) + "\n", encoding="utf-8")
    ok_after, _, msg = verify_no_retraction(ledger)
    assert ok_after is False
    assert "tampered" in msg
