"""Design T-2.3: a manual round is useful when it surfaced a confirmed regression or improvement,
or a human recorded that it informed a decision; while fewer than two rounds are useful, the
nightly job is not allowed."""

from __future__ import annotations

from pathlib import Path

from tests.helpers import cli, cli_json
from tests.runs import compare, compare_project, fixture_run, pair_key
from togi import load_config, mark_useful, useful_rounds

AUTHORITIES = '\n[waivers]\nauthorities = [{ id = "maintainer", kind = "human" }, { id = "bot", kind = "agent" }]\n'  # fmt: skip


def rounds(cfg: Path) -> dict:
    code, data = cli_json("rounds", "--config", str(cfg))
    assert code == 0
    return data


def test_given_rounds_with_and_without_confirmed_changes_when_counted_then_the_nightly_job_needs_two_useful_ones(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path, extra=AUTHORITIES)
    fixture_run(store, "keep-base", {"a": "ppp"})
    fixture_run(store, "keep-cand", {"a": "ppp"}, arm="candidate", minute=5)
    assert compare(cfg, "keep-base", "keep-cand")[0] == 0

    fixture_run(store, "reg-base", {"a": "ppp"}, suite="t")
    fixture_run(store, "reg-cand", {"a": "fff"}, arm="candidate", suite="t", minute=5)
    key = pair_key(store, "reg-base", "reg-cand")
    conf = {"purpose": "confirmation", "arms_key": key, "suite": "t"}
    fixture_run(store, "reg-base-conf", {"a": "p" * 10}, minute=10, **conf)
    fixture_run(store, "reg-cand-conf", {"a": "f" * 10}, arm="candidate", minute=10, **conf)
    assert compare(cfg, "reg-base", "reg-cand")[0] == 4

    data = rounds(cfg)
    assert (data["rounds"], data["useful"], data["nightly_allowed"]) == (2, 1, False)
    assert data["useful_comparison_ids"] == ["reg-base__reg-cand"]
    assert "1 of 2 round(s) useful; nightly job not allowed" in cli("rounds", "--config", str(cfg)).stdout  # fmt: skip

    result = cli(
        "mark-useful", "keep-base__keep-cand", "--by", "maintainer",
        "--reason", "kept the new prompt clause", "--config", str(cfg),
    )  # fmt: skip
    assert result.exit_code == 0, result.stderr
    assert rounds(cfg)["nightly_allowed"] is True

    assert compare(cfg, "keep-base", "keep-cand")[0] == 0
    code, again = compare(cfg, "keep-base", "keep-cand")
    assert again["useful"] is True and again["marked_useful_by"] == "maintainer"
    assert useful_rounds(load_config(cfg))["useful"] == 2


def test_given_a_held_round_when_counted_then_a_suspected_change_is_not_useful(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "fff"}, arm="candidate", minute=5)
    code, data = compare(cfg, "base", "cand")
    assert code == 3 and data["useful"] is False
    assert rounds(cfg)["useful"] == 0


def test_given_a_negative_control_comparison_when_counted_then_it_is_not_a_round_of_its_own(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "ctl-base", {"a": "ppp"}, suite="ctl")
    fixture_run(store, "ctl", {"a": "ppp"}, arm="candidate", suite="ctl", minute=5)
    fixture_run(store, "main", {"a": "ppp"}, arm="candidate", minute=5, negative_control_run_id="ctl")  # fmt: skip
    assert compare(cfg, "ctl-base", "ctl")[0] == 0
    assert rounds(cfg)["rounds"] == 0


def test_given_a_mark_by_anyone_but_a_listed_human_when_recorded_then_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path, extra=AUTHORITIES)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5)
    assert compare(cfg, "base", "cand")[0] == 0
    for args, message in [
        (["base__cand", "--by", "bot", "--reason", "r"], "'bot' is not a human listed"),
        (["base__cand", "--by", "stranger", "--reason", "r"], "'stranger' is not a human listed"),
        (["base__cand", "--by", "maintainer", "--reason", " "], "give the decision"),
        (["nope", "--by", "maintainer", "--reason", "r"], "no round 'nope'"),
    ]:
        result = cli("mark-useful", *args, "--config", str(cfg))
        assert result.exit_code == 2, args
        assert message in result.stderr
    assert rounds(cfg)["useful"] == 0

    marked = mark_useful(load_config(cfg), "base__cand", "maintainer", "informed the release")
    assert marked.marked_useful_reason == "informed the release"
    assert rounds(cfg)["useful"] == 1
