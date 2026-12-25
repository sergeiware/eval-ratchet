from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.factories import round_fields
from tests.helpers import cli, write_case, write_config
from togi.bounds import (
    ReportCheckFailed,
    case_bound,
    check_report,
    failure_rate_lower_bound,
    failure_rate_upper_bound,
    zero_failure_bound,
)
from togi.records import RoundRecord


def records(k: int, passes: int, **dependence) -> list[RoundRecord]:
    out = []
    for t in range(1, k + 1):
        f = round_fields(record_id=f"r{t}", trial=t)
        f.update(run_id="run", previous_record_sha256="0" * 64, record_sha256="1" * 64)
        f["outcome"] = "pass" if t <= passes else "fail"
        f["dependence"] = {**f["dependence"], "process_id": 1000 + t, **dependence}
        out.append(RoundRecord.model_validate(f))
    return out


@pytest.mark.parametrize(("k", "expected"), [(3, 0.6316), (29, 0.0982), (59, 0.0495)])
def test_given_all_k_trials_pass_when_bounded_then_the_bound_is_one_minus_alpha_root_k(
    k: int, expected: float
) -> None:
    entry = case_bound("c", records(k, k))
    assert entry["label"] == "independent"
    assert entry["failure_rate_upper_bound"] == pytest.approx(1 - 0.05 ** (1 / k))
    assert entry["failure_rate_upper_bound"] == pytest.approx(expected, abs=1e-4)


def test_given_some_failures_when_bounded_then_the_clopper_pearson_upper_limit_is_used() -> None:
    ub = failure_rate_upper_bound(1, 3)
    assert math.comb(3, 0) * (1 - ub) ** 3 + 3 * ub * (1 - ub) ** 2 == pytest.approx(0.05, abs=1e-9)
    assert failure_rate_upper_bound(0, 3) == pytest.approx(zero_failure_bound(3))
    assert failure_rate_upper_bound(3, 3) == 1.0


@pytest.mark.parametrize(
    ("failures", "k", "lower", "upper"),
    [
        # Two-sided 90% Clopper-Pearson limits, i.e. both one-sided 95% limits.
        (5, 10, 0.2224, 0.7776),
        (0, 10, 0.0, 0.2589),
        (10, 10, 0.7411, 1.0),
        (1, 3, 0.0170, 0.8647),
    ],
)
def test_given_known_counts_when_bounded_then_both_one_sided_limits_match_published_values(
    failures: int, k: int, lower: float, upper: float
) -> None:
    assert failure_rate_lower_bound(failures, k) == pytest.approx(lower, abs=1e-4)
    assert failure_rate_upper_bound(failures, k) == pytest.approx(upper, abs=1e-4)


def test_given_f_failures_when_lower_bounded_then_the_tail_probability_is_alpha() -> None:
    lb = failure_rate_lower_bound(6, 10)
    tail = sum(math.comb(10, i) * lb**i * (1 - lb) ** (10 - i) for i in range(6, 11))
    assert tail == pytest.approx(0.05, abs=1e-9)
    with pytest.raises(ValueError):
        failure_rate_lower_bound(11, 10)


def test_given_invalid_counts_when_bounded_then_refused() -> None:
    with pytest.raises(ValueError):
        failure_rate_upper_bound(4, 3)
    with pytest.raises(ValueError):
        zero_failure_bound(0)


@pytest.mark.parametrize(
    ("dependence", "reason"),
    [
        ({"seed": None}, "missing dependence.seed"),
        ({"host": None}, "missing dependence.host"),
        ({"process_id": 42}, "trials share a process"),
        ({"provider_cache_state": "warm"}, "cache state 'warm'"),
        ({"dependent_group": "outage-1"}, "trials in a dependent group"),
    ],
)
def test_given_correlated_or_undocumented_trials_when_bounded_then_labelled_correlated_without_a_bound(
    dependence: dict, reason: str
) -> None:
    entry = case_bound("c", records(3, 3, **dependence))
    assert entry["label"] == "correlated"
    assert entry["failure_rate_upper_bound"] is None
    assert reason in entry["correlation"]
    assert entry["groups"]
    check_report([entry])


def test_given_a_report_entry_without_its_bound_when_checked_then_the_check_fails() -> None:
    entry = case_bound("c", records(3, 3))
    check_report([entry])
    stripped = {k: v for k, v in entry.items() if k != "failure_rate_upper_bound"}
    with pytest.raises(ReportCheckFailed, match="without its bound"):
        check_report([stripped])
    with pytest.raises(ReportCheckFailed):
        check_report([{**entry, "label": "correlated", "failure_rate_upper_bound": None}])


@needs_bwrap
def test_given_a_completed_run_when_reported_then_every_case_states_its_bound(
    tmp_path: Path,
) -> None:
    root = tmp_path / "p"
    cfg = write_config(root, tmp_path / "rec")
    write_case(
        root, "c1", 'prompt = "true"\n[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
    )
    run = cli("run", "--suite", "s", "--trials", "3", "--config", str(cfg))
    assert run.exit_code == 0, run.stderr
    run_id = run.stdout.strip()
    text = cli("report", run_id, "--config", str(cfg))
    assert text.exit_code == 0
    assert "c1: 3/3 passed; failure rate <= 0.632 at 95% (one-sided)" in text.stdout
    data = json.loads(cli("report", run_id, "--json", "--config", str(cfg)).stdout)
    assert data["cases"][0]["failure_rate_upper_bound"] == pytest.approx(zero_failure_bound(3))
