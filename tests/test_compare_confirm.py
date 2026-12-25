"""Keep or revert with confirmation: a suspected regression holds, a fresh run of both arms
decides it, and the confirmation rule is the one-sided Clopper-Pearson bounds comparison."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli
from tests.runs import Project, compare, compare_project, fixture_run, pair_key
from togi import compare_runs, load_config
from togi.compare import improvement_confirmed, regression_confirmed
from togi.errors import ConfirmationCapReached
from togi.records import Comparison, PromotionRefused, require_promotable
from togi.store import Store


@needs_bwrap
def test_given_a_seeded_regression_when_compared_then_it_holds_and_the_confirmation_run_reverts_it(
    tmp_path: Path,
) -> None:
    extra = '\n[admission]\ncommand = ["bash", "-c", "echo load-ok"]\n'
    p = Project(tmp_path, extra=extra)
    base = p.run("baseline", p.base)
    cand = p.run("candidate", p.commit("exit 1\n"))

    code, held = compare(p.cfg, base, cand)
    assert (code, held["verdict"], held["promotable"]) == (3, "hold-for-confirmation", False)
    assert [(c["case_id"], c["status"]) for c in held["regressions"]] == [("guard", "suspected")]
    assert p.store.read_suite_run(cand).state == "complete"

    code, data = compare(p.cfg, base, cand, "--confirm")
    assert (code, data["verdict"], data["promotable"]) == (4, "revert", False)
    (reg,) = data["regressions"]
    assert reg["status"] == "confirmed"
    assert reg["confirmation"] == {
        "baseline_passes": 10,
        "baseline_trials": 10,
        "candidate_passes": 0,
        "candidate_trials": 10,
    }
    assert p.store.read_suite_run(cand).state == "reverted"

    b_conf, c_conf = data["confirmation_run_ids"]
    runs = [p.store.read_suite_run(r) for r in (b_conf, c_conf)]
    assert [(r.arm, r.purpose, r.comparison_id) for r in runs] == [
        ("baseline", "confirmation", f"{base}__{cand}"),
        ("candidate", "confirmation", f"{base}__{cand}"),
    ]
    assert runs[0].case_set_sha256 == p.store.read_suite_run(base).case_set_sha256
    records = sorted(
        p.store.read_records(b_conf) + p.store.read_records(c_conf), key=lambda r: r.started_at
    )
    assert [r.arm for r in records] == ["baseline", "candidate"] * 10
    assert all(r.admission is not None and r.admission.output == "load-ok\n" for r in records)

    # Without --confirm the stored confirmation still decides; nothing new is launched.
    code, again = compare(p.cfg, "latest", cand)
    assert (code, again["verdict"]) == (4, "revert")
    assert again["confirmation_run_ids"] == data["confirmation_run_ids"]


@needs_bwrap
def test_given_a_flaky_suspected_regression_when_the_confirmation_run_clears_it_then_it_is_changed_not_decisive_and_the_verdict_keeps(
    tmp_path: Path,
) -> None:
    p = Project(tmp_path)
    base = p.run("baseline", p.base)
    cand = p.run("candidate", p.fail_first_call())
    assert compare(p.cfg, base, cand)[1]["verdict"] == "hold-for-confirmation"

    code, data = compare(p.cfg, base, cand, "--confirm")
    assert (code, data["verdict"], data["promotable"]) == (0, "keep", True)
    assert data["regressions"] == []
    (moved,) = data["changed_not_decisive"]
    assert (moved["baseline_passes"], moved["candidate_passes"]) == (3, 2)
    assert moved["status"] == "not-confirmed"
    assert moved["confirmation"]["candidate_passes"] == 10
    assert p.store.read_suite_run(cand).state == "kept"


@needs_bwrap
def test_given_a_config_that_no_longer_reproduces_an_arm_when_confirm_is_asked_then_nothing_launches_and_the_verdict_stays_held(
    tmp_path: Path,
) -> None:
    p = Project(tmp_path)
    base = p.run("baseline", p.base)
    cand = p.run("candidate", p.commit("exit 1\n"))
    text = p.cfg.read_text(encoding="utf-8")
    p.cfg.write_text(text.replace("[runners.command]\n", "[runners.command]\ntimeout_s = 99\n"))
    before = set(p.store.run_ids())

    code, data = compare(p.cfg, base, cand, "--confirm")
    assert code == 2
    assert "confirmation run was refused" in data["error"]
    assert "differs in resource_limits" in data["error"]
    assert data["verdict"] == "hold-for-confirmation"
    assert set(p.store.run_ids()) == before
    stored = Comparison.model_validate_json(p.store.comparison_path(f"{base}__{cand}").read_text())
    assert stored.verdict == "hold-for-confirmation"
    assert "resource_limits" in stored.refusals[0]


@pytest.mark.parametrize(
    ("candidate_passes", "verdict"),
    [(3, "revert"), (4, "keep")],
    ids=["7-of-10-failures-confirms", "6-of-10-failures-does-not"],
)
def test_given_a_confirmation_run_when_compared_then_a_regression_is_confirmed_only_when_the_candidate_lower_bound_exceeds_the_baseline_upper_bound(
    tmp_path: Path, candidate_passes: int, verdict: str
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "pff"}, arm="candidate", minute=5)
    conf = {"purpose": "confirmation", "arms_key": pair_key(store, "base", "cand")}
    fixture_run(store, "base-conf", {"a": "p" * 10}, minute=10, **conf)
    outcomes = "p" * candidate_passes + "f" * (10 - candidate_passes)
    fixture_run(store, "cand-conf", {"a": outcomes}, arm="candidate", minute=10, **conf)
    code, data = compare(cfg, "base", "cand")
    assert data["verdict"] == verdict
    assert data["confirmation_run_ids"] == ["base-conf", "cand-conf"]
    # One allowed attempt: each one-sided bound at 1 - 0.05 / 2, so 6 failures of 10 no longer
    # confirms against 0 of 10.
    assert data["confirmation_plan"]["bound_confidence"] == pytest.approx(0.975)
    assert code == {"revert": 4, "keep": 0}[verdict]


def test_given_two_confirmation_attempts_with_mismatched_completion_when_compared_then_only_one_attempts_pair_decides(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "pff"}, arm="candidate", minute=5)
    conf = {"purpose": "confirmation", "arms_key": pair_key(store, "base", "cand")}
    fixture_run(store, "b1", {"a": "p" * 10}, minute=10, confirmation_attempt="a1", **conf)
    fixture_run(store, "c1", {"a": "f" * 10}, arm="candidate", minute=10, confirmation_attempt="a1", **conf)  # fmt: skip
    fixture_run(store, "b2", {"a": "f" * 10}, minute=20, confirmation_attempt="a2", **conf)
    fixture_run(store, "c2", {"a": "f" * 10}, arm="candidate", minute=20, state="invalid", confirmation_attempt="a2", **conf)  # fmt: skip
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"]) == (4, "revert")
    assert data["confirmation_run_ids"] == ["b1", "c1"]


def test_given_the_confirmation_rule_when_evaluated_then_improvements_are_confirmed_symmetrically() -> (
    None
):
    assert regression_confirmed(0, 10, 6, 10, 0.95)
    assert not regression_confirmed(0, 10, 5, 10, 0.95)
    assert improvement_confirmed(6, 10, 0, 10, 0.95)
    assert not improvement_confirmed(5, 10, 0, 10, 0.95)


def test_given_a_confirmed_improvement_when_compared_then_it_stays_an_improvement_and_is_marked_confirmed(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "fff"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5)
    conf = {"purpose": "confirmation", "arms_key": pair_key(store, "base", "cand")}
    fixture_run(store, "base-conf", {"a": "f" * 10}, minute=10, **conf)
    fixture_run(store, "cand-conf", {"a": "p" * 10}, arm="candidate", minute=10, **conf)
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"]) == (0, "keep")
    assert [(c["case_id"], c["status"]) for c in data["improvements"]] == [("a", "confirmed")]


def test_given_a_confirmation_run_that_does_not_reproduce_its_arm_when_compared_then_refused(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "pff"}, arm="candidate", minute=5)
    conf = {"purpose": "confirmation", "arms_key": pair_key(store, "base", "cand")}
    fixture_run(store, "base-conf", {"a": "p" * 10}, minute=10, **conf)
    fixture_run(
        store, "cand-conf", {"a": "f" * 10}, arm="candidate", minute=10,
        key_overrides={"effort": "high"}, **conf,
    )  # fmt: skip
    code, data = compare(cfg, "base", "cand")
    assert code == 2
    assert "cand-conf does not reproduce its arm" in data["error"]
    assert not store.comparison_path("base__cand").exists()


def test_given_a_candidate_kept_on_development_and_confirmed_regressing_on_sealed_when_promotion_is_checked_then_it_is_refused(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "dev-base", {"a": "ppp"})
    fixture_run(store, "dev-cand", {"a": "ppp"}, arm="candidate", minute=5)
    fixture_run(store, "sealed-base", {"z": "ppp"}, split="sealed", suite="hidden")
    fixture_run(store, "sealed-cand", {"z": "fff"}, arm="candidate", minute=5, split="sealed", suite="hidden")  # fmt: skip
    conf = {"purpose": "confirmation", "arms_key": pair_key(store, "sealed-base", "sealed-cand")}
    fixture_run(store, "sb-conf", {"z": "p" * 10}, minute=10, split="sealed", suite="hidden", **conf)  # fmt: skip
    fixture_run(store, "sc-conf", {"z": "f" * 10}, arm="candidate", minute=10, split="sealed", suite="hidden", **conf)  # fmt: skip
    loaded = load_config(cfg)
    dev = compare_runs(loaded, "dev-base", "dev-cand")
    sealed = compare_runs(loaded, "sealed-base", "sealed-cand")
    assert (dev.verdict, dev.promotable) == ("keep", True)
    assert (sealed.verdict, sealed.split) == ("revert", "sealed")
    require_promotable(dev)
    with pytest.raises(PromotionRefused, match="on the sealed split"):
        require_promotable(dev, sealed)
    assert json.loads(store.comparison_path("dev-base__dev-cand").read_text())["promotable"]


def held(tmp_path: Path, extra: str = "") -> tuple[Path, Store]:
    cfg, store = compare_project(tmp_path, extra=extra)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "pff"}, arm="candidate", minute=5)
    return cfg, store


def attempt(store: Store, n: int, cand_failures: int, cand_state: str = "complete") -> None:
    a = f"attempt-{n}"
    conf = {"purpose": "confirmation", "arms_key": pair_key(store, "base", "cand")}
    outcomes = "p" * (10 - cand_failures) + "f" * cand_failures
    fixture_run(store, f"b{n}", {"a": "p" * 10}, minute=10 * n, confirmation_attempt=a, **conf)
    fixture_run(store, f"c{n}", {"a": outcomes}, arm="candidate", minute=10 * n, state=cand_state, confirmation_attempt=a, **conf)  # fmt: skip


def test_given_a_held_comparison_when_the_config_changes_then_its_confirmation_plan_stays_as_first_recorded(
    tmp_path: Path,
) -> None:
    cfg, _ = held(tmp_path)
    code, first = compare(cfg, "base", "cand")
    assert code == 3
    plan = first["confirmation_plan"]
    assert (plan["regression_case_ids"], plan["trials_per_arm"], plan["max_attempts"]) == (
        ["a"],
        10,
        1,
    )
    assert (plan["confidence"], plan["bound_confidence"]) == (0.95, pytest.approx(0.975))
    assert first["confirmation_attempts"] == []

    text = cfg.read_text().replace("[compare]\n", "")
    cfg.write_text(text + "\n[compare]\nconfirm_trials = 3\nmax_confirmation_attempts = 5\n")
    code, again = compare(cfg, "base", "cand")
    assert code == 3
    assert again["confirmation_plan"] == plan


def test_given_a_launched_attempt_that_did_not_complete_when_confirm_asks_for_another_past_the_cap_then_exit_2_names_the_cap_and_nothing_changes(
    tmp_path: Path,
) -> None:
    cfg, store = held(tmp_path)
    assert compare(cfg, "base", "cand")[0] == 3
    attempt(store, 1, cand_failures=10, cand_state="invalid")
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"], data["confirmation_attempts"]) == (
        3,
        "hold-for-confirmation",
        ["attempt-1"],
    )
    path = store.comparison_path("base__cand")
    before = (path.read_bytes(), sorted(store.run_ids()), store.read_suite_run("cand").state)

    code, data = compare(cfg, "base", "cand", "--confirm")
    assert code == 2
    assert "allows 1 attempt(s)" in data["error"]
    assert "max_confirmation_attempts" in data["error"]
    assert data["verdict"] == "hold-for-confirmation"
    assert (
        path.read_bytes(),
        sorted(store.run_ids()),
        store.read_suite_run("cand").state,
    ) == before
    assert not store.refusal_path("base__cand").exists()

    with pytest.raises(ConfirmationCapReached):
        compare_runs(load_config(cfg), "base", "cand", confirm=True)
    assert path.read_bytes() == before[0]


def test_given_two_allowed_attempts_when_the_first_does_not_confirm_then_the_case_stays_held_until_the_second_settles_it(
    tmp_path: Path,
) -> None:
    cfg, store = held(tmp_path, extra="\n[compare]\nmax_confirmation_attempts = 2\n")
    assert compare(cfg, "base", "cand")[0] == 3
    attempt(store, 1, cand_failures=3)
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"]) == (3, "hold-for-confirmation")
    (reg,) = data["regressions"]
    assert (reg["status"], reg["confirmation"]["candidate_passes"]) == ("suspected", 7)
    assert data["confirmation_plan"]["bound_confidence"] == pytest.approx(0.9875)

    attempt(store, 2, cand_failures=8)
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"]) == (4, "revert")
    assert data["regressions"][0]["status"] == "confirmed"
    assert data["regressions"][0]["confirmation"]["candidate_passes"] == 2
    assert data["confirmation_attempts"] == ["attempt-1", "attempt-2"]
    assert data["confirmation_run_ids"] == ["b1", "c1", "b2", "c2"]


def test_given_every_allowed_attempt_completed_without_confirming_when_compared_then_the_case_clears_and_an_attempt_past_the_cap_is_ignored(
    tmp_path: Path,
) -> None:
    cfg, store = held(tmp_path, extra="\n[compare]\nmax_confirmation_attempts = 2\n")
    assert compare(cfg, "base", "cand")[0] == 3
    attempt(store, 1, cand_failures=1)
    attempt(store, 2, cand_failures=2)
    attempt(store, 3, cand_failures=10)  # past the cap: written by hand, never counted
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"]) == (0, "keep")
    (moved,) = data["changed_not_decisive"]
    assert (moved["status"], moved["confirmation"]["candidate_passes"]) == ("not-confirmed", 8)
    assert data["confirmation_attempts"] == ["attempt-1", "attempt-2"]


def test_given_a_held_comparison_with_attempts_when_reported_then_the_markdown_states_the_error_bound_and_attempts_used(
    tmp_path: Path,
) -> None:
    cfg, store = held(tmp_path, extra="\n[compare]\nmax_confirmation_attempts = 2\n")
    assert compare(cfg, "base", "cand")[0] == 3
    attempt(store, 1, cand_failures=3)
    compare(cfg, "base", "cand")
    result = cli("report", "--compare", "base__cand", "--format", "markdown", "--config", str(cfg))
    assert result.exit_code == 0, result.stderr
    text = result.stdout
    assert "#### Confirmation plan" in text
    assert "10 trials per arm over `a`, at most 2 attempt(s)" in text
    assert "bounds at 0.9875" in text
    assert "with probability at most 0.0500" in text
    assert "Attempts used: 1 of 2." in text


def test_given_a_held_pair_with_its_cap_used_when_the_candidate_is_rerun_on_the_same_value_then_the_rerun_meets_the_same_plan_and_cap(
    tmp_path: Path,
) -> None:
    cfg, store = held(tmp_path)
    assert compare(cfg, "base", "cand")[0] == 3
    attempt(store, 1, cand_failures=10, cand_state="invalid")
    # A fresh run of the same candidate that happens to pass every trial.
    fixture_run(store, "cand2", {"a": "ppp"}, arm="candidate", minute=30)

    code, data = compare(cfg, "base", "cand2")
    assert (code, data["verdict"]) == (3, "hold-for-confirmation")
    assert [(c["case_id"], c["status"]) for c in data["regressions"]] == [("a", "suspected")]
    assert data["confirmation_attempts"] == ["attempt-1"]
    assert data["arms_key"] == pair_key(store, "base", "cand")
    code, data = compare(cfg, "base", "cand2", "--confirm")
    assert code == 2
    assert "allows 1 attempt(s)" in data["error"]


def test_given_a_comparison_an_older_togi_wrote_when_reported_or_counted_then_it_is_refused(
    tmp_path: Path,
) -> None:
    cfg, store = held(tmp_path)
    assert compare(cfg, "base", "cand")[0] == 3
    path = store.comparison_path("base__cand")
    old = json.loads(path.read_text())
    for field in ("arms_key", "confirmation_plan", "confirmation_attempts", "reduction"):
        old.pop(field, None)
    path.write_text(json.dumps(old))

    result = cli("report", "--compare", "base__cand", "--config", str(cfg))
    assert result.exit_code == 2
    assert "does not load as a comparison of this togi" in result.stderr
    result = cli("rounds", "--config", str(cfg))
    assert result.exit_code == 2
    assert "base__cand.json does not load" in result.stderr


def test_given_a_capped_pair_with_a_negative_control_when_confirm_asks_again_then_exit_2_and_no_file_under_the_records_directory_changes(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path, extra='\n[[suites]]\nname = "ctl"\n')
    text = cfg.read_text().replace('name = "s"\n', 'name = "s"\nnegative_control = "ctl"\n', 1)
    cfg.write_text(text)
    fixture_run(store, "ctl-base", {"u": "ppp"}, suite="ctl")
    fixture_run(store, "ctl-cand", {"u": "ppp"}, arm="candidate", suite="ctl", minute=5)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "pff"}, arm="candidate", minute=5, negative_control_run_id="ctl-cand")  # fmt: skip
    assert compare(cfg, "base", "cand")[0] == 3
    attempt(store, 1, cand_failures=10, cand_state="invalid")
    assert compare(cfg, "base", "cand")[0] == 3

    def snapshot() -> dict[str, tuple[bytes, int]]:
        root = tmp_path / "rec"
        return {
            str(f.relative_to(root)): (f.read_bytes(), f.stat().st_mtime_ns)
            for f in sorted(root.rglob("*"))
            if f.is_file()
        }

    before = snapshot()
    code, data = compare(cfg, "base", "cand", "--confirm")
    assert code == 2
    assert "allows 1 attempt(s)" in data["error"]
    assert snapshot() == before
