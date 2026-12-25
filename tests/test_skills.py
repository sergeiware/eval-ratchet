from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from togi.records import (
    ComparabilityKey,
    Dependence,
    GraderResult,
    RoundRecord,
)
from togi.skills import (
    compute_activation,
    detect_skill_triggered,
    evaluate_skill_runs,
    render_skill_report,
)

ZERO_HASH = "0" * 64


def _make_record(
    run_id: str,
    case_id: str,
    trial: int,
    outcome: str,
    arm: str = "candidate",
    triggered: bool | None = None,
) -> RoundRecord:
    now = datetime.now(UTC)
    graders: list[GraderResult] = []
    if triggered is not None:
        graders.append(
            GraderResult(
                type="skill_triggered",
                passed=triggered,
                blocking=False,
                deterministic=True,
                detail="skill trigger check",
            )
        )
    return RoundRecord(
        record_id=f"{run_id}-{case_id}-{trial}",
        run_id=run_id,
        arm=arm,
        case_id=case_id,
        trial=trial,
        invocation_id=f"inv-{case_id}-{trial}",
        author_family="anthropic",
        seal_tier="score",
        dependence=Dependence(
            seed=None,
            order_index=trial,
            host="test-host",
            time_bucket="2026-12-25",
            provider_cache_state="unknown",
            process_id=1,
            dependent_group=None,
        ),
        comparability_key=ComparabilityKey(
            agent_model="test-model",
            effort="medium",
            harness_commit=None,
            context_generation=None,
            artifact_digest=None,
            grants_digest=ZERO_HASH,
            resource_limits={},
            judge_id=None,
            case_set_sha256=ZERO_HASH,
            anchor_set_version=None,
            seal_tier="score",
        ),
        outcome=outcome,
        grader_results=graders,
        trace_ref=None,
        cost_usd=0.0,
        wall_seconds=1.0,
        admission=None,
        started_at=now,
        ended_at=now,
        previous_record_sha256=ZERO_HASH,
        record_sha256=ZERO_HASH,
    )


def test_compute_activation_metrics() -> None:
    metrics = compute_activation(
        [
            (True, True),
            (True, True),
            (True, False),
            (False, True),
            (False, False),
            (False, False),
        ]
    )
    assert metrics.tp == 2
    assert metrics.fn == 1
    assert metrics.fp == 1
    assert metrics.tn == 2
    assert metrics.precision == pytest.approx(2 / 3)
    assert metrics.recall == pytest.approx(2 / 3)
    assert metrics.f1 == pytest.approx(2 / 3)
    assert metrics.false_trigger_rate == pytest.approx(1 / 3)


def test_compute_activation_zero_denominators() -> None:
    metrics = compute_activation([])
    assert metrics.precision is None
    assert metrics.recall is None
    assert metrics.f1 is None
    assert metrics.false_trigger_rate is None


def test_detect_skill_triggered_from_transcript(tmp_path: Path) -> None:
    transcript = tmp_path / "trace.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps({"type": "assistant", "content": [{"type": "text", "text": "hi"}]}),
                json.dumps(
                    {
                        "type": "assistant",
                        "content": [
                            {"type": "tool_use", "name": "Skill", "input": {"skill": "bug-fix"}}
                        ],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    rec = _make_record("cand", "c1", 1, "pass")
    assert detect_skill_triggered(rec, transcript, skill_name="bug-fix") is True
    assert detect_skill_triggered(rec, transcript, skill_name="other-skill") is False


def test_ceiling_saturation_returns_cannot_tell_never_no_uplift() -> None:
    base = [_make_record("b", f"c{i}", 1, "pass", arm="baseline") for i in range(5)]
    cand = [
        _make_record("c", f"c{i}", 1, "pass", arm="candidate", triggered=True) for i in range(5)
    ]
    report = evaluate_skill_runs(base, cand, baseline_run_id="b", candidate_run_id="c")
    assert report.verdict == "cannot-tell"
    assert "ceiling" in report.reason
    assert report.positive_baseline_rate == 1.0
    assert report.positive_uplift == 0.0
    assert report.activation.recall == 1.0


def test_discriminative_uplift_and_negative_control() -> None:
    base = [
        _make_record("b", "pos1", 1, "fail", arm="baseline"),
        _make_record("b", "pos2", 1, "fail", arm="baseline"),
        _make_record("b", "neg1", 1, "pass", arm="baseline"),
    ]
    cand = [
        _make_record("c", "pos1", 1, "pass", arm="candidate", triggered=True),
        _make_record("c", "pos2", 1, "pass", arm="candidate", triggered=True),
        _make_record("c", "neg1", 1, "pass", arm="candidate", triggered=False),
    ]
    report = evaluate_skill_runs(
        base,
        cand,
        baseline_run_id="b",
        candidate_run_id="c",
        negative_cases={"neg1"},
        skill_name="my-skill",
    )
    assert report.verdict == "uplift"
    assert report.positive_uplift == pytest.approx(1.0)
    assert report.negative_delta == pytest.approx(0.0)
    assert report.activation.precision == 1.0
    assert report.activation.recall == 1.0
    assert report.activation.false_trigger_rate == 0.0
    md = render_skill_report(report)
    assert "### Skill uplift report: uplift" in md
    assert "`neg1` | negative" in md


def test_negative_control_regression_fails_even_with_positive_uplift() -> None:
    base = [
        _make_record("b", "pos1", 1, "fail", arm="baseline"),
        _make_record("b", "neg1", 1, "pass", arm="baseline"),
    ]
    cand = [
        _make_record("c", "pos1", 1, "pass", arm="candidate", triggered=True),
        _make_record("c", "neg1", 1, "fail", arm="candidate", triggered=True),
    ]
    report = evaluate_skill_runs(
        base,
        cand,
        baseline_run_id="b",
        candidate_run_id="c",
        negative_cases={"neg1"},
    )
    assert report.verdict == "regression"
    assert report.activation.fp == 1
    assert report.activation.false_trigger_rate == 1.0


def test_discriminative_no_uplift() -> None:
    base = [
        _make_record("b", "pos1", 1, "fail", arm="baseline"),
        _make_record("b", "pos2", 1, "pass", arm="baseline"),
    ]
    cand = [
        _make_record("c", "pos1", 1, "fail", arm="candidate", triggered=False),
        _make_record("c", "pos2", 1, "pass", arm="candidate", triggered=True),
    ]
    report = evaluate_skill_runs(base, cand, baseline_run_id="b", candidate_run_id="c")
    assert report.verdict == "no-uplift"
    assert report.activation.recall == pytest.approx(0.5)
