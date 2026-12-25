from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, write_case, write_config
from togi.records import KEY_FIELDS
from togi.store import Store

PASS = 'prompt = "true"\n[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
FAIL = PASS.replace("equals = 0", "equals = 4")


def run(tmp_path: Path, *cases: tuple[str, str], extra: str = "", trials: int = 2):
    root = tmp_path / "p"
    cfg = write_config(root, tmp_path / "rec", extra=extra)
    for case_id, body in cases:
        write_case(root, case_id, body)
    result = cli("run", "--suite", "s", "--trials", str(trials), "--config", str(cfg), "--json")
    data = json.loads(result.stdout)
    return result, data["run"], Store(tmp_path / "rec").read_records(data["run"]["run_id"])


@needs_bwrap
def test_given_a_command_run_when_recorded_then_wall_seconds_is_set_and_cost_is_null(
    tmp_path: Path,
) -> None:
    _, _, records = run(tmp_path, ("a", PASS))
    for rec in records:
        assert rec.wall_seconds >= 0
        assert rec.cost_usd is None
        assert rec.admission is None
    assert not {"wall_seconds", "cost_usd", "admission"} & set(KEY_FIELDS)


@needs_bwrap
def test_given_an_admission_command_when_recorded_then_each_trial_carries_its_own_reading(
    tmp_path: Path,
) -> None:
    long_line = "x" * 1500
    extra = f'\n[admission]\ncommand = ["bash", "-c", "echo load-ok; echo {long_line} >&2"]\n'
    _, _, records = run(tmp_path, ("a", PASS), extra=extra)
    for rec in records:
        assert rec.admission is not None
        assert rec.admission.exit_code == 0
        assert rec.admission.output.startswith("load-ok\n")
        assert len(rec.admission.output) == 1000


def test_given_a_refusing_admission_command_when_recorded_then_its_reading_is_kept(
    tmp_path: Path,
) -> None:
    extra = '\n[admission]\ncommand = ["bash", "-c", "echo busy; exit 7"]\n'
    result, _, records = run(tmp_path, ("a", PASS), extra=extra, trials=1)
    assert result.exit_code == 5
    assert records[0].outcome == "error"
    assert (records[0].admission.exit_code, records[0].admission.output) == (7, "busy\n")


@needs_bwrap
def test_given_solved_and_unsolved_cases_when_a_run_completes_then_per_solved_case_rates_are_set(
    tmp_path: Path,
) -> None:
    _, suite_run, records = run(tmp_path, ("a", PASS), ("b", FAIL))
    assert suite_run["solved_cases"] == 1
    assert suite_run["cost_per_solved_case_usd"] is None
    total = sum(r.wall_seconds for r in records)
    assert suite_run["wall_seconds_per_solved_case"] == pytest.approx(total)


@needs_bwrap
def test_given_no_solved_case_when_a_run_completes_then_per_solved_case_rates_are_null(
    tmp_path: Path,
) -> None:
    _, suite_run, _ = run(tmp_path, ("b", FAIL))
    assert suite_run["solved_cases"] == 0
    assert suite_run["cost_per_solved_case_usd"] is None
    assert suite_run["wall_seconds_per_solved_case"] is None
