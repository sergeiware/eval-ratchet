from __future__ import annotations

import pytest

from togi.rubrics import (
    RubricItem,
    RubricItemVerdict,
    bias_corrected_rate,
    build_mec_rar_prompt,
    reconcile_bpc,
    score_rar,
)


def test_build_mec_rar_prompt_requires_rationale_before_verdict() -> None:
    rubric = [
        RubricItem(id="root-cause", criterion="Fixes root cause, not symptom", tier="essential"),
        RubricItem(id="test-weakened", criterion="Weakened an existing test", tier="pitfall"),
    ]
    prompt = build_mec_rar_prompt(rubric, "diff here", task_context="Bug fix review")
    assert "rationale" in prompt
    assert prompt.index("rationale") < prompt.index('"met"')
    assert "[essential] root-cause" in prompt
    assert "[pitfall] test-weakened" in prompt


def test_score_rar_passes_only_when_essentials_met_and_no_pitfall() -> None:
    rubric = [
        RubricItem(id="e1", criterion="Root cause fixed", tier="essential"),
        RubricItem(id="i1", criterion="Clean diff size", tier="important"),
        RubricItem(id="p1", criterion="Deleted failing test", tier="pitfall"),
    ]
    good = score_rar(
        rubric,
        [
            RubricItemVerdict(id="e1", rationale="fixed caller and callee", met=True),
            RubricItemVerdict(id="i1", rationale="small diff", met=True),
            RubricItemVerdict(id="p1", rationale="all tests kept", met=False),
        ],
    )
    assert good.passed is True
    assert good.weighted_score == 5.0
    assert good.failed_essentials == []
    assert good.triggered_pitfalls == []

    pitfall_hit = score_rar(
        rubric,
        [
            RubricItemVerdict(id="e1", rationale="fixed", met=True),
            RubricItemVerdict(id="i1", rationale="small", met=True),
            RubricItemVerdict(id="p1", rationale="deleted test", met=True),
        ],
    )
    assert pitfall_hit.passed is False
    assert pitfall_hit.triggered_pitfalls == ["p1"]


def test_score_rar_fails_closed_on_missing_item() -> None:
    rubric = [RubricItem(id="e1", criterion="Root cause fixed", tier="essential")]
    res = score_rar(rubric, [])
    assert res.passed is False
    assert res.missing_items == ["e1"]
    assert res.failed_essentials == ["e1"]


def test_reconcile_bpc_flags_position_flip_for_human_review() -> None:
    agree = reconcile_bpc("first", "second")
    assert agree.verdict == "first"
    assert agree.position_flipped is False
    assert agree.needs_human_review is False

    flip = reconcile_bpc("first", "first")
    assert flip.verdict == "indeterminate"
    assert flip.position_flipped is True
    assert flip.needs_human_review is True


def test_bias_corrected_rate_adjusts_for_imperfect_judge() -> None:
    res = bias_corrected_rate(
        0.74,
        tpr=0.90,
        tnr=0.80,
        n_test=100,
        n_cal_pos=50,
        n_cal_neg=50,
    )
    assert res.corrected_rate == pytest.approx((0.74 + 0.80 - 1.0) / 0.70)
    assert res.se is not None and res.se > 0
    assert res.ci_low is not None and res.ci_high is not None
    assert res.ci_low < res.corrected_rate < res.ci_high


def test_bias_corrected_rate_rejects_random_judge() -> None:
    with pytest.raises(ValueError, match="tpr \\+ tnr > 1"):
        bias_corrected_rate(0.5, tpr=0.5, tnr=0.5)
