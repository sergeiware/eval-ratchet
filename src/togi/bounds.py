"""Reliability bounds stated with every pass count (design T-1.3).

A case that passes all k independent trials supports a one-sided 95% upper bound on its per-run
failure rate of 1 - 0.05^(1/k). For f failures in k trials the bound is the one-sided
Clopper-Pearson upper limit, which reduces to that formula at f = 0. When the trials cannot be
shown independent, the count is labelled correlated and no nominal bound is given.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from togi.errors import Refusal
from togi.records import RoundRecord

CONFIDENCE = 0.95
REQUIRED_DEPENDENCE = (
    "seed",
    "order_index",
    "host",
    "time_bucket",
    "provider_cache_state",
    "process_id",
)
FRESH_CACHE_STATES = {"none", "cold"}


class ReportCheckFailed(Refusal):
    pass


def zero_failure_bound(k: int, confidence: float = CONFIDENCE) -> float:
    if k < 1:
        raise ValueError("k must be at least 1")
    return 1 - (1 - confidence) ** (1 / k)


def _binom_cdf(f: int, k: int, p: float) -> float:
    return sum(math.comb(k, i) * p**i * (1 - p) ** (k - i) for i in range(f + 1))


def failure_rate_upper_bound(failures: int, k: int, confidence: float = CONFIDENCE) -> float:
    """One-sided Clopper-Pearson upper bound on the failure rate after `failures` in k trials."""
    if k < 1 or not 0 <= failures <= k:
        raise ValueError("need 0 <= failures <= k and k >= 1")
    if failures == k:
        return 1.0
    if failures == 0:
        return zero_failure_bound(k, confidence)
    alpha = 1 - confidence
    lo, hi = failures / k, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if _binom_cdf(failures, k, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def failure_rate_lower_bound(failures: int, k: int, confidence: float = CONFIDENCE) -> float:
    """One-sided Clopper-Pearson lower bound on the failure rate after `failures` in k trials.

    By symmetry it is one minus the upper bound on the pass rate after k - failures passes.
    """
    if k < 1 or not 0 <= failures <= k:
        raise ValueError("need 0 <= failures <= k and k >= 1")
    if failures == 0:
        return 0.0
    return 1 - failure_rate_upper_bound(k - failures, k, confidence)


def rate_lower_bound(successes: int, n: int, confidence: float = CONFIDENCE) -> float:
    """One-sided Clopper-Pearson lower bound on a rate after `successes` in n trials.

    It is one minus the upper bound on the complementary rate, so it shares that computation.
    """
    if n < 1 or not 0 <= successes <= n:
        raise ValueError("need 0 <= successes <= n and n >= 1")
    return 1 - failure_rate_upper_bound(n - successes, n, confidence)


def correlation_reasons(records: list[RoundRecord]) -> list[str]:
    reasons: set[str] = set()
    pids: dict[int, int] = defaultdict(int)
    for rec in records:
        dep = rec.dependence
        for name in REQUIRED_DEPENDENCE:
            if getattr(dep, name) is None:
                reasons.add(f"missing dependence.{name}")
        if dep.provider_cache_state is not None and (
            dep.provider_cache_state not in FRESH_CACHE_STATES
        ):
            reasons.add(f"cache state {dep.provider_cache_state!r}")
        if dep.process_id is not None:
            pids[dep.process_id] += 1
        if dep.dependent_group is not None:
            reasons.add("trials in a dependent group")
    if any(n > 1 for n in pids.values()):
        reasons.add("trials share a process")
    return sorted(reasons)


def case_bound(case_id: str, records: list[RoundRecord]) -> dict[str, Any]:
    """One report entry: the pass count and the bound it supports, or the correlated label."""
    k = len(records)
    passes = sum(1 for r in records if r.outcome == "pass")
    reasons = correlation_reasons(records)
    entry: dict[str, Any] = {
        "case_id": case_id,
        "passes": passes,
        "trials": k,
        "confidence": CONFIDENCE,
    }
    if reasons:
        groups: dict[str, list[str]] = defaultdict(list)
        for rec in records:
            group = rec.dependence.dependent_group or f"trial-{rec.trial}"
            groups[group].append(rec.outcome)
        entry.update(
            label="correlated",
            failure_rate_upper_bound=None,
            correlation=reasons,
            groups={
                g: {"outcomes": o, "all_pass": all(x == "pass" for x in o)}
                for g, o in groups.items()
            },
        )
    else:
        entry.update(
            label="independent",
            failure_rate_upper_bound=failure_rate_upper_bound(k - passes, k),
        )
    return entry


def report_entries(records: Iterable[RoundRecord]) -> list[dict[str, Any]]:
    by_case: dict[str, list[RoundRecord]] = defaultdict(list)
    for rec in records:
        by_case[rec.case_id].append(rec)
    return [case_bound(cid, recs) for cid, recs in sorted(by_case.items())]


def check_report(entries: list[dict[str, Any]]) -> None:
    """Fail when any entry states a pass count without its bound or its correlated label."""
    for entry in entries:
        if "passes" not in entry:
            continue
        label = entry.get("label")
        if label == "independent" and isinstance(entry.get("failure_rate_upper_bound"), float):
            continue
        if (
            label == "correlated"
            and entry.get("failure_rate_upper_bound") is None
            and entry.get("correlation")
        ):
            continue
        raise ReportCheckFailed(
            f"case {entry.get('case_id')!r} states a pass count without its bound"
        )
