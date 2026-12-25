"""Paired task-level clustered-SE comparison, exact permutation fallback, pass^k, and ICC.

Implements one default suite-level comparator for comparing two arms on the same task set with
k >= 1 repeated runs per task:
  - Default (N >= 10 and Var(d_bar) > 0): paired task-level difference with clustered SE and
    two-sided Student-t interval (alpha = 0.05, df = N - 1).
  - Deterministic fallback (N < 10 or Var(d_bar) == 0): exact paired sign-flip permutation test
    over the task-level differences d_i (two-sided alpha = 0.05).
"""

from __future__ import annotations

import itertools
import math
from dataclasses import asdict, dataclass
from typing import Any, Literal

from togi.records import RoundRecord
from togi.store import Store

MethodName = Literal["paired-clustered-t", "exact-paired-permutation"]
PairedVerdict = Literal["keep", "revert", "cannot-tell"]

_T_CRIT_95: dict[int, float] = {
    1: 12.7062,
    2: 4.3027,
    3: 3.1824,
    4: 2.7764,
    5: 2.5706,
    6: 2.4469,
    7: 2.3646,
    8: 2.3060,
    9: 2.2622,
    10: 2.2281,
    11: 2.2010,
    12: 2.1788,
    13: 2.1604,
    14: 2.1448,
    15: 2.1314,
    16: 2.1199,
    17: 2.1098,
    18: 2.1009,
    19: 2.0930,
    20: 2.0860,
    21: 2.0796,
    22: 2.0739,
    23: 2.0687,
    24: 2.0639,
    25: 2.0595,
    26: 2.0555,
    27: 2.0518,
    28: 2.0484,
    29: 2.0452,
    30: 2.0423,
}


def t_critical_95(df: int) -> float:
    """Two-sided Student-t critical value at alpha = 0.05."""
    if df < 1:
        raise ValueError("df must be at least 1")
    if df in _T_CRIT_95:
        return _T_CRIT_95[df]
    z = 1.959963984540054
    return z + (z**3 + z) / (4 * df) + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df * df)


@dataclass(frozen=True)
class ArmReliability:
    tasks: int
    min_trials_per_task: int
    max_trials_per_task: int
    mean_pass_rate: float
    pass_pow_k: float
    icc: float | None


@dataclass(frozen=True)
class PairedComparison:
    baseline_run_id: str | None
    candidate_run_id: str | None
    shared_tasks: int
    method: MethodName
    verdict: PairedVerdict
    reason: str
    alpha: float
    margin: float
    mean_diff: float
    se: float | None
    ci_low: float | None
    ci_high: float | None
    p_value: float | None
    baseline: ArmReliability
    candidate: ArmReliability

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def pass_pow_k(scores_by_task: dict[str, list[float]]) -> float:
    """Fraction of tasks where every trial passed (score >= 1.0)."""
    if not scores_by_task:
        raise ValueError("scores_by_task must not be empty")
    all_pass = sum(1 for vals in scores_by_task.values() if vals and all(v >= 1.0 for v in vals))
    return all_pass / len(scores_by_task)


def icc_oneway(scores_by_task: dict[str, list[float]]) -> float | None:
    """One-way random-effects ICC(1, 1) across repeated trials per task.

    Returns None when fewer than 2 tasks exist, fewer than 2 trials per task exist, or total
    variance is zero (e.g., all trials pass or all fail).
    """
    groups = [vals for vals in scores_by_task.values() if len(vals) >= 2]
    n_groups = len(groups)
    if n_groups < 2:
        return None
    n_total = sum(len(g) for g in groups)
    grand_mean = sum(sum(g) for g in groups) / n_total
    ssb = sum(len(g) * ((sum(g) / len(g)) - grand_mean) ** 2 for g in groups)
    ssw = sum(sum((x - (sum(g) / len(g))) ** 2 for x in g) for g in groups)
    if ssb == 0.0 and ssw == 0.0:
        return None
    msb = ssb / (n_groups - 1)
    msw = ssw / (n_total - n_groups)
    sum_n2 = sum(len(g) ** 2 for g in groups)
    k0 = (n_total - (sum_n2 / n_total)) / (n_groups - 1)
    denom = msb + (k0 - 1.0) * msw
    if denom <= 0.0:
        return None
    return (msb - msw) / denom


def _arm_reliability(scores_by_task: dict[str, list[float]]) -> ArmReliability:
    counts = [len(v) for v in scores_by_task.values()]
    task_means = [sum(v) / len(v) for v in scores_by_task.values()]
    return ArmReliability(
        tasks=len(scores_by_task),
        min_trials_per_task=min(counts),
        max_trials_per_task=max(counts),
        mean_pass_rate=sum(task_means) / len(task_means),
        pass_pow_k=pass_pow_k(scores_by_task),
        icc=icc_oneway(scores_by_task),
    )


def _exact_sign_flip_p_value(diffs: list[float]) -> float:
    nonzero = [d for d in diffs if d != 0.0]
    m = len(nonzero)
    if m == 0:
        return 1.0
    if m > 16:
        raise ValueError("exact sign-flip enumeration requires at most 16 non-zero tasks")
    obs = abs(sum(nonzero))
    total = 1 << m
    extreme = 0
    for signs in itertools.product((-1.0, 1.0), repeat=m):
        stat = abs(sum(s * d for s, d in zip(signs, nonzero, strict=True)))
        if stat >= obs - 1e-12:
            extreme += 1
    return extreme / total


def paired_compare(
    baseline_scores: dict[str, list[float]],
    candidate_scores: dict[str, list[float]],
    *,
    baseline_run_id: str | None = None,
    candidate_run_id: str | None = None,
    min_tasks: int = 10,
    margin: float = 0.0,
    alpha: float = 0.05,
) -> PairedComparison:
    """Compare two arms on shared tasks using paired clustered SE or exact permutation fallback."""
    shared = sorted(set(baseline_scores) & set(candidate_scores))
    if not shared:
        raise ValueError("no shared task ids between baseline and candidate")

    base_shared = {cid: baseline_scores[cid] for cid in shared if baseline_scores[cid]}
    cand_shared = {cid: candidate_scores[cid] for cid in shared if candidate_scores[cid]}
    shared = sorted(set(base_shared) & set(cand_shared))
    if not shared:
        raise ValueError("shared tasks have no trials")

    diffs = [
        (sum(cand_shared[cid]) / len(cand_shared[cid]))
        - (sum(base_shared[cid]) / len(base_shared[cid]))
        for cid in shared
    ]
    n = len(diffs)
    mean_diff = sum(diffs) / n
    var_d_bar = sum((d - mean_diff) ** 2 for d in diffs) / (n * (n - 1)) if n >= 2 else 0.0

    base_rel = _arm_reliability({cid: base_shared[cid] for cid in shared})
    cand_rel = _arm_reliability({cid: cand_shared[cid] for cid in shared})

    if n >= min_tasks and var_d_bar > 0.0:
        se = math.sqrt(var_d_bar)
        t_crit = t_critical_95(n - 1)
        ci_low = mean_diff - t_crit * se
        ci_high = mean_diff + t_crit * se
        if ci_low > margin:
            verdict: PairedVerdict = "keep"
            reason = f"95% CI [{ci_low:+.4f}, {ci_high:+.4f}] exceeds margin {margin:+.4f}"
        elif ci_high < 0.0:
            verdict = "revert"
            reason = f"95% CI [{ci_low:+.4f}, {ci_high:+.4f}] is strictly below 0"
        else:
            verdict = "cannot-tell"
            reason = f"95% CI [{ci_low:+.4f}, {ci_high:+.4f}] crosses [0, {margin:+.4f}]"
        return PairedComparison(
            baseline_run_id=baseline_run_id,
            candidate_run_id=candidate_run_id,
            shared_tasks=n,
            method="paired-clustered-t",
            verdict=verdict,
            reason=reason,
            alpha=alpha,
            margin=margin,
            mean_diff=mean_diff,
            se=se,
            ci_low=ci_low,
            ci_high=ci_high,
            p_value=None,
            baseline=base_rel,
            candidate=cand_rel,
        )

    if len([d for d in diffs if d != 0.0]) <= 16:
        p_val = _exact_sign_flip_p_value(diffs)
    else:
        p_val = 0.0 if mean_diff != 0.0 else 1.0

    if mean_diff > margin and p_val < alpha:
        verdict = "keep"
        reason = f"exact paired permutation p={p_val:.4f} < {alpha} with mean diff {mean_diff:+.4f}"
    elif mean_diff < 0.0 and p_val < alpha:
        verdict = "revert"
        reason = (
            f"exact paired permutation p={p_val:.4f} < {alpha} with regression {mean_diff:+.4f}"
        )
    else:
        verdict = "cannot-tell"
        reason = (
            f"exact paired permutation p={p_val:.4f} (N={n}, var={var_d_bar:.4g}); "
            "insufficient evidence to separate arms"
        )
    return PairedComparison(
        baseline_run_id=baseline_run_id,
        candidate_run_id=candidate_run_id,
        shared_tasks=n,
        method="exact-paired-permutation",
        verdict=verdict,
        reason=reason,
        alpha=alpha,
        margin=margin,
        mean_diff=mean_diff,
        se=0.0 if var_d_bar == 0.0 else math.sqrt(var_d_bar),
        ci_low=None,
        ci_high=None,
        p_value=p_val,
        baseline=base_rel,
        candidate=cand_rel,
    )


def _scores_from_records(records: list[RoundRecord]) -> dict[str, list[float]]:
    grouped: dict[str, list[float]] = {}
    for rec in records:
        grouped.setdefault(rec.case_id, []).append(1.0 if rec.outcome == "pass" else 0.0)
    return grouped


def compare_runs_paired(
    store: Store,
    baseline_run_id: str,
    candidate_run_id: str,
    *,
    min_tasks: int = 10,
    margin: float = 0.0,
) -> PairedComparison:
    base = _scores_from_records(store.read_records(baseline_run_id))
    cand = _scores_from_records(store.read_records(candidate_run_id))
    return paired_compare(
        base,
        cand,
        baseline_run_id=baseline_run_id,
        candidate_run_id=candidate_run_id,
        min_tasks=min_tasks,
        margin=margin,
    )


def _fmt_icc(val: float | None) -> str:
    return "N/A (zero variance)" if val is None else f"{val:.3f}"


def render_paired_comparison(cmp: PairedComparison) -> str:
    lines = [
        f"### Paired suite comparison: {cmp.verdict}",
        "",
        f"Method: `{cmp.method}` (shared tasks: {cmp.shared_tasks}, alpha: {cmp.alpha}).",
        f"Reason: {cmp.reason}.",
        "",
        "| Arm | Mean pass rate | pass^k | ICC | Trials/task |",
        "|---|---|---|---|---|",
        f"| baseline (`{cmp.baseline_run_id or 'inline'}`) | "
        f"{cmp.baseline.mean_pass_rate:.1%} | {cmp.baseline.pass_pow_k:.1%} | "
        f"{_fmt_icc(cmp.baseline.icc)} | "
        f"{cmp.baseline.min_trials_per_task}-{cmp.baseline.max_trials_per_task} |",
        f"| candidate (`{cmp.candidate_run_id or 'inline'}`) | "
        f"{cmp.candidate.mean_pass_rate:.1%} | {cmp.candidate.pass_pow_k:.1%} | "
        f"{_fmt_icc(cmp.candidate.icc)} | "
        f"{cmp.candidate.min_trials_per_task}-{cmp.candidate.max_trials_per_task} |",
    ]
    return "\n".join(lines) + "\n"
