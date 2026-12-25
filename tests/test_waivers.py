"""Waivers: only a WaiverRecord authorized by a listed human validates (AD-1 (a)), and a waived
regression a deterministic grader caught is never promotable (AD-5 (a))."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.runs import compare, compare_project, fixture_run, pair_key
from togi.store import Store

AUTHORITIES = '\n[waivers]\nauthorities = [{ id = "maintainer", kind = "human" }, { id = "bot", kind = "agent" }]\n'
CID = "base__cand"


def confirmed_regression(store: Store, outcome: str = "f", split: str = "development") -> None:
    """A regression on case a that the stored confirmation pair confirms."""
    fixture_run(store, "base", {"a": "ppp", "b": "ppp"}, split=split)
    fixture_run(store, "cand", {"a": "pp" + outcome, "b": "ppp"}, arm="candidate", minute=5, split=split)  # fmt: skip
    conf = {"purpose": "confirmation", "arms_key": pair_key(store, "base", "cand"), "split": split}
    fixture_run(store, "base-conf", {"a": "p" * 10}, minute=10, **conf)
    fixture_run(store, "cand-conf", {"a": outcome * 10}, arm="candidate", minute=10, **conf)


def waiver(**overrides: Any) -> dict[str, Any]:
    body = {
        "schema_version": 1,
        "waiver_id": "w1",
        "baseline_run_id": "base",
        "candidate_run_id": "cand",
        "case_ids": ["a"],
        "evidence_refs": ["issue-tracker#12"],
        "scope": "the guard case is being rewritten",
        "expires_at": "2999-01-01T00:00:00Z",
        "authorized_by": "maintainer",
        "authority_ref": "maintainers list",
    }
    body.update(overrides)
    return body


def file_waiver(store: Store, body: dict[str, Any], name: str = "w1.json") -> None:
    folder = store.waiver_dir(CID)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps(body), encoding="utf-8")


def test_given_a_confirmed_regression_and_no_waiver_when_compared_then_it_reverts(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path, extra=AUTHORITIES)
    confirmed_regression(store)
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"], data["waiver_ref"]) == (4, "revert", None)
    assert store.read_suite_run("cand").state == "reverted"


def test_given_a_waiver_a_listed_human_authorized_when_compared_then_keep_with_waiver_and_a_deterministic_regression_is_not_promotable(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path, extra=AUTHORITIES)
    confirmed_regression(store)
    file_waiver(store, waiver())
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"], data["waiver_ref"]) == (0, "keep-with-waiver", "w1")
    assert data["promotable"] is False
    assert store.read_suite_run("cand").state == "kept"


def test_given_a_waived_regression_no_deterministic_grader_caught_when_compared_then_it_is_promotable_on_development_only(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path, extra=AUTHORITIES)
    confirmed_regression(store, outcome="e")
    file_waiver(store, waiver())
    code, data = compare(cfg, "base", "cand")
    assert (data["verdict"], data["promotable"]) == ("keep-with-waiver", True)

    cfg, store = compare_project(tmp_path / "sealed", extra=AUTHORITIES)
    confirmed_regression(store, outcome="e", split="sealed")
    file_waiver(store, waiver())
    code, data = compare(cfg, "base", "cand")
    assert (data["verdict"], data["promotable"]) == ("keep-with-waiver", False)


JUDGE = {"type": "judge", "passed": False, "blocking": True, "deterministic": False}
CHECK = {"type": "exit_code", "passed": False, "blocking": False, "deterministic": True}


@pytest.mark.parametrize(
    ("graders", "promotable"),
    [([JUDGE], True), ([JUDGE, CHECK], False)],
    ids=["calibrated-judge-only", "non-blocking-deterministic-check"],
)
def test_given_a_waived_regression_when_promotability_is_decided_then_the_grader_kind_counts_not_its_blocking_flag(
    tmp_path: Path, graders: list[dict[str, Any]], promotable: bool
) -> None:
    cfg, store = compare_project(tmp_path, extra=AUTHORITIES)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppf"}, arm="candidate", minute=5)
    conf = {"purpose": "confirmation", "arms_key": pair_key(store, "base", "cand")}
    fixture_run(store, "base-conf", {"a": "p" * 10}, minute=10, **conf)
    fixture_run(store, "cand-conf", {"a": "f" * 10}, arm="candidate", minute=10, graders=graders, **conf)  # fmt: skip
    file_waiver(store, waiver())
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"], data["promotable"]) == (0, "keep-with-waiver", promotable)


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ({"reason": "flaky, ignore"}, "a free-text reason is not a waiver"),
        (waiver(authorized_by="bot"), "'bot' is not a human listed"),
        (waiver(authorized_by="someone"), "'someone' is not a human listed"),
        (waiver(expires_at="2020-01-01T00:00:00Z"), "it has expired"),
        (waiver(candidate_run_id="other"), "it names other runs"),
        (waiver(evidence_refs=[]), "it cites no evidence"),
        (waiver(case_ids=["b"]), None),
    ],
    ids=["free-text", "agent", "unlisted", "expired", "other-runs", "no-evidence", "other-case"],
)
def test_given_a_waiver_that_does_not_validate_when_compared_then_waiver_pending_and_never_a_keep(
    tmp_path: Path, body: dict[str, Any], problem: str | None
) -> None:
    cfg, store = compare_project(tmp_path, extra=AUTHORITIES)
    confirmed_regression(store)
    file_waiver(store, body)
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"], data["promotable"]) == (3, "waiver-pending", False)
    if problem:
        assert problem in data["waiver_problems"][0]
    assert store.read_suite_run("cand").state == "complete"


def test_given_no_authorities_configured_when_a_waiver_is_filed_then_it_never_validates(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    confirmed_regression(store)
    file_waiver(store, waiver())
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"]) == (3, "waiver-pending")
