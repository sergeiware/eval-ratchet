"""The model-judge protocol (design T-3.3), through `togi run` and the Python API.

The judge is tests/fakes/judge.py behind the engine's own call path: every call is reserved on
the round's ledger and settled from the cost the fake reports. No call leaves the machine.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, cli_json
from tests.judging import CALL_USD, POINTWISE, JudgedProject
from togi import load_config, run_suite
from togi.budget import Ledger


def ledger_entries(project: JudgedProject, run_id: str) -> list[tuple[str, float]]:
    cfg = load_config(project.cfg)
    ledger = Ledger(project.store.ledger_path(run_id), cfg.budget, run_id).read()
    return [(e.state, e.reserved_usd) for e in ledger.entries]


@needs_bwrap
def test_given_a_pairwise_judge_when_a_trial_is_graded_then_it_runs_both_orders_with_authorship_hidden(
    tmp_path: Path,
) -> None:
    project = JudgedProject(tmp_path, "--prefer", "GOOD-1")
    code, data = project.run()
    assert code == 0, data
    run_id = data["run"]["run_id"]
    first, second, counted = project.judge_results(run_id)
    assert [first["presentation_order"], second["presentation_order"]] == [1, 2]
    assert first["pair_id"] == second["pair_id"] == counted["pair_id"]
    assert counted["presentation_order"] is None
    assert (first["passed"], second["passed"], counted["passed"]) == (True, True, True)
    assert first["item_sha256"] != second["item_sha256"]
    prompts = project.prompts()
    assert len(prompts) == 2
    shown = [p.split("Response 1:")[1].split("Response 2:") for p in prompts]
    assert "reply names GOOD-1" in shown[0][0] and "names nothing" in shown[0][1]
    assert "names nothing" in shown[1][0] and "reply names GOOD-1" in shown[1][1]
    for prompt in prompts:
        for hidden in ("writer-7", "claude", "agent", "baseline", "candidate", run_id):
            assert hidden not in prompt
    (record,) = project.store.read_records(run_id)
    assert record.comparability_key.judge_id == counted["judge_id"]
    assert ledger_entries(project, run_id) == [("settled", CALL_USD), ("settled", CALL_USD)]


@needs_bwrap
def test_given_orders_that_disagree_when_graded_then_the_result_is_indeterminate_advisory_and_not_retried(
    tmp_path: Path,
) -> None:
    project = JudgedProject(tmp_path, "--verdict", "first")
    run = run_suite(load_config(project.cfg), suite="s")
    first, second, counted = project.judge_results(run.run_id)
    assert (first["passed"], second["passed"]) == (True, False)
    assert counted["passed"] is None
    assert counted["blocking"] is False
    assert "indeterminate" in counted["detail"]
    assert len(project.prompts()) == 2
    (record,) = project.store.read_records(run.run_id)
    assert record.outcome == "pass"


@needs_bwrap
def test_given_agreeing_orders_when_no_policy_is_approved_then_their_verdict_stands_and_stays_advisory(
    tmp_path: Path,
) -> None:
    project = JudgedProject(tmp_path, "--prefer", "names nothing")
    code, data = project.run()
    assert code == 0, data
    *_, counted = project.judge_results(data["run"]["run_id"])
    assert counted["passed"] is False
    assert counted["blocking"] is False
    assert "policy_ref is empty" in counted["detail"]


@pytest.mark.parametrize(
    ("family", "author"),
    [("claude", "claude"), ("gpt", "codex"), ("openai", "gpt-5"), ("acme", "claude")],
    ids=["same-name", "alias", "versioned-alias", "unknown-judge-family"],
)
@needs_bwrap
def test_given_a_judge_of_the_authors_family_when_it_grades_then_the_verdict_is_marked_same_family_and_advisory(
    tmp_path: Path, family: str, author: str
) -> None:
    project = JudgedProject(tmp_path, "--prefer", "GOOD-1", family=family, author_family=author)
    code, data = project.run()
    assert code == 0, data
    results = project.judge_results(data["run"]["run_id"])
    assert all(r["same_family"] is True for r in results)
    assert results[-1]["blocking"] is False
    assert "same-family" in results[-1]["detail"]


@needs_bwrap
def test_given_a_judge_of_another_family_when_it_grades_then_the_verdict_is_not_marked_same_family(
    tmp_path: Path,
) -> None:
    project = JudgedProject(tmp_path, "--prefer", "GOOD-1", spec=POINTWISE)
    code, data = project.run()
    assert code == 0, data
    (result,) = project.judge_results(data["run"]["run_id"])
    assert (result["passed"], result["same_family"], result["judge_family"]) == (
        True,
        False,
        "codex",
    )
    assert result["pair_id"] is None and result["item_sha256"]
    assert len(project.prompts()) == 1


@needs_bwrap
def test_given_a_family_added_by_config_aliases_when_it_judges_another_family_then_it_is_not_same_family(
    tmp_path: Path,
) -> None:
    extra = '[families]\naliases = { acme = ["acme-lm"] }\n'
    project = JudgedProject(
        tmp_path, "--prefer", "GOOD-1", spec=POINTWISE, family="acme-lm", extra=extra
    )
    code, data = project.run()
    assert code == 0, data
    (result,) = project.judge_results(data["run"]["run_id"])
    assert result["same_family"] is False


def test_given_an_alias_naming_two_families_when_the_config_loads_then_it_is_refused(
    tmp_path: Path,
) -> None:
    extra = '[families]\naliases = { acme = ["gpt"] }\n'
    project = JudgedProject(tmp_path, extra=extra)
    code, data = cli_json("validate", "--config", str(project.cfg))
    assert code == 2
    assert "family alias 'gpt' names both openai and acme" in data["error"]


@needs_bwrap
def test_given_a_judge_call_past_the_hard_limit_when_graded_then_the_round_is_refused_before_the_call(
    tmp_path: Path,
) -> None:
    project = JudgedProject(tmp_path, "--prefer", "GOOD-1", hard=CALL_USD / 2)
    code, data = project.run()
    assert code == 2
    assert "hard limit" in data["error"]
    assert project.prompts() == []
    (run_id,) = project.store.run_ids()
    assert project.store.read_suite_run(run_id).state == "invalid"
    assert [state for state, _ in ledger_entries(project, run_id)] == ["refused"]


@needs_bwrap
def test_given_a_judge_that_reports_no_cost_when_graded_then_the_round_fails_on_unresolved_usage(
    tmp_path: Path,
) -> None:
    project = JudgedProject(tmp_path, "--verdict", "pass", "--no-cost", spec=POINTWISE)
    code, data = project.run()
    assert code == 2
    assert "unresolved" in data["error"]
    (run_id,) = project.store.run_ids()
    assert project.store.read_suite_run(run_id).state == "invalid"


def test_given_a_case_naming_an_unknown_judge_or_an_engine_anchor_set_for_judges_when_validated_then_each_is_named(
    tmp_path: Path,
) -> None:
    project = JudgedProject(tmp_path, spec='{ judge = "nobody", criterion = "x" }')
    anchors = project.root / "evals" / ".anchors" / "llm"
    anchors.mkdir(parents=True)
    (anchors / "one.toml").write_text('schema_version = 1\nanchor_id = "one"\nexpected = true\n')
    result = cli("validate", "--config", str(project.cfg))
    assert result.exit_code == 2
    assert "grader 'llm' names 'nobody', which is not under [judges.models]" in result.stderr
    assert "a model judge is anchored by the anchor items of its label set" in result.stderr


def test_given_a_judge_whose_model_has_no_price_when_a_round_starts_then_it_is_refused_before_any_trial(
    tmp_path: Path,
) -> None:
    project = JudgedProject(tmp_path, "--verdict", "pass", price_model="j-2")
    code, data = project.run()
    assert code == 2
    assert "pricing is unknown for model 'j-1'" in data["error"]
    assert project.store.run_ids() == []
    assert project.prompts() == []
