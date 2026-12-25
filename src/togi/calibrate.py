"""Judge calibration against human labels (design T-3.2 and T-3.3).

Agreement is Gwet's AC1 for two raters and a binary verdict: AC1 = (pa - pe) / (1 - pe), with pa
the observed agreement, q the mean of the two raters' positive rates and pe = 2q(1 - q). Unlike
Cohen's kappa it stays stable when nearly every item has the same verdict.

A label set is JSONL (contract section 13): one human verdict per line on an item named by its
digest, never its content. Only human-recorded outcomes, hand-labelled anchor items and sampled
negatives enter it, and a sampled negative counts only when the judge passed it. The unit of
counting is a pair when a line names one, so both presentation orders of a pair count once.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from togi.bounds import failure_rate_upper_bound, rate_lower_bound
from togi.config import Config
from togi.errors import ConfigError, Refusal, describe
from togi.records import JudgeCalibration, Sha256, canonical_json, sha256_text
from togi.store import Store

ID = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
SOURCE_KINDS = ("human-outcome", "sampled-negative", "anchor")


def gwet_ac1(pairs: Sequence[tuple[bool, bool]]) -> float | None:
    """AC1 of two raters over items each rated by both; None when there are no items."""
    n = len(pairs)
    if n == 0:
        return None
    agreement = sum(a == b for a, b in pairs) / n
    q = sum(int(a) + int(b) for a, b in pairs) / (2 * n)
    chance = 2 * q * (1 - q)
    return (agreement - chance) / (1 - chance)


# The label set ------------------------------------------------------------------------------


class Line(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]


class Label(Line):
    """One human verdict. `pass` means the item meets its criterion; `fail` is the positive
    class, the verdict a blocking judge acts on."""

    item_sha256: Sha256
    verdict: Literal["pass", "fail"]
    labeller_id: str = Field(pattern=ID)
    # human-outcome: a verdict a person recorded on real work; sampled-negative: an item the
    # judge passed, sampled and labelled by a person; anchor: a hand-labelled anchor item.
    source_kind: Literal["human-outcome", "sampled-negative", "anchor"]
    pair_id: str | None = Field(default=None, pattern=ID)
    relabel: bool = False  # a second labelling of an anchor item by the same person

    @model_validator(mode="after")
    def _relabel_is_an_anchor(self) -> Label:
        if self.relabel and self.source_kind != "anchor":
            raise ValueError("only an anchor item is re-labelled")
        return self

    @property
    def unit(self) -> str:
        return self.pair_id or self.item_sha256


class Observation(Line):
    """One judge verdict on one item, in one presentation order when the item is a pair's."""

    judge_id: str = Field(pattern=ID)
    item_sha256: Sha256
    verdict: Literal["pass", "fail", "indeterminate"]
    pair_id: str | None = Field(default=None, pattern=ID)
    presentation_order: Literal[1, 2] | None = None

    @model_validator(mode="after")
    def _order_with_pair(self) -> Observation:
        if (self.pair_id is None) != (self.presentation_order is None):
            raise ValueError("pair_id and presentation_order go together")
        return self

    @property
    def unit(self) -> str:
        return self.pair_id or self.item_sha256


@dataclass(frozen=True)
class LabelSet:
    sha256: str
    labels: tuple[Label, ...]


def _lines(path: Path, model: type[Line]) -> list[Line]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"{path}: cannot be read: {exc}") from exc
    found = []
    for number, text in enumerate(raw.decode("utf-8").splitlines(), start=1):
        if not text.strip():
            continue
        where = f"{path}: line {number}"
        try:
            found.append(model.model_validate(json.loads(text)))
        except ValidationError as exc:
            raise ConfigError(describe(where, exc)) from exc
        except ValueError as exc:
            raise ConfigError(f"{where}: not JSON: {exc}") from exc
    return found


def load_label_set(path: Path) -> LabelSet:
    """Read and check a label set; refuse a line that is not a Label or that contradicts the
    same person's earlier verdict on the same unit."""
    labels = [label for label in _lines(path, Label) if isinstance(label, Label)]
    seen: dict[tuple[str, str, bool], str] = {}
    for label in labels:
        key = (label.unit, label.labeller_id, label.relabel)
        if seen.setdefault(key, label.verdict) != label.verdict:
            raise ConfigError(
                f"{path}: {label.labeller_id} gave {label.unit} two different verdicts"
            )
    return LabelSet(hashlib.sha256(path.read_bytes()).hexdigest(), tuple(labels))


def load_observations(path: Path) -> list[Observation]:
    return [o for o in _lines(path, Observation) if isinstance(o, Observation)]


def observations_from_runs(
    store: Store, run_ids: Sequence[str], judge_id: str
) -> list[Observation]:
    """The judge's verdicts the engine recorded in these runs, each run's chain and signatures
    verified first (ChainBroken otherwise): every ordered or pointwise result with an item
    digest. A pair's counted result names no item and is rebuilt from its two orders.

    The same item judged in several trials is one observation per order: their shared verdict,
    or indeterminate when the trials' verdicts differ. The engine never retries a judgement, so
    a repeat is another trial's, not a retry.
    """
    seen: dict[tuple[str, int | None], tuple[str, str | None, set[str]]] = {}
    for run_id in run_ids:
        store.refuse_draft(run_id, "calibration")
        store.verify(run_id)
        for record in store.read_records(run_id):
            for g in record.grader_results:
                if g.judge_id != judge_id or g.item_sha256 is None:
                    continue
                verdict = {True: "pass", False: "fail", None: "indeterminate"}[g.passed]
                key = (g.pair_id or g.item_sha256, g.presentation_order)
                seen.setdefault(key, (g.item_sha256, g.pair_id, set()))[2].add(verdict)
    found = []
    for (_, order), (item, pair, verdicts) in seen.items():
        (verdict,) = verdicts if len(verdicts) == 1 else ("indeterminate",)
        found.append(
            Observation(
                schema_version=1,
                judge_id=judge_id,
                item_sha256=item,
                verdict=verdict,  # type: ignore[arg-type]
                pair_id=pair,
                presentation_order=order,  # type: ignore[arg-type]
            )
        )
    return found


# The calibration ----------------------------------------------------------------------------

EXCLUDED_UNJUDGED = "no judge verdict"
EXCLUDED_NEGATIVE = "sampled negative the judge did not pass"


def unit_verdicts(observations: Sequence[Observation]) -> dict[str, str]:
    """The judge's verdict per unit. A pair's is its two orders' shared verdict, else
    indeterminate; a second verdict on the same item and order is a retry and is refused."""
    by_unit: dict[str, dict[int, str]] = {}
    for obs in observations:
        orders = by_unit.setdefault(obs.unit, {})
        order = obs.presentation_order or 0
        if order in orders:
            raise ConfigError(
                f"judge {obs.judge_id} has two verdicts on {obs.unit}"
                + (f" in order {order}" if order else "")
                + ": a retried judgement is not calibrated"
            )
        orders[order] = obs.verdict
    verdicts = {}
    for unit, orders in by_unit.items():
        if 0 in orders:
            if len(orders) > 1:
                raise ConfigError(f"{unit} has both pointwise and ordered verdicts")
            verdicts[unit] = orders[0]
            continue
        first, second = orders.get(1), orders.get(2)
        shared = first == second and first in ("pass", "fail")
        verdicts[unit] = first if shared and first else "indeterminate"
    return verdicts


def _primary(labels: Sequence[Label]) -> dict[str, Label]:
    """Each unit's reference label: its first label in file order that is not a re-label."""
    found: dict[str, Label] = {}
    for label in labels:
        if not label.relabel:
            found.setdefault(label.unit, label)
    return found


def _reviewer_ceiling(labels: Sequence[Label]) -> tuple[float | None, int]:
    """AC1 between the two labellers who share the most units, and that count."""
    by_labeller: dict[str, dict[str, bool]] = {}
    for label in labels:
        if not label.relabel:
            by_labeller.setdefault(label.labeller_id, {})[label.unit] = label.verdict == "fail"
    best: list[tuple[bool, bool]] = []
    names = sorted(by_labeller)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            shared = sorted(set(by_labeller[a]) & set(by_labeller[b]))
            pairs = [(by_labeller[a][u], by_labeller[b][u]) for u in shared]
            if len(pairs) > len(best):
                best = pairs
    return gwet_ac1(best), len(best)


def _test_retest(labels: Sequence[Label]) -> tuple[float | None, int]:
    """AC1 between each labeller's first and second labelling of the same anchor items."""
    first = {
        (label.labeller_id, label.unit): label.verdict == "fail"
        for label in labels
        if not label.relabel
    }
    pairs = [
        (first[(label.labeller_id, label.unit)], label.verdict == "fail")
        for label in labels
        if label.relabel and (label.labeller_id, label.unit) in first
    ]
    return gwet_ac1(pairs), len(pairs)


def _anchors(primary: dict[str, Label], judged: dict[str, str]) -> tuple[str, bool]:
    items = sorted(
        [u, label.verdict] for u, label in primary.items() if label.source_kind == "anchor"
    )
    if not items:
        return "none", False
    version = "sha256:" + sha256_text(canonical_json(items))
    return version, all(judged.get(unit) == verdict for unit, verdict in items)


def score(
    label_set: LabelSet,
    observations: Sequence[Observation],
    judge_id: str,
    confidence: float,
    policy_ref: str | None,
    run_ids: Sequence[str] = (),
) -> tuple[JudgeCalibration, dict[str, Any]]:
    """The JudgeCalibration of one judge on one label set, and the counts behind it.

    `fail` is the positive class: TPR is the share of human-failed units the judge failed, TNR
    the share of human-passed units it passed. An indeterminate unit is counted, not scored.
    """
    judged = unit_verdicts([o for o in observations if o.judge_id == judge_id])
    primary = _primary(label_set.labels)
    excluded = {EXCLUDED_UNJUDGED: 0, EXCLUDED_NEGATIVE: 0}
    indeterminate = 0
    scored: list[tuple[bool, bool]] = []  # (judge failed it, human failed it)
    for unit, label in primary.items():
        verdict = judged.get(unit)
        if verdict is None:
            excluded[EXCLUDED_UNJUDGED] += 1
        elif label.source_kind == "sampled-negative" and verdict != "pass":
            excluded[EXCLUDED_NEGATIVE] += 1
        elif verdict == "indeterminate":
            indeterminate += 1
        else:
            scored.append((verdict == "fail", label.verdict == "fail"))
    tp = sum(j and h for j, h in scored)
    fp = sum(j and not h for j, h in scored)
    tn = sum(not j and not h for j, h in scored)
    fn = sum(not j and h for j, h in scored)
    positives, negatives = tp + fn, tn + fp
    ceiling, ceiling_n = _reviewer_ceiling(label_set.labels)
    retest, retest_n = _test_retest(label_set.labels)
    anchor_version, anchor_pass = _anchors(primary, judged)
    bounds = {
        "confidence": confidence,
        "positives": positives,
        "negatives": negatives,
        "tpr_lower_bound": rate_lower_bound(tp, positives, confidence) if positives else None,
        "tnr_lower_bound": rate_lower_bound(tn, negatives, confidence) if negatives else None,
        "reviewer_pairs": ceiling_n,
        "retest_pairs": retest_n,
    }
    record = JudgeCalibration(
        judge_id=judge_id,
        label_set_sha256=label_set.sha256,
        tp=tp,
        fp=fp,
        tn=tn,
        fn=fn,
        tpr=tp / positives if positives else None,
        tnr=tn / negatives if negatives else None,
        gwet_ac1=gwet_ac1(scored),
        reviewer_ceiling_ac1=ceiling,
        test_retest_ac1=retest,
        sample_size=len(scored),
        confidence_bounds=bounds,
        anchor_set_version=anchor_version,
        anchor_pass=anchor_pass,
        blocking_policy_ref=policy_ref or None,
        measured_at=datetime.now(UTC).replace(microsecond=0),
        run_ids=list(run_ids),
    )
    counts = {
        "labels": len(label_set.labels),
        "units": len(primary),
        "scored": len(scored),
        "indeterminate": indeterminate,
        "excluded": excluded,
    }
    return record, counts


# The report ---------------------------------------------------------------------------------

PROPOSAL = (
    "a proposal sized by this evidence; no judge blocks until [judges] policy_ref names an "
    "approved policy and the judge meets its floors"
)


def false_revert_rate(cfg: Config) -> dict[str, Any]:
    """Overturned reverts over reviewed reverts in the regression suites' rounds."""
    from togi.rounds import rounds

    store = Store(cfg.records_path)
    kinds = {s.name: s.kind for s in cfg.suites}
    reverts = []
    for cmp in rounds(store):
        if cmp.verdict != "revert":
            continue
        try:
            suite = store.read_suite_run(cmp.candidate_run_id).suite
        except Refusal:
            continue
        if kinds.get(suite) == "regression":
            reverts.append(cmp)
    reviewed = [c for c in reverts if c.review_outcome in ("upheld", "overturned")]
    overturned = sum(c.review_outcome == "overturned" for c in reviewed)
    n = len(reviewed)
    return {
        "reverts": len(reverts),
        "reviewed": n,
        "overturned": overturned,
        "upheld": n - overturned,
        "rate": overturned / n if n else None,
        "sample_size": n,
        "rate_upper_bound": failure_rate_upper_bound(overturned, n, cfg.judges.confidence)
        if n
        else None,
        "confidence": cfg.judges.confidence,
    }


def resolve_judge(cfg: Config, judge: str) -> str:
    """A configured judge's current id, or `judge` itself when it is already an id."""
    from togi.judges import configured_id

    if judge in cfg.judges.models:
        return configured_id(cfg, judge)
    if not re.match(ID, judge):
        raise Refusal(f"{judge!r} is neither a judge under [judges.models] nor a judge id")
    return judge


def calibrate_judge(
    cfg: Config,
    judge: str,
    labels: Path | None = None,
    verdicts: Path | None = None,
    run_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Score a judge on a label set, record the JudgeCalibration and return the report.

    The judge's verdicts come from the recorded runs named, whose chains and signatures are
    verified first, or from a verdicts file, never both. Only a calibration from recorded runs
    is signed and stored, so only one can let a judge block; a verdicts file gives the report
    alone. The label set defaults to `[judges] label_set`.
    """
    from togi.judges import blocking_refusals

    jid = resolve_judge(cfg, judge)
    path = labels or cfg.label_set_path
    if path is None:
        raise Refusal("no label set: pass --labels or set [judges] label_set")
    if (verdicts is None) == (not run_ids):
        raise Refusal("give the judge's verdicts as a file (--verdicts) or as runs (--run)")
    store = Store(cfg.records_path)
    label_set = load_label_set(path)
    found = (
        load_observations(verdicts)
        if verdicts is not None
        else observations_from_runs(store, run_ids, jid)
    )
    if not any(o.judge_id == jid for o in found):
        raise Refusal(f"no verdicts from {jid} to calibrate")
    record, counts = score(
        label_set, found, jid, cfg.judges.confidence, cfg.judges.policy_ref, sorted(run_ids)
    )
    if run_ids:
        record = store.write_calibration(record)
    bounds = record.confidence_bounds
    refusals = blocking_refusals(cfg, jid)
    return {
        "calibration": record.model_dump(mode="json"),
        "source": {
            "kind": "recorded-runs" if run_ids else "verdicts-file",
            "stored": bool(run_ids),
            "runs": len(run_ids),
        },
        "counts": counts,
        "proposed_floors": {
            "status": PROPOSAL,
            "sample_size": record.sample_size,
            "positives": bounds["positives"],
            "negatives": bounds["negatives"],
            "confidence": bounds["confidence"],
            "tpr_floor": bounds["tpr_lower_bound"],
            "tnr_floor": bounds["tnr_lower_bound"],
        },
        "false_revert": false_revert_rate(cfg),
        "blocking": {"allowed": not refusals, "refusals": refusals},
    }


def _num(value: float | None) -> str:
    return "none" if value is None else f"{value:.3f}"


def report_text(data: dict[str, Any]) -> str:
    """The calibration report as plain text: no paths, prompts or transcript content."""
    cal, counts, floors = data["calibration"], data["counts"], data["proposed_floors"]
    bounds, revert = cal["confidence_bounds"], data["false_revert"]
    pct = f"{bounds['confidence']:.0%}"
    excluded = ", ".join(f"{why} {n}" for why, n in counts["excluded"].items())
    anchors = "all classified" if cal["anchor_pass"] else "not all classified"
    blocking = data["blocking"]
    lines = [
        f"calibration of {cal['judge_id']} on label set {cal['label_set_sha256'][:12]}",
        f"  units {counts['units']} from {counts['labels']} labels: scored {counts['scored']} "
        f"(each pair once), indeterminate {counts['indeterminate']}; excluded: {excluded}",
        f"  confusion (positive = fail): tp {cal['tp']}, fp {cal['fp']}, tn {cal['tn']}, "
        f"fn {cal['fn']}",
        f"  TPR {_num(cal['tpr'])} (one-sided lower bound {_num(bounds['tpr_lower_bound'])} at "
        f"{pct}), TNR {_num(cal['tnr'])} (lower bound {_num(bounds['tnr_lower_bound'])})",
        f"  Gwet's AC1 {_num(cal['gwet_ac1'])}; reviewer ceiling "
        f"{_num(cal['reviewer_ceiling_ac1'])} over {bounds['reviewer_pairs']} shared units; "
        f"test-retest {_num(cal['test_retest_ac1'])} over {bounds['retest_pairs']} re-labelled "
        "anchors",
        f"  anchor items: {anchors} ({cal['anchor_set_version'][:19]})",
        f"  false-revert rate: {revert['overturned']} overturned of {revert['reviewed']} "
        f"reviewed reverts ({_num(revert['rate'])}), sample size {revert['sample_size']}",
        f"  proposed floors: sample size {floors['sample_size']}, {floors['positives']} "
        f"positives, {floors['negatives']} negatives, TPR floor {_num(floors['tpr_floor'])}, "
        f"TNR floor {_num(floors['tnr_floor'])} at {pct}",
        f"    {floors['status']}",
        (
            f"  source: {data['source']['runs']} verified recorded runs; signed and stored"
            if data["source"]["stored"]
            else "  source: a verdicts file; not stored, so it cannot let the judge block"
        ),
        "  blocking: " + ("allowed" if blocking["allowed"] else "refused"),
    ]
    lines += [f"    - {why}" for why in blocking["refusals"]]
    return "\n".join(lines)
