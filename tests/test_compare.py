"""`togi compare`: baseline selection, the key check, the join and the four lists."""

from __future__ import annotations

import json
from pathlib import Path

from tests.runs import compare, compare_project, fixture_run
from togi import compare_runs, load_config
from togi.records import Comparison, ComparisonRefusal


def test_given_a_case_that_passed_every_baseline_trial_and_not_every_candidate_trial_when_compared_then_it_is_a_suspected_regression_and_the_verdict_holds(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp", "b": "ppp"})
    fixture_run(store, "cand", {"a": "ppf", "b": "ppp"}, arm="candidate", minute=5)
    code, data = compare(cfg, "base", "cand")
    assert code == 3
    assert data["verdict"] == "hold-for-confirmation"
    assert data["promotable"] is False
    assert data["regressions"] == [
        {
            "case_id": "a",
            "baseline_passes": 3,
            "baseline_trials": 3,
            "candidate_passes": 2,
            "candidate_trials": 3,
            "status": "suspected",
            "confirmation": None,
        }
    ]
    assert [c["case_id"] for c in data["unchanged"]] == ["b"]
    assert data["key_diff"] == ["harness_commit"]
    assert store.read_suite_run("cand").state == "complete"
    stored = Comparison.model_validate_json(store.comparison_path("base__cand").read_text())
    assert stored.verdict == "hold-for-confirmation"


def test_given_a_pass_count_that_moved_without_meeting_either_rule_when_compared_then_it_is_changed_not_decisive_and_out_of_the_verdict(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppf", "b": "pff"})
    fixture_run(store, "cand", {"a": "fff", "b": "ppf"}, arm="candidate", minute=5)
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"], data["promotable"]) == (0, "keep", True)
    moved = {c["case_id"]: c for c in data["changed_not_decisive"]}
    assert (moved["a"]["baseline_passes"], moved["a"]["candidate_passes"]) == (2, 0)
    assert (moved["b"]["baseline_passes"], moved["b"]["candidate_passes"]) == (1, 2)
    assert data["regressions"] == data["improvements"] == []
    assert store.read_suite_run("cand").state == "kept"


def test_given_a_case_that_now_passes_every_trial_when_compared_then_it_is_a_suspected_improvement_and_the_verdict_keeps(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "pfp"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5)
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"]) == (0, "keep")
    assert [(c["case_id"], c["status"]) for c in data["improvements"]] == [("a", "suspected")]


def test_given_several_baselines_when_latest_is_compared_then_the_most_recent_kept_one_with_the_same_suite_case_set_trials_and_key_is_selected(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    previous = {"harness_commit": "c" * 40}
    fixture_run(store, "old", {"a": "ppp"}, minute=0)
    fixture_run(
        store, "kept", {"a": "ppp"}, arm="candidate", state="kept", minute=1, key_overrides=previous
    )
    fixture_run(store, "five-trials", {"a": "ppppp"}, minute=3)
    fixture_run(store, "other-effort", {"a": "ppp"}, minute=3, key_overrides={"effort": "high"})
    fixture_run(store, "other-cases", {"a": "ppp"}, minute=3, case_set="c" * 64)
    fixture_run(store, "sealed", {"a": "ppp"}, minute=3, split="sealed")
    fixture_run(store, "broken", {"a": "ppp"}, minute=3, state="invalid")
    fixture_run(
        store, "reverted", {"a": "ppp"}, arm="candidate", state="reverted", minute=3,
        key_overrides=previous,
    )  # fmt: skip
    fixture_run(store, "confirming", {"a": "ppp"}, minute=3, purpose="confirmation")
    fixture_run(store, "after", {"a": "ppp"}, minute=20)
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=10)
    code, data = compare(cfg, "latest", "cand")
    assert code == 0, data
    assert data["baseline_run_id"] == "kept"
    assert data["comparison_id"] == "kept__cand"
    assert data["unchanged"][0]["baseline_trials"] == 3


def test_given_a_named_baseline_that_is_not_the_most_recent_kept_one_when_compared_then_refused_naming_the_newer_one(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "old", {"a": "ppp"}, minute=0)
    fixture_run(store, "new", {"a": "ppp"}, minute=1)
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5)
    code, data = compare(cfg, "old", "cand")
    assert code == 2
    assert "new is a more recent kept baseline than old" in data["error"]
    assert not store.comparison_path("old__cand").exists()


def test_given_runs_that_differ_outside_their_candidate_dimension_when_compared_then_refused_naming_each_difference(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp", "b": "ppp"})
    fixture_run(
        store,
        "cand",
        {"a": "ppp", "b": "ppp"},
        arm="candidate",
        minute=5,
        key_overrides={"agent_model": "model-2"},
        case_keys={"b": {"effort": "high"}},
    )
    code, data = compare(cfg, "base", "cand")
    assert code == 2
    assert "agent_model differs outside the candidate dimension" in data["error"]
    assert "'model-2'" in data["error"] and "case(s) a, b" in data["error"]
    assert "effort differs outside the candidate dimension" in data["error"]
    assert len(data["differences"]) == 2
    assert not store.comparison_path("base__cand").exists()
    refusal = ComparisonRefusal.model_validate_json(store.refusal_path("base__cand").read_text())
    assert refusal.exit_code == 2 and len(refusal.differences) == 2


def test_given_runs_of_different_shape_when_compared_then_refused_naming_suite_trials_and_cases(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp", "b": "ppp"})
    fixture_run(store, "cand", {"a": "pppp", "c": "pppp"}, arm="candidate", minute=5, suite="s2")
    code, data = compare(cfg, "base", "cand")
    assert code == 2
    text = "\n".join(data["differences"])
    assert "suite: baseline 's', candidate 's2'" in text
    assert "trial_count: baseline 3, candidate 4" in text
    assert "case(s) only in the baseline: b" in text
    assert "case(s) only in the candidate: c" in text


def test_given_runs_that_do_not_differ_in_their_candidate_dimension_when_compared_then_refused(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(
        store,
        "cand",
        {"a": "ppp"},
        arm="candidate",
        minute=5,
        key_overrides={"harness_commit": "a" * 40},
    )
    code, data = compare(cfg, "base", "cand")
    assert code == 2
    assert "do not differ in their candidate dimension 'harness_commit'" in data["error"]


def test_given_a_duplicated_or_missing_trial_when_compared_then_refused_naming_the_membership(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp", "b": "ppp"}, extra_trials=[("a", 2, "fail")])
    fixture_run(store, "cand", {"a": "ppp", "b": "pp"}, arm="candidate", minute=5, trial_count=3)
    code, data = compare(cfg, "base", "cand")
    assert code == 2
    assert "candidate b: trial(s) [3] missing" in data["error"]

    fixture_run(store, "cand2", {"a": "ppp", "b": "ppp"}, arm="candidate", minute=5)
    code, data = compare(cfg, "base", "cand2")
    assert code == 2
    assert "baseline a: trial(s) [2] recorded more than once" in data["error"]


def test_given_a_running_or_invalid_run_when_compared_then_refused(tmp_path: Path) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5, state="invalid")
    code, data = compare(cfg, "base", "cand")
    assert code == 2
    assert "candidate run cand is invalid" in data["error"]


def test_given_a_kept_comparison_when_the_pair_later_refuses_then_no_keep_verdict_remains(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5)
    assert compare(cfg, "base", "cand")[0] == 0
    assert store.read_suite_run("cand").state == "kept"

    path = store.records_path("cand")
    path.write_text(path.read_text().replace('"outcome":"pass"', '"outcome":"fail"', 1))
    code, data = compare(cfg, "base", "cand")
    assert code == 2
    assert "payload digest changed" in data["error"]
    assert not store.comparison_path("base__cand").exists()
    assert store.read_suite_run("cand").state == "complete"
    superseded = store.comparison_path("base__cand").with_name("base__cand.superseded.json")
    assert json.loads(superseded.read_text())["verdict"] == "keep"


def test_given_a_candidate_kept_against_latest_when_its_chain_breaks_and_latest_is_compared_again_then_the_keep_is_withdrawn(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5)
    assert compare(cfg, "latest", "cand")[0] == 0
    assert store.read_suite_run("cand").state == "kept"

    path = store.records_path("cand")
    path.write_text(path.read_text().replace('"outcome":"pass"', '"outcome":"fail"', 1))
    code, data = compare(cfg, "latest", "cand")
    assert code == 2
    assert "payload digest changed" in data["error"]
    run = store.read_suite_run("cand")
    assert (run.state, run.comparison_id) == ("complete", None)
    assert not store.comparison_path("base__cand").exists()
    superseded = store.comparison_path("base__cand").with_name("base__cand.superseded.json")
    assert json.loads(superseded.read_text())["verdict"] == "keep"
    refusal = json.loads(store.refusal_path("base__cand").read_text())
    assert "payload digest changed" in refusal["error"]


def test_given_the_same_case_missing_from_both_arms_when_compared_then_refused_naming_it(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp"}, case_ids=["a", "b"])
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5, case_ids=["a", "b"])
    code, data = compare(cfg, "base", "cand")
    assert code == 2
    assert "candidate b: no records for a case the run was launched over" in data["error"]
    assert data["differences"] == ["candidate b: no records for a case the run was launched over"]
    assert not store.comparison_path("base__cand").exists()


def test_given_the_python_api_when_compare_runs_is_called_then_it_returns_the_comparison_the_store_holds(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "fff"}, arm="candidate", minute=5)
    cmp = compare_runs(load_config(cfg), "latest", "cand")
    assert cmp.verdict == "hold-for-confirmation"
    assert cmp == Comparison.model_validate_json(store.comparison_path("base__cand").read_text())
