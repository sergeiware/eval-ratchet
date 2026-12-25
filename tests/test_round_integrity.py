"""Every consumer that counts, marks or reviews a round verifies both runs first and reads
draft and advisory from the verified runs, never from the comparison alone."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.helpers import cli_json
from tests.runs import compare_project, fixture_run
from togi.records import Comparison
from togi.store import Store

AUTHORITIES = '\n[waivers]\nauthorities = [{ id = "maintainer", kind = "human" }]\n'


def forge(store: Store, verdict: str = "keep") -> str:
    """A comparison only a hand edit could write: its verdict names runs no compare accepts."""
    cmp = Comparison(
        comparison_id="base__cand",
        baseline_run_id="base",
        candidate_run_id="cand",
        candidate_dimension="harness_commit",
        key_diff=["harness_commit"],
        arms_key="0" * 64,
        verdict=verdict,
        promotable=verdict == "keep",
        confirmation_plan=None,
        confirmation_attempts=[],
        reduction=None,
        compared_at=datetime.now(UTC),
        useful=True,
    )
    store.write_json(store.comparison_path("base__cand"), cmp)
    return "base__cand"


def mark(cfg: Path, cid: str) -> tuple[int, dict]:
    return cli_json("mark-useful", cid, "--by", "maintainer", "--reason", "r", "--config", str(cfg))


def test_given_a_draft_run_whose_flags_were_cleared_when_rounds_mark_useful_or_review_revert_read_its_comparison_then_each_refuses_with_exit_2(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path, extra=AUTHORITIES)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(
        store, "cand", {"a": "fff"}, arm="candidate", minute=5, draft=True,
        record_fields={"draft": True},
    )  # fmt: skip
    for path in (store.records_path("cand"), store.suite_run_path("cand")):
        text = path.read_text()
        cleared = text.replace('"draft":true', '"draft":false')
        path.write_text(cleared.replace('"draft": true', '"draft": false'))
    cid = forge(store, verdict="revert")
    code, data = cli_json("rounds", "--config", str(cfg))
    assert (code, "payload digest changed" in data.get("error", "")) == (2, True)
    code, data = mark(cfg, cid)
    assert (code, "payload digest changed" in data.get("error", "")) == (2, True)
    code, data = cli_json(
        "review-revert", cid, "--outcome", "upheld", "--by", "maintainer", "--config", str(cfg)
    )
    assert (code, "payload digest changed" in data.get("error", "")) == (2, True)


@pytest.mark.parametrize("run_flag", [True, False], ids=["run-and-records", "records-only"])
def test_given_a_forged_keep_naming_advisory_runs_when_rounds_or_mark_useful_read_it_then_it_is_no_round(
    tmp_path: Path, run_flag: bool
) -> None:
    cfg, store = compare_project(tmp_path, extra=AUTHORITIES)
    flags = {"advisory": True}
    fixture_run(store, "base", {"a": "ppp"}, advisory=run_flag, record_fields=flags)
    fixture_run(
        store, "cand", {"a": "ppp"}, arm="candidate", minute=5, advisory=run_flag,
        record_fields=flags,
    )  # fmt: skip
    cid = forge(store)
    code, data = cli_json("rounds", "--config", str(cfg))
    assert code == 0
    assert (data["rounds"], data["useful"]) == (0, 0)
    code, data = mark(cfg, cid)
    assert (code, "advisory" in data.get("error", "")) == (2, True)
