"""The calibration label set (design T-3.3) and the scores it gives (T-3.2), at the Python API.

The fixture under tests/fixtures/calibration holds 33 label lines over 19 units from two
labellers and 20 judge verdicts. AC1 references are from irrCAC 0.4.4 on the tables named in
each assertion; bound references are scipy's exact one-sided Clopper-Pearson lower limits.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from togi import load_label_set
from togi.calibrate import load_observations, score
from togi.errors import ConfigError

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "calibration"
JUDGE = "judge-0123456789abcdef"
ITEM = "a" * 64
OTHER = "b" * 64


def write_lines(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps({"schema_version": 1, **r}) + "\n" for r in rows))
    return path


def label(item: str = ITEM, verdict: str = "fail", **extra: Any) -> dict[str, Any]:
    return {"item_sha256": item, "verdict": verdict, "labeller_id": "reviewer-1",
            "source_kind": "human-outcome", **extra}  # fmt: skip


def verdict(item: str = ITEM, value: str = "fail", **extra: Any) -> dict[str, Any]:
    return {"judge_id": JUDGE, "item_sha256": item, "verdict": value, **extra}


def scored(tmp_path: Path, labels: list[dict[str, Any]], verdicts: list[dict[str, Any]]) -> Any:
    label_set = load_label_set(write_lines(tmp_path / "labels.jsonl", labels))
    observations = load_observations(write_lines(tmp_path / "verdicts.jsonl", verdicts))
    return score(label_set, observations, JUDGE, 0.95, None)


def test_given_the_fixture_label_set_when_scored_then_confusion_counts_rates_ac1_and_bounds_match_the_references() -> (
    None
):
    label_set = load_label_set(FIXTURE / "labels.jsonl")
    record, counts = score(
        label_set, load_observations(FIXTURE / "verdicts.jsonl"), JUDGE, 0.95, None
    )
    assert (record.tp, record.fp, record.tn, record.fn) == (6, 1, 7, 2)
    assert (record.tpr, record.tnr) == (0.75, 0.875)
    assert record.gwet_ac1 == pytest.approx(0.62646, abs=5e-6)  # table (6, 1, 2, 7)
    assert record.reviewer_ceiling_ac1 == pytest.approx(0.75385, abs=5e-6)  # (4, 1, 0, 3)
    assert record.test_retest_ac1 == pytest.approx(0.52941, abs=5e-6)  # (1, 1, 0, 2)
    assert record.sample_size == 16
    bounds = record.confidence_bounds
    assert bounds["tpr_lower_bound"] == pytest.approx(0.400311, abs=1e-6)
    assert bounds["tnr_lower_bound"] == pytest.approx(0.529321, abs=1e-6)
    assert (bounds["positives"], bounds["negatives"]) == (8, 8)
    assert (bounds["reviewer_pairs"], bounds["retest_pairs"]) == (8, 4)
    assert record.anchor_pass is True and record.anchor_set_version.startswith("sha256:")
    assert counts == {
        "labels": 33,
        "units": 19,
        "scored": 16,
        "indeterminate": 1,
        "excluded": {"no judge verdict": 1, "sampled negative the judge did not pass": 1},
    }


def test_given_both_orders_of_a_pair_labelled_and_judged_when_scored_then_the_pair_counts_once(
    tmp_path: Path,
) -> None:
    pair = {"pair_id": "pair-1"}
    record, counts = scored(
        tmp_path,
        [label(ITEM, **pair), label(OTHER, **pair)],
        [verdict(ITEM, presentation_order=1, **pair), verdict(OTHER, presentation_order=2, **pair)],
    )
    assert record.sample_size == 1 == counts["units"]
    assert record.tp == 1


def test_given_a_pair_whose_orders_disagree_when_scored_then_it_is_indeterminate_and_not_scored(
    tmp_path: Path,
) -> None:
    pair = {"pair_id": "pair-1"}
    record, counts = scored(
        tmp_path,
        [label(ITEM, **pair)],
        [
            verdict(ITEM, "fail", presentation_order=1, **pair),
            verdict(OTHER, "pass", presentation_order=2, **pair),
        ],
    )
    assert (record.sample_size, counts["indeterminate"]) == (0, 1)


def test_given_sampled_negatives_when_scored_then_only_those_the_judge_passed_are_included(
    tmp_path: Path,
) -> None:
    negative = {"source_kind": "sampled-negative"}
    record, counts = scored(
        tmp_path,
        [label(ITEM, "fail", **negative), label(OTHER, "pass", **negative)],
        [verdict(ITEM, "pass"), verdict(OTHER, "fail")],
    )
    assert record.sample_size == 1
    assert (record.fn, record.fp) == (1, 0)
    assert counts["excluded"]["sampled negative the judge did not pass"] == 1


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (label(source_kind="peer-model"), "line 1: source_kind"),
        (label(prompt="the full reply text"), "line 1: prompt: unknown key"),
        (label(relabel=True), "only an anchor item is re-labelled"),
        (label(item_sha256="not-a-digest"), "line 1: item_sha256"),
    ],
    ids=["peer-model-label", "content-field", "relabel-outside-anchors", "content-as-digest"],
)
def test_given_a_line_that_is_not_a_human_label_by_digest_when_loaded_then_it_is_refused_naming_the_line(
    tmp_path: Path, row: dict[str, Any], message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        load_label_set(write_lines(tmp_path / "labels.jsonl", [row]))


def test_given_one_labeller_giving_a_unit_two_verdicts_when_loaded_then_it_is_refused(
    tmp_path: Path,
) -> None:
    rows = [label(ITEM, "fail"), label(ITEM, "pass")]
    with pytest.raises(ConfigError, match="reviewer-1 gave a{64} two different verdicts"):
        load_label_set(write_lines(tmp_path / "labels.jsonl", rows))


def test_given_a_retried_judge_verdict_when_scored_then_it_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="a retried judgement is not calibrated"):
        scored(tmp_path, [label()], [verdict(ITEM, "pass"), verdict(ITEM, "fail")])
