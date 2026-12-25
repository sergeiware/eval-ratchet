"""Design D-16: a negative-control suite every candidate round also runs, whose regressions count
like any other, and a leave-one-out ablation after a keep that names dead clauses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli
from tests.runs import Project, compare, compare_project, fixture_run, pair_key
from togi.records import Comparison, PromotionRefused, require_promotable

CONTROL = '\n[[suites]]\nname = "ctl"\ntrials = 2\n'
CASES = {("s", "guard"): "check.sh", ("ctl", "unrelated"): "other.sh"}


def control_project(tmp_path: Path) -> Project:
    return Project(tmp_path, extra=CONTROL, cases=CASES, suite_extra='negative_control = "ctl"')


@needs_bwrap
def test_given_a_suite_with_a_negative_control_when_a_candidate_round_runs_then_the_control_suite_runs_on_the_same_commit(
    tmp_path: Path,
) -> None:
    p = control_project(tmp_path)
    p.run("baseline", p.base, suite="ctl", trials=2)
    p.run("baseline", p.base)
    head = p.commit("exit 0\n# reworded\n")
    cand = p.run("candidate", head)
    control_id = p.store.read_suite_run(cand).negative_control_run_id
    control = p.store.read_suite_run(control_id)
    assert (control.suite, control.arm, control.trial_count, control.state) == (
        "ctl",
        "candidate",
        2,
        "complete",
    )
    assert {r.comparability_key.harness_commit for r in p.store.read_records(control_id)} == {head}


@needs_bwrap
def test_given_a_regression_on_the_negative_control_when_compared_then_it_holds_then_reverts_the_candidate(
    tmp_path: Path,
) -> None:
    p = control_project(tmp_path)
    p.run("baseline", p.base, suite="ctl", trials=2)
    base = p.run("baseline", p.base)
    cand = p.run("candidate", p.commit("exit 1\n", name="other.sh"))

    code, data = compare(p.cfg, base, cand)
    assert (code, data["verdict"]) == (3, "hold-for-confirmation")
    assert data["regressions"] == []
    assert data["negative_control"]["verdict"] == "hold-for-confirmation"

    code, data = compare(p.cfg, base, cand, "--confirm")
    assert (code, data["verdict"], data["promotable"]) == (4, "revert", False)
    control = data["negative_control"]
    assert (control["suite"], control["verdict"]) == ("ctl", "revert")
    assert p.store.read_suite_run(cand).state == "reverted"


def test_given_a_suite_naming_a_negative_control_when_the_candidate_has_no_control_run_then_compare_refuses(
    tmp_path: Path,
) -> None:
    extra = CONTROL
    cfg, store = compare_project(tmp_path, extra=extra)
    text = cfg.read_text().replace('name = "s"\n', 'name = "s"\nnegative_control = "ctl"\n', 1)
    cfg.write_text(text)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5)
    code, data = compare(cfg, "base", "cand")
    assert code == 2
    assert "has no control run" in data["error"]
    assert store.read_suite_run("cand").state == "complete"


def ablation_project(
    tmp_path: Path, control: bool = False
) -> tuple[Project, str, str, dict[str, str]]:
    """A candidate with two clauses: one fixes case `b`, the other only adds a comment to `a`.

    Returns the project, the baseline and candidate run ids, and the commits by name; with
    `control`, suite `ctl` is the negative control and has its own baseline."""
    cases = {("s", "a"): "a.sh", ("s", "b"): "b.sh"}
    if control:
        cases[("ctl", "unrelated")] = "other.sh"
        p = Project(tmp_path, extra=CONTROL, cases=cases, suite_extra='negative_control = "ctl"')
    else:
        p = Project(tmp_path, cases=cases)
    commits = {"base": p.commit("exit 1\n", name="b.sh")}
    commits["without_fix"] = p.commit("exit 0\n# note\n", name="a.sh")
    commits["candidate"] = p.commit("exit 0\n", name="b.sh")
    commits["without_note"] = p.commit("exit 0\n", name="a.sh")
    clauses = (
        f'\n[ablation]\nclauses = [{{ id = "fix-b", without = "{commits["without_fix"]}" }}, '
        f'{{ id = "note", without = "{commits["without_note"]}" }}]\n'
    )
    with p.cfg.open("a", encoding="utf-8") as fh:
        fh.write(clauses)
    if control:
        p.run("baseline", commits["base"], suite="ctl", trials=2)
    base = p.run("baseline", commits["base"], trials=2)
    return p, base, p.run("candidate", commits["candidate"], trials=2), commits


def name_reduced(p: Project, value: str) -> None:
    with p.cfg.open("a", encoding="utf-8") as fh:
        fh.write(f'reduced = "{value}"\n')  # [ablation] is the config's last table


@needs_bwrap
def test_given_a_kept_candidate_with_two_clauses_when_compared_with_confirm_then_a_leave_one_out_run_per_clause_names_the_dead_one(
    tmp_path: Path,
) -> None:
    p, base, cand, _ = ablation_project(tmp_path)
    code, data = compare(p.cfg, base, cand)
    assert (code, data["verdict"], data["promotable"]) == (3, "keep-provisional", False)
    assert [(e["clause_id"], e["run_id"]) for e in data["ablation"]] == [
        ("fix-b", None),
        ("note", None),
    ]

    code, data = compare(p.cfg, base, cand, "--confirm")
    assert (code, data["verdict"]) == (3, "keep-provisional")
    entries = {e["clause_id"]: e for e in data["ablation"]}
    assert (entries["fix-b"]["verdict_changed"], entries["fix-b"]["changed_case_ids"]) == (
        True,
        ["b"],
    )
    assert (entries["note"]["verdict_changed"], entries["note"]["changed_case_ids"]) == (False, [])
    runs = [p.store.read_suite_run(e["run_id"]) for e in data["ablation"]]
    assert [(r.purpose, r.ablation_clause, r.trial_count) for r in runs] == [
        ("ablation", "fix-b", 2),
        ("ablation", "note", 2),
    ]

    _, again = compare(p.cfg, base, cand)
    assert again["ablation"] == data["ablation"]


@needs_bwrap
def test_given_a_keep_with_a_dead_clause_and_no_reduced_candidate_when_confirmed_then_it_is_provisional_never_promotable_and_the_report_names_what_is_missing(
    tmp_path: Path,
) -> None:
    p, base, cand, _ = ablation_project(tmp_path)
    code, data = compare(p.cfg, base, cand, "--confirm")
    assert (code, data["verdict"], data["promotable"]) == (3, "keep-provisional", False)
    assert data["reduction"] == {
        "dead_clause_ids": ["note"],
        "value": None,
        "run_id": None,
        "comparison_id": None,
        "verdict": None,
    }
    assert p.store.read_suite_run(cand).state == "complete"
    stored = Comparison.model_validate_json(p.store.comparison_path(f"{base}__{cand}").read_text())
    with pytest.raises(PromotionRefused, match="keep-provisional"):
        require_promotable(stored)
    _, later = compare(p.cfg, "latest", p.run("candidate", p.commit("exit 0\n# x\n"), trials=2))
    assert later["baseline_run_id"] == base

    text = cli("report", "--compare", f"{base}__{cand}", "--format", "markdown", "--config", str(p.cfg)).stdout  # fmt: skip
    assert "Promotable: no." in text
    assert "Dead clauses: `note`." in text
    assert "`[ablation] reduced` names no candidate without the dead clauses" in text


@needs_bwrap
def test_given_a_named_reduced_candidate_when_it_keeps_against_the_same_baseline_and_negative_control_then_the_keep_is_final(
    tmp_path: Path,
) -> None:
    p, base, cand, commits = ablation_project(tmp_path, control=True)
    name_reduced(p, commits["without_note"])
    code, data = compare(p.cfg, base, cand, "--confirm")
    assert (code, data["verdict"], data["promotable"]) == (0, "keep", True)
    reduction = data["reduction"]
    assert (reduction["dead_clause_ids"], reduction["verdict"]) == (["note"], "keep")
    reduced = p.store.read_suite_run(reduction["run_id"])
    assert (reduced.reduction_of, reduced.purpose, reduced.arm) == (
        data["arms_key"],
        "round",
        "candidate",
    )
    assert {r.comparability_key.harness_commit for r in p.store.read_records(reduced.run_id)} == {
        commits["without_note"]
    }
    assert reduction["comparison_id"] == f"{base}__{reduced.run_id}"
    reduced_cmp = Comparison.model_validate_json(
        p.store.comparison_path(reduction["comparison_id"]).read_text()
    )
    assert reduced_cmp.negative_control is not None
    assert reduced_cmp.ablation is None
    assert p.store.read_suite_run(cand).state == "kept"
    require_promotable(Comparison.model_validate(data))

    _, again = compare(p.cfg, base, cand)
    assert (again["verdict"], again["reduction"]) == ("keep", reduction)


@needs_bwrap
def test_given_a_reduced_candidate_that_regresses_when_confirmed_then_the_keep_stays_provisional(
    tmp_path: Path,
) -> None:
    p, base, cand, _ = ablation_project(tmp_path)
    name_reduced(p, p.commit("exit 1\n", name="a.sh"))
    code, data = compare(p.cfg, base, cand, "--confirm")
    assert (code, data["verdict"], data["promotable"]) == (3, "keep-provisional", False)
    assert data["reduction"]["verdict"] == "revert"
    assert p.store.read_suite_run(cand).state == "complete"
    entries = {e["clause_id"]: e for e in data["ablation"]}
    assert entries["note"]["refuted_by"] == data["reduction"]["comparison_id"]
    assert entries["fix-b"]["refuted_by"] is None

    text = cli("report", "--compare", f"{base}__{cand}", "--format", "markdown", "--config", str(p.cfg)).stdout  # fmt: skip
    assert "not dead: the reduced candidate regressed" in text
    assert "so `note` are not dead" in text


@needs_bwrap
def test_given_a_pinned_reduced_candidate_when_the_config_names_another_then_it_is_refused_and_nothing_launches(
    tmp_path: Path,
) -> None:
    p, base, cand, commits = ablation_project(tmp_path)
    name_reduced(p, commits["without_note"])
    assert compare(p.cfg, base, cand, "--confirm")[1]["verdict"] == "keep"
    text = p.cfg.read_text()
    pinned, other = (f'reduced = "{commits[n]}"' for n in ("without_note", "without_fix"))
    p.cfg.write_text(text.replace(pinned, other))
    before = set(p.store.run_ids())

    code, data = compare(p.cfg, base, cand, "--confirm")
    assert (code, data["verdict"], data["promotable"]) == (3, "keep-provisional", False)
    assert any("was pinned when the reduction first ran" in r for r in data["refusals"])
    assert set(p.store.run_ids()) == before


@needs_bwrap
def test_given_a_reduced_candidate_that_is_the_candidate_itself_when_confirmed_then_it_is_refused_and_nothing_launches(
    tmp_path: Path,
) -> None:
    p, base, cand, commits = ablation_project(tmp_path)
    assert compare(p.cfg, base, cand, "--confirm")[1]["verdict"] == "keep-provisional"
    name_reduced(p, commits["candidate"])
    before = set(p.store.run_ids())

    code, data = compare(p.cfg, base, cand, "--confirm")
    assert (code, data["verdict"]) == (3, "keep-provisional")
    assert any("is the candidate itself" in r for r in data["refusals"])
    assert set(p.store.run_ids()) == before
    assert not p.store.reduction_path(data["arms_key"]).exists()


def test_given_a_clause_with_no_ablation_run_when_the_others_change_verdicts_then_the_keep_stays_provisional(
    tmp_path: Path,
) -> None:
    extra = '\n[ablation]\nclauses = [{ id = "x", without = "x" }, { id = "y", without = "y" }]\n'
    cfg, store = compare_project(tmp_path, extra=extra)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5)
    abl = {"purpose": "ablation", "arms_key": pair_key(store, "base", "cand")}
    fixture_run(store, "x-run", {"a": "fff"}, minute=10, ablation_clause="x", **abl)

    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"], data["promotable"]) == (3, "keep-provisional", False)
    assert data["reduction"] is None
    text = cli("report", "--compare", "base__cand", "--format", "markdown", "--config", str(cfg)).stdout  # fmt: skip
    assert "clause(s) `y` have no leave-one-out result yet" in text

    fixture_run(store, "y-run", {"a": "fff"}, minute=20, ablation_clause="y", **abl)
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"], data["promotable"]) == (0, "keep", True)


def test_given_fewer_than_two_clauses_or_a_held_verdict_when_compared_then_no_ablation_applies(
    tmp_path: Path,
) -> None:
    extra = '\n[ablation]\nclauses = [{ id = "only", without = "x" }]\n'
    cfg, store = compare_project(tmp_path, extra=extra)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5)
    assert compare(cfg, "base", "cand")[1]["ablation"] is None

    extra = '\n[ablation]\nclauses = [{ id = "x", without = "x" }, { id = "y", without = "y" }]\n'
    cfg, store = compare_project(tmp_path / "held", extra=extra)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppf"}, arm="candidate", minute=5)
    assert compare(cfg, "base", "cand")[1]["ablation"] is None


@needs_bwrap
def test_given_ablation_clauses_and_a_negative_control_when_a_keep_is_confirmed_then_only_the_candidate_suite_is_ablated(
    tmp_path: Path,
) -> None:
    p = control_project(tmp_path)
    p.run("baseline", p.base, suite="ctl", trials=2)
    base = p.run("baseline", p.base)
    cand = p.run("candidate", p.commit("exit 0\n# reworded\n"))
    clauses = (
        f'\n[ablation]\nclauses = [{{ id = "one", without = "{p.base}" }}, '
        f'{{ id = "two", without = "{p.base}" }}]\n'
    )
    with p.cfg.open("a", encoding="utf-8") as fh:
        fh.write(clauses)

    compare(p.cfg, base, cand, "--confirm")
    runs = [p.store.read_suite_run(r) for r in p.store.run_ids()]
    assert {r.suite for r in runs if r.purpose == "ablation"} == {"s"}
    control_cid = compare(p.cfg, base, cand)[1]["negative_control"]["comparison_id"]
    control = json.loads(p.store.comparison_path(control_cid).read_text(encoding="utf-8"))
    assert control["ablation"] is None


def test_given_two_complete_ablation_runs_of_one_clause_when_compared_then_the_first_decides_and_a_rerun_cannot_revive_a_dead_clause(
    tmp_path: Path,
) -> None:
    extra = '\n[ablation]\nclauses = [{ id = "x", without = "x" }, { id = "y", without = "y" }]\n'
    cfg, store = compare_project(tmp_path, extra=extra)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5)
    abl = {"purpose": "ablation", "arms_key": pair_key(store, "base", "cand")}
    fixture_run(store, "x-first", {"a": "ppp"}, minute=10, ablation_clause="x", **abl)
    fixture_run(store, "x-rerun", {"a": "fff"}, minute=20, ablation_clause="x", **abl)
    fixture_run(store, "y-run", {"a": "fff"}, minute=10, ablation_clause="y", **abl)
    code, data = compare(cfg, "base", "cand")
    entries = {e["clause_id"]: e for e in data["ablation"]}
    assert (entries["x"]["run_id"], entries["x"]["verdict_changed"]) == ("x-first", False)
    assert (code, data["verdict"]) == (3, "keep-provisional")
