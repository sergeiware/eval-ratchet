"""Skill activation (precision, recall, F1) and passive-vs-active uplift reporting.

Compares a baseline arm (no skill or passive context) against a candidate arm (active skill)
on the same cases. Distinguishes genuine uplift, regression, discriminative no-uplift, and
ceiling-saturated "cannot-tell" outcomes so saturated cases never trigger a false deletion.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from togi.records import RoundRecord
from togi.store import Store

UpliftVerdict = Literal["uplift", "no-uplift", "regression", "cannot-tell"]


@dataclass(frozen=True)
class ActivationMetrics:
    tp: int
    fp: int
    tn: int
    fn: int
    precision: float | None
    recall: float | None
    f1: float | None
    false_trigger_rate: float | None


@dataclass(frozen=True)
class CaseSkillSummary:
    case_id: str
    expect_trigger: bool
    baseline_passes: int
    baseline_trials: int
    candidate_passes: int
    candidate_trials: int
    baseline_rate: float | None
    candidate_rate: float | None
    uplift: float | None
    triggered_trials: int
    evaluated_trigger_trials: int


@dataclass(frozen=True)
class SkillReport:
    baseline_run_id: str
    candidate_run_id: str
    skill_name: str | None
    verdict: UpliftVerdict
    reason: str
    ceiling_threshold: float
    min_uplift: float
    positive_baseline_rate: float | None
    positive_candidate_rate: float | None
    positive_uplift: float | None
    negative_baseline_rate: float | None
    negative_candidate_rate: float | None
    negative_delta: float | None
    activation: ActivationMetrics
    cases: list[CaseSkillSummary]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _safe_div(num: float, den: float) -> float | None:
    return None if den == 0 else num / den


def detect_skill_triggered(
    record: RoundRecord,
    transcript_path: Path | None = None,
    skill_name: str | None = None,
) -> bool | None:
    """Determine whether the target skill activated during a candidate trial.

    Checks (1) a grader result with type ``skill_triggered``, then (2) a JSONL transcript for a
    ``Skill`` tool call (matching ``skill_name`` when given) or a read of ``SKILL.md``.
    Returns ``None`` when neither source is present.
    """
    for g in record.grader_results:
        if g.type == "skill_triggered" and g.passed is not None:
            return bool(g.passed)

    if transcript_path is None or not transcript_path.is_file():
        return None

    target = skill_name.lower() if skill_name else None
    try:
        lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    saw_structured = False
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        saw_structured = True
        if _event_triggered_skill(event, target):
            return True
    return False if saw_structured else None


def _event_triggered_skill(event: dict[str, Any], target: str | None) -> bool:
    blocks = _extract_tool_uses(event)
    for block in blocks:
        name = str(block.get("name") or "")
        inp = block.get("input") or {}
        if not isinstance(inp, dict):
            inp = {}
        if name == "Skill":
            called = str(inp.get("skill") or inp.get("name") or "").lower()
            if target is None or target in called:
                return True
        if name in ("Read", "read_file", "view_file"):
            path_val = str(inp.get("file_path") or inp.get("path") or inp.get("Path") or "")
            if path_val.endswith("SKILL.md") and (
                target is None or f"/{target}/" in path_val.lower()
            ):
                return True
    return False


def _extract_tool_uses(obj: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        if obj.get("type") == "tool_use" and "name" in obj:
            found.append(obj)
        for v in obj.values():
            found.extend(_extract_tool_uses(v))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_extract_tool_uses(item))
    return found


def compute_activation(
    expectations: list[tuple[bool, bool]],
) -> ActivationMetrics:
    """Compute precision, recall, F1, and false-trigger rate from (expected, actual) pairs."""
    tp = sum(1 for exp, act in expectations if exp and act)
    fp = sum(1 for exp, act in expectations if not exp and act)
    tn = sum(1 for exp, act in expectations if not exp and not act)
    fn = sum(1 for exp, act in expectations if exp and not act)
    precision = _safe_div(tp, tp + fp)
    recall = _safe_div(tp, tp + fn)
    f1 = (
        None
        if precision is None or recall is None or (precision + recall) == 0
        else 2.0 * precision * recall / (precision + recall)
    )
    false_trigger_rate = _safe_div(fp, fp + tn)
    return ActivationMetrics(
        tp=tp,
        fp=fp,
        tn=tn,
        fn=fn,
        precision=precision,
        recall=recall,
        f1=f1,
        false_trigger_rate=false_trigger_rate,
    )


def evaluate_skill_runs(
    baseline_records: list[RoundRecord],
    candidate_records: list[RoundRecord],
    *,
    baseline_run_id: str,
    candidate_run_id: str,
    negative_cases: set[str] | None = None,
    skill_name: str | None = None,
    trigger_map: dict[tuple[str, int], bool | None] | None = None,
    ceiling_threshold: float = 0.95,
    min_uplift: float = 0.0,
) -> SkillReport:
    """Compare baseline (no skill / passive) vs candidate (active skill) records."""
    neg = negative_cases or set()
    tmap = trigger_map or {}

    base_by_case: dict[str, list[RoundRecord]] = {}
    cand_by_case: dict[str, list[RoundRecord]] = {}
    for rec in baseline_records:
        base_by_case.setdefault(rec.case_id, []).append(rec)
    for rec in candidate_records:
        cand_by_case.setdefault(rec.case_id, []).append(rec)

    all_case_ids = sorted(set(base_by_case) | set(cand_by_case))
    case_summaries: list[CaseSkillSummary] = []
    trigger_pairs: list[tuple[bool, bool]] = []

    pos_base_pass = pos_base_tot = 0
    pos_cand_pass = pos_cand_tot = 0
    neg_base_pass = neg_base_tot = 0
    neg_cand_pass = neg_cand_tot = 0

    for cid in all_case_ids:
        expect_trigger = cid not in neg
        b_recs = base_by_case.get(cid, [])
        c_recs = cand_by_case.get(cid, [])
        bp = sum(1 for r in b_recs if r.outcome == "pass")
        bt = len(b_recs)
        cp = sum(1 for r in c_recs if r.outcome == "pass")
        ct = len(c_recs)
        b_rate = _safe_div(bp, bt)
        c_rate = _safe_div(cp, ct)
        uplift = None if b_rate is None or c_rate is None else c_rate - b_rate

        trig_yes = 0
        trig_eval = 0
        for r in c_recs:
            trig = tmap.get((r.case_id, r.trial))
            if trig is None:
                trig = detect_skill_triggered(r, None, skill_name)
            if trig is not None:
                trig_eval += 1
                if trig:
                    trig_yes += 1
                trigger_pairs.append((expect_trigger, trig))

        if expect_trigger:
            pos_base_pass += bp
            pos_base_tot += bt
            pos_cand_pass += cp
            pos_cand_tot += ct
        else:
            neg_base_pass += bp
            neg_base_tot += bt
            neg_cand_pass += cp
            neg_cand_tot += ct

        case_summaries.append(
            CaseSkillSummary(
                case_id=cid,
                expect_trigger=expect_trigger,
                baseline_passes=bp,
                baseline_trials=bt,
                candidate_passes=cp,
                candidate_trials=ct,
                baseline_rate=b_rate,
                candidate_rate=c_rate,
                uplift=uplift,
                triggered_trials=trig_yes,
                evaluated_trigger_trials=trig_eval,
            )
        )

    pos_b_rate = _safe_div(pos_base_pass, pos_base_tot)
    pos_c_rate = _safe_div(pos_cand_pass, pos_cand_tot)
    pos_uplift = None if pos_b_rate is None or pos_c_rate is None else pos_c_rate - pos_b_rate

    neg_b_rate = _safe_div(neg_base_pass, neg_base_tot)
    neg_c_rate = _safe_div(neg_cand_pass, neg_cand_tot)
    neg_delta = None if neg_b_rate is None or neg_c_rate is None else neg_c_rate - neg_b_rate

    verdict, reason = _decide_verdict(
        pos_b_rate=pos_b_rate,
        pos_uplift=pos_uplift,
        neg_delta=neg_delta,
        ceiling_threshold=ceiling_threshold,
        min_uplift=min_uplift,
    )

    return SkillReport(
        baseline_run_id=baseline_run_id,
        candidate_run_id=candidate_run_id,
        skill_name=skill_name,
        verdict=verdict,
        reason=reason,
        ceiling_threshold=ceiling_threshold,
        min_uplift=min_uplift,
        positive_baseline_rate=pos_b_rate,
        positive_candidate_rate=pos_c_rate,
        positive_uplift=pos_uplift,
        negative_baseline_rate=neg_b_rate,
        negative_candidate_rate=neg_c_rate,
        negative_delta=neg_delta,
        activation=compute_activation(trigger_pairs),
        cases=case_summaries,
    )


def _decide_verdict(
    *,
    pos_b_rate: float | None,
    pos_uplift: float | None,
    neg_delta: float | None,
    ceiling_threshold: float,
    min_uplift: float,
) -> tuple[UpliftVerdict, str]:
    if pos_b_rate is None or pos_uplift is None:
        return "cannot-tell", "missing paired positive-trigger trials in baseline or candidate"
    if neg_delta is not None and neg_delta < 0:
        return "regression", f"negative-trigger control cases regressed ({neg_delta:+.1%})"
    if pos_uplift < 0:
        return "regression", f"candidate regressed on positive-trigger cases ({pos_uplift:+.1%})"
    if pos_b_rate >= ceiling_threshold and pos_uplift <= min_uplift:
        return (
            "cannot-tell",
            f"baseline saturated at ceiling ({pos_b_rate:.1%} >= {ceiling_threshold:.1%}); "
            "add discriminative cases where baseline fails before retiring the skill",
        )
    if pos_uplift > min_uplift:
        return "uplift", f"candidate improved positive-trigger pass rate by {pos_uplift:+.1%}"
    return (
        "no-uplift",
        f"discriminative baseline ({pos_b_rate:.1%}) with no uplift ({pos_uplift:+.1%})",
    )


def build_skill_report(
    store: Store,
    baseline_run_id: str,
    candidate_run_id: str,
    *,
    negative_cases: set[str] | None = None,
    skill_name: str | None = None,
    ceiling_threshold: float = 0.95,
    min_uplift: float = 0.0,
) -> SkillReport:
    """Load two runs from a togi Store and build a SkillReport including transcript triggers."""
    base_records = store.read_records(baseline_run_id)
    cand_records = store.read_records(candidate_run_id)
    trigger_map: dict[tuple[str, int], bool | None] = {}
    for rec in cand_records:
        tpath = store.transcript_path(candidate_run_id, rec.case_id, rec.trial)
        trigger_map[(rec.case_id, rec.trial)] = detect_skill_triggered(rec, tpath, skill_name)
    return evaluate_skill_runs(
        base_records,
        cand_records,
        baseline_run_id=baseline_run_id,
        candidate_run_id=candidate_run_id,
        negative_cases=negative_cases,
        skill_name=skill_name,
        trigger_map=trigger_map,
        ceiling_threshold=ceiling_threshold,
        min_uplift=min_uplift,
    )


def _fmt_pct(val: float | None) -> str:
    return "n/a" if val is None else f"{val:.1%}"


def render_skill_report(report: SkillReport) -> str:
    """Render a SkillReport as plain markdown."""
    act = report.activation
    lines = [
        f"### Skill uplift report: {report.verdict}",
        "",
        f"Reason: {report.reason}.",
        f"Baseline `{report.baseline_run_id}`, candidate `{report.candidate_run_id}`"
        + (f", skill `{report.skill_name}`." if report.skill_name else "."),
        "",
        "#### Summary",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Positive-trigger baseline pass rate | {_fmt_pct(report.positive_baseline_rate)} |",
        f"| Positive-trigger candidate pass rate | {_fmt_pct(report.positive_candidate_rate)} |",
        f"| Positive-trigger uplift | {_fmt_pct(report.positive_uplift)} |",
        f"| Negative-control delta | {_fmt_pct(report.negative_delta)} |",
        f"| Trigger precision (TP={act.tp}, FP={act.fp}) | {_fmt_pct(act.precision)} |",
        f"| Trigger recall (TP={act.tp}, FN={act.fn}) | {_fmt_pct(act.recall)} |",
        f"| Trigger F1 | {_fmt_pct(act.f1)} |",
        f"| False-trigger rate (FP={act.fp}, TN={act.tn}) | {_fmt_pct(act.false_trigger_rate)} |",
        "",
        "#### Per-case breakdown",
        "",
        "| Case | Control | Baseline | Candidate | Uplift | Triggered |",
        "|---|---|---|---|---|---|",
    ]
    for c in report.cases:
        kind = "positive" if c.expect_trigger else "negative"
        trig = (
            f"{c.triggered_trials}/{c.evaluated_trigger_trials}"
            if c.evaluated_trigger_trials
            else "n/a"
        )
        lines.append(
            f"| `{c.case_id}` | {kind} | {c.baseline_passes}/{c.baseline_trials} | "
            f"{c.candidate_passes}/{c.candidate_trials} | {_fmt_pct(c.uplift)} | {trig} |"
        )
    return "\n".join(lines) + "\n"
