"""The calibration statistics against worked examples computed outside this package.

AC1 references: the `irrCAC` package (PyPI, version 0.4.4, `CAC(ratings).gwet()`, which rounds
to five decimals), run in a throwaway environment on the two-rater tables below, and the first
table worked by hand. Each table is (both positive, only rater 1 positive, only rater 2 positive,
both negative). The (118, 5, 2, 0) table is the high-agreement case where Cohen's kappa is near
zero while AC1 stays high, the reason the design reports AC1.

Bound references: `scipy.stats.beta.ppf(1 - c, s, n - s + 1)`, the exact one-sided
Clopper-Pearson lower limit, and the published two-sided 95% Clopper-Pearson interval for 5 of
10, (0.1871, 0.8129), whose lower end is the one-sided bound at 0.975.
"""

from __future__ import annotations

import pytest

from togi.bounds import rate_lower_bound
from togi.calibrate import gwet_ac1


def table(both: int, first_only: int, second_only: int, neither: int) -> list[tuple[bool, bool]]:
    return (
        [(True, True)] * both
        + [(True, False)] * first_only
        + [(False, True)] * second_only
        + [(False, False)] * neither
    )


@pytest.mark.parametrize(
    ("cells", "expected"),
    [
        # By hand: pa = 0.7, q = (0.7 + 0.6) / 2 = 0.65, pe = 0.455, AC1 = 0.245 / 0.545.
        ((5, 2, 1, 2), 0.44954),
        ((90, 5, 5, 0), 0.8895),
        ((40, 9, 6, 45), 0.70075),
        ((118, 5, 2, 0), 0.94078),
    ],
    ids=["hand-worked-10", "no-joint-negatives", "balanced-100", "kappa-paradox"],
)
def test_given_a_two_rater_table_when_ac1_is_computed_then_it_matches_the_reference_value(
    cells: tuple[int, int, int, int], expected: float
) -> None:
    assert gwet_ac1(table(*cells)) == pytest.approx(expected, abs=5e-6)


def test_given_identical_raters_or_no_items_when_ac1_is_computed_then_it_is_one_or_none() -> None:
    assert gwet_ac1(table(3, 0, 0, 7)) == pytest.approx(1.0)
    assert gwet_ac1([]) is None


@pytest.mark.parametrize(
    ("successes", "n", "confidence", "expected"),
    [
        (10, 10, 0.95, 0.741134),
        (5, 10, 0.975, 0.187086),
        (18, 20, 0.95, 0.717381),
        (45, 50, 0.95, 0.801167),
        (0, 10, 0.95, 0.0),
    ],
    ids=["all-10", "half-of-10", "18-of-20", "45-of-50", "none-of-10"],
)
def test_given_a_count_when_the_rate_lower_bound_is_computed_then_it_matches_clopper_pearson(
    successes: int, n: int, confidence: float, expected: float
) -> None:
    assert rate_lower_bound(successes, n, confidence) == pytest.approx(expected, abs=1e-6)


def test_given_an_impossible_count_when_the_rate_lower_bound_is_asked_then_it_is_refused() -> None:
    with pytest.raises(ValueError):
        rate_lower_bound(3, 2)
    with pytest.raises(ValueError):
        rate_lower_bound(0, 0)
