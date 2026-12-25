from __future__ import annotations

import pytest

from togi.stats import (
    icc_oneway,
    paired_compare,
    pass_pow_k,
    render_paired_comparison,
    t_critical_95,
)


def test_t_critical_95_matches_standard_values() -> None:
    assert t_critical_95(9) == pytest.approx(2.2622, abs=1e-4)
    assert t_critical_95(19) == pytest.approx(2.0930, abs=1e-4)
    assert t_critical_95(100) == pytest.approx(1.984, abs=1e-3)


def test_paired_clustered_t_detects_clear_uplift() -> None:
    base = {f"t{i}": [0.0, 0.0] for i in range(12)}
    cand = {f"t{i}": [1.0, 1.0] if i < 10 else [0.0, 1.0] for i in range(12)}
    cmp = paired_compare(base, cand)
    assert cmp.method == "paired-clustered-t"
    assert cmp.verdict == "keep"
    assert cmp.ci_low is not None and cmp.ci_low > 0.0
    assert cmp.candidate.pass_pow_k == pytest.approx(10 / 12)
    md = render_paired_comparison(cmp)
    assert "### Paired suite comparison: keep" in md
    assert "`paired-clustered-t`" in md


def test_paired_clustered_t_detects_regression() -> None:
    base = {f"t{i}": [1.0, 1.0] for i in range(12)}
    cand = {f"t{i}": [0.0, 0.0] if i < 10 else [1.0, 0.0] for i in range(12)}
    cmp = paired_compare(base, cand)
    assert cmp.method == "paired-clustered-t"
    assert cmp.verdict == "revert"
    assert cmp.ci_high is not None and cmp.ci_high < 0.0


def test_paired_clustered_t_cannot_tell_when_ci_crosses_zero() -> None:
    base = {f"t{i}": [1.0] if i % 2 == 0 else [0.0] for i in range(12)}
    cand = {f"t{i}": [0.0] if i % 2 == 0 else [1.0] for i in range(12)}
    cmp = paired_compare(base, cand)
    assert cmp.method == "paired-clustered-t"
    assert cmp.verdict == "cannot-tell"
    assert cmp.mean_diff == pytest.approx(0.0)


def test_small_n_uses_exact_paired_permutation_fallback() -> None:
    base = {f"t{i}": [0.0, 0.0] for i in range(6)}
    cand = {f"t{i}": [1.0, 1.0] for i in range(6)}
    cmp = paired_compare(base, cand)
    assert cmp.method == "exact-paired-permutation"
    assert cmp.p_value == pytest.approx(2 / 64)
    assert cmp.verdict == "keep"


def test_zero_variance_uses_exact_permutation_even_at_large_n() -> None:
    base = {f"t{i}": [1.0, 1.0] for i in range(12)}
    cand = {f"t{i}": [1.0, 1.0] for i in range(12)}
    cmp = paired_compare(base, cand)
    assert cmp.method == "exact-paired-permutation"
    assert cmp.verdict == "cannot-tell"
    assert cmp.p_value == 1.0
    assert cmp.baseline.icc is None
    assert "N/A (zero variance)" in render_paired_comparison(cmp)


def test_icc_and_pass_pow_k_separate_consistent_from_flaky() -> None:
    consistent = {
        "t1": [1.0, 1.0, 1.0],
        "t2": [1.0, 1.0, 1.0],
        "t3": [0.0, 0.0, 0.0],
        "t4": [0.0, 0.0, 0.0],
    }
    flaky = {
        "t1": [1.0, 0.0, 1.0],
        "t2": [0.0, 1.0, 0.0],
        "t3": [1.0, 0.0, 1.0],
        "t4": [0.0, 1.0, 0.0],
    }
    assert pass_pow_k(consistent) == pytest.approx(0.5)
    assert pass_pow_k(flaky) == pytest.approx(0.0)
    icc_c = icc_oneway(consistent)
    icc_f = icc_oneway(flaky)
    assert icc_c == pytest.approx(1.0)
    assert icc_f is not None and icc_f < 0.0
