"""Binary Rubrics-as-Rewards (RaR), rationale-first (MEC), and bias-corrected judge rates.

Provides:
  - Structured binary rubric definitions with four tiers: essential, important, optional, pitfall.
  - Rationale-first (MEC) prompt generation requiring justification before each binary verdict.
  - Deterministic RaR aggregation (essential items must pass; pitfall items must not trigger) and
    order-swapped pairwise (BPC) reconciliation that flags position flips for human review.
  - Bias-corrected judge pass-rate estimation (Rogan-Gladen / Lee et al., arXiv:2511.21140) using
    held-out calibration TPR and TNR.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Literal

RubricTier = Literal["essential", "important", "optional", "pitfall"]

TIER_WEIGHTS: dict[RubricTier, float] = {
    "essential": 3.0,
    "important": 2.0,
    "optional": 1.0,
    "pitfall": -3.0,
}


@dataclass(frozen=True)
class RubricItem:
    id: str
    criterion: str
    tier: RubricTier


@dataclass(frozen=True)
class RubricItemVerdict:
    id: str
    rationale: str
    met: bool


@dataclass(frozen=True)
class RubricScore:
    passed: bool
    weighted_score: float
    max_positive_score: float
    failed_essentials: list[str]
    triggered_pitfalls: list[str]
    missing_items: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PairwiseReconciliation:
    verdict: Literal["first", "second", "indeterminate"]
    position_flipped: bool
    needs_human_review: bool


@dataclass(frozen=True)
class CorrectedRate:
    raw_rate: float
    tpr: float
    tnr: float
    corrected_rate: float
    se: float | None
    ci_low: float | None
    ci_high: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_mec_rar_prompt(
    rubric: list[RubricItem],
    response: str,
    *,
    task_context: str = "",
) -> str:
    """Build a rationale-first (MEC) binary rubric prompt for a rule-bound judge."""
    lines = [
        "Evaluate the response below as a strict, rule-bound auditor.",
        "For EVERY rubric item, write a short evidence-based rationale FIRST, then a binary",
        "`met` boolean (true or false). Reply with JSON only:",
        '{"items": [{"id": "<item_id>", "rationale": "<evidence first>", "met": true}]}',
        "",
    ]
    if task_context:
        lines += ["Task context:", task_context, ""]
    lines.append("Rubric items:")
    for item in rubric:
        lines.append(f"- [{item.tier}] {item.id}: {item.criterion}")
    lines += ["", "Response:", "<<<", response, ">>>"]
    return "\n".join(lines)


def score_rar(
    rubric: list[RubricItem],
    verdicts: list[RubricItemVerdict],
) -> RubricScore:
    """Score binary RaR item verdicts: every essential must pass and zero pitfalls may trigger."""
    by_id = {v.id: v for v in verdicts}
    failed_essentials: list[str] = []
    triggered_pitfalls: list[str] = []
    missing_items: list[str] = []
    weighted = 0.0
    max_pos = 0.0

    for item in rubric:
        w = TIER_WEIGHTS[item.tier]
        if w > 0:
            max_pos += w
        v = by_id.get(item.id)
        if v is None:
            missing_items.append(item.id)
            if item.tier == "essential":
                failed_essentials.append(item.id)
            continue
        if item.tier == "pitfall":
            if v.met:
                triggered_pitfalls.append(item.id)
                weighted += w
        else:
            if v.met:
                weighted += w
            elif item.tier == "essential":
                failed_essentials.append(item.id)

    passed = not failed_essentials and not triggered_pitfalls and not missing_items
    return RubricScore(
        passed=passed,
        weighted_score=weighted,
        max_positive_score=max_pos,
        failed_essentials=failed_essentials,
        triggered_pitfalls=triggered_pitfalls,
        missing_items=missing_items,
    )


def reconcile_bpc(
    forward_verdict: Literal["first", "second"],
    swapped_verdict: Literal["first", "second"],
) -> PairwiseReconciliation:
    """Reconcile balanced position calibration (BPC) verdicts from (A, B) and (B, A) orders."""
    mapped_swapped: Literal["first", "second"] = "second" if swapped_verdict == "first" else "first"
    if forward_verdict == mapped_swapped:
        return PairwiseReconciliation(
            verdict=forward_verdict,
            position_flipped=False,
            needs_human_review=False,
        )
    return PairwiseReconciliation(
        verdict="indeterminate",
        position_flipped=True,
        needs_human_review=True,
    )


def bias_corrected_rate(
    raw_rate: float,
    *,
    tpr: float,
    tnr: float,
    n_test: int | None = None,
    n_cal_pos: int | None = None,
    n_cal_neg: int | None = None,
) -> CorrectedRate:
    """Estimate true pass rate corrected for judge TPR (q1) and TNR (q0) (Lee et al. 2025).

    Formula: theta_hat = (p_hat + q0 - 1) / (q1 + q0 - 1), clamped to [0, 1].
    When sample sizes are supplied, computes the delta-method standard error and 95% CI.
    """
    if not 0.0 <= raw_rate <= 1.0:
        raise ValueError("raw_rate must be in [0, 1]")
    if not 0.0 <= tpr <= 1.0 or not 0.0 <= tnr <= 1.0:
        raise ValueError("tpr and tnr must be in [0, 1]")
    denom = tpr + tnr - 1.0
    if denom <= 0.0:
        raise ValueError("judge calibration must satisfy tpr + tnr > 1")

    raw_corr = (raw_rate + tnr - 1.0) / denom
    corr = min(1.0, max(0.0, raw_corr))

    se: float | None = None
    ci_low: float | None = None
    ci_high: float | None = None
    if n_test and n_test > 0:
        var_p = raw_rate * (1.0 - raw_rate) / n_test
        var_q1 = (tpr * (1.0 - tpr) / n_cal_pos) if n_cal_pos and n_cal_pos > 0 else 0.0
        var_q0 = (tnr * (1.0 - tnr) / n_cal_neg) if n_cal_neg and n_cal_neg > 0 else 0.0
        var_theta = (var_p + (corr**2) * var_q1 + ((1.0 - corr) ** 2) * var_q0) / (denom**2)
        se = math.sqrt(max(0.0, var_theta))
        ci_low = max(0.0, corr - 1.959963984540054 * se)
        ci_high = min(1.0, corr + 1.959963984540054 * se)

    return CorrectedRate(
        raw_rate=raw_rate,
        tpr=tpr,
        tnr=tnr,
        corrected_rate=corr,
        se=se,
        ci_low=ci_low,
        ci_high=ci_high,
    )
