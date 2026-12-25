"""Keep or revert: a candidate run against its baseline, case by case (design D-7, Phase 2).

The comparator refuses two runs unless their suite, split, case set, trial count and plugin arm
are equal, every case's comparability key is equal outside the candidate's one declared
dimension, and that dimension does differ. Each run's membership must be unique and complete:
one record per case and trial. The baseline is the most recent kept run with the same suite,
case-set hash, trial count and normalized key; `latest` selects it, and a named baseline that is
not it is refused.

A case that passed every baseline trial and not every candidate trial is a suspected regression,
and the reverse a suspected improvement. A case whose pass count moved otherwise is changed, not
decisive, and stays out of the verdict. A suspected regression returns hold-for-confirmation
until fresh runs of both arms settle it. The confirmation plan belongs to the arms key, the
identity of the two arms across reruns of either (`arms_key`): the first comparison that
suspects a case fixes the trials per arm, the maximum number of `compare --confirm` attempts
and the bound confidence that keeps the false-confirmation rate per case within
`1 - confidence` over every allowed attempt, and every planned case stays suspected in each
later comparison of the same arms until it settles. A case is confirmed when any counted
attempt's candidate one-sided Clopper-Pearson lower bound on failure rate exceeds the
baseline's upper bound (an improvement symmetrically), and cleared only when every allowed
attempt ran it without confirming it. An attempt past the cap is refused before anything is
written. A confirmed regression returns revert.

After a keep, a leave-one-out ablation decides each clause; the keep is `keep-provisional`,
never promotable, while a clause is undecided, and while a clause is dead until the candidate
without the dead clauses (`[ablation] reduced`, pinned when it first runs) keeps against the
same baseline and its negative control.
"""

from __future__ import annotations

import re
import secrets
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from togi import anchors, waivers
from togi.bounds import failure_rate_lower_bound, failure_rate_upper_bound
from togi.config import Config
from togi.engine import (
    execute_round,
    execute_runs,
    key_differences,
    normalized_key,
    prepare_round,
    prepare_run,
    resolve_harness_commit,
)
from togi.errors import (
    ConfirmationCapReached,
    DraftRefused,
    KeyMismatch,
    Refusal,
    TogiError,
)
from togi.records import (
    NON_PROMOTABLE_VERDICTS,
    AblationEntry,
    ArmCounts,
    CaseCounts,
    Comparison,
    ComparisonRefusal,
    ConfirmationPlan,
    NegativeControl,
    Reduction,
    ReductionPin,
    RoundRecord,
    SuiteRun,
    canonical_json,
    sha256_text,
)
from togi.report import load as load_comparison
from togi.store import Store

LATEST = "latest"
ADVISORY = "advisory"
VERDICT_EXIT = {
    "keep": 0,
    "keep-with-waiver": 0,
    "hold-for-confirmation": 3,
    "waiver-pending": 3,
    "keep-provisional": 3,
    "revert": 4,
    "advisory": 0,
}
KEEPS = ("keep", "keep-with-waiver")
RUN_STATE = {"keep": "kept", "keep-with-waiver": "kept", "revert": "reverted"}
RUN_FIELDS = ("suite", "split", "case_set_sha256", "trial_count", "plugin_arm")
MARK_FIELDS = ("marked_useful_by", "marked_useful_at", "marked_useful_reason")
NIGHTLY_USEFUL_ROUNDS = 2
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


@dataclass(frozen=True)
class Arm:
    """A finished run whose records join uniquely by case and trial."""

    run: SuiteRun
    by_case: dict[str, list[RoundRecord]]
    keys: dict[str, dict[str, Any]]

    def passes(self, case_id: str) -> int:
        return sum(1 for r in self.by_case[case_id] if r.outcome == "pass")

    def trials(self, case_id: str) -> int:
        return len(self.by_case[case_id])


def comparison_id(baseline_run_id: str, candidate_run_id: str) -> str:
    return f"{baseline_run_id}__{candidate_run_id}"


def load_arm(store: Store, run_id: str, role: str) -> Arm:
    """Load a finished run, verify its chain, and join its records by case and trial. A
    draft run is refused."""
    run = store.read_suite_run(run_id)
    store.refuse_draft(run_id, role)
    if run.state in ("running", "invalid"):
        raise Refusal(f"{role} run {run_id} is {run.state}; only a finished run is compared")
    store.verify(run_id)
    by_case: dict[str, list[RoundRecord]] = defaultdict(list)
    for rec in store.read_records(run_id):
        by_case[rec.case_id].append(rec)
    problems: list[str] = []
    keys: dict[str, dict[str, Any]] = {}
    expected = set(range(1, run.trial_count + 1))
    for case_id, recs in sorted(by_case.items()):
        trials = Counter(r.trial for r in recs)
        duplicated = sorted(t for t, n in trials.items() if n > 1)
        missing = sorted(expected - set(trials))
        extra = sorted(set(trials) - expected)
        if duplicated:
            problems.append(f"{role} {case_id}: trial(s) {duplicated} recorded more than once")
        if missing:
            problems.append(f"{role} {case_id}: trial(s) {missing} missing")
        if extra:
            problems.append(f"{role} {case_id}: trial(s) {extra} beyond the run's trial count")
        distinct = {canonical_json(r.comparability_key.model_dump(mode="json")) for r in recs}
        if len(distinct) > 1:
            problems.append(f"{role} {case_id}: its trials carry different comparability keys")
        keys[case_id] = recs[0].comparability_key.model_dump(mode="json")
    for case_id in sorted(set(run.case_ids) - set(by_case)):
        problems.append(f"{role} {case_id}: no records for a case the run was launched over")
    for case_id in sorted(set(by_case) - set(run.case_ids)):
        problems.append(f"{role} {case_id}: records for a case the run was not launched over")
    if not by_case:
        problems.append(f"{role} run {run_id} has no records")
    if problems:
        raise KeyMismatch(
            f"{role} run {run_id}: membership is not one record per case and trial: "
            + "; ".join(problems),
            details={"differences": problems},
        )
    ordered = {c: sorted(rs, key=lambda r: r.trial) for c, rs in sorted(by_case.items())}
    return Arm(run=run, by_case=ordered, keys=keys)


def plugin_delta(base: Arm, cand: Arm) -> bool:
    """The baseline is the candidate's own no-plugin arm: the plugin's with-without delta."""
    return base.run.control_of == cand.run.run_id


def differences(base: Arm, cand: Arm) -> tuple[list[str], list[str]]:
    """Return (problems, key fields that differ). Any problem refuses the comparison.

    For a plugin delta the plugin arm is the dimension, so every key field must be equal.
    """
    delta = plugin_delta(base, cand)
    dim = None if delta else cand.run.candidate_dimension
    problems: list[str] = []
    if not delta and (cand.run.arm != "candidate" or dim is None):
        problems.append(f"run {cand.run.run_id} is not a candidate-arm run")
    for name in RUN_FIELDS:
        if delta and name == "plugin_arm":
            continue
        b, c = getattr(base.run, name), getattr(cand.run, name)
        if b != c:
            problems.append(f"{name}: baseline {b!r}, candidate {c!r}")
    only_base = sorted(set(base.keys) - set(cand.keys))
    only_cand = sorted(set(cand.keys) - set(base.keys))
    if only_base:
        problems.append(f"case(s) only in the baseline: {', '.join(only_base)}")
    if only_cand:
        problems.append(f"case(s) only in the candidate: {', '.join(only_cand)}")
    for arm, role in ((base, "baseline"), (cand, "candidate")):
        broken: dict[str, list[str]] = defaultdict(list)
        for case_id, key in sorted(arm.keys.items()):
            for grader_type in anchors.not_comparable(key.get("anchor_set_version")):
                broken[grader_type].append(case_id)
        for grader_type, cases in sorted(broken.items()):
            problems.append(
                f"{role} run {arm.run.run_id} is not comparable: grader {grader_type!r} failed "
                f"its anchor set (case(s) {', '.join(cases)})"
            )
    differing: set[str] = set()
    outside: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for case_id in sorted(set(base.keys) & set(cand.keys)):
        b_key, c_key = base.keys[case_id], cand.keys[case_id]
        for field in key_differences(b_key, c_key):
            differing.add(field)
            if field != dim:
                pair = (field, repr(b_key.get(field)), repr(c_key.get(field)))
                outside[pair].append(case_id)
    for (field, b, c), cases in sorted(outside.items()):
        problems.append(
            f"{field} differs outside the candidate dimension: baseline {b}, candidate {c} "
            f"(case(s) {', '.join(cases)})"
        )
    if not delta and dim is not None and dim not in differing and not problems:
        problems.append(f"the runs do not differ in their candidate dimension {dim!r}")
    return problems, sorted(differing)


def stored_runs(store: Store) -> Iterator[SuiteRun]:
    """Every SuiteRun in the store that loads."""
    for run_id in store.run_ids():
        try:
            yield store.read_suite_run(run_id)
        except TogiError:
            continue


def require_comparable(base: Arm, cand: Arm) -> list[str]:
    """Refuse, naming every difference, unless the runs are comparable; return the key diff."""
    problems, key_diff = differences(base, cand)
    if problems:
        raise KeyMismatch(
            "the runs are not comparable: " + "; ".join(problems),
            details={"differences": problems},
        )
    return key_diff


def _eligible(run: SuiteRun, cand: SuiteRun) -> bool:
    """A kept run, or a complete baseline-arm round, of the candidate's own shape, finished
    before the candidate started."""
    if run.run_id == cand.run_id or run.purpose != "round" or run.control_of is not None:
        return False
    if not (run.state == "kept" or (run.arm == "baseline" and run.state == "complete")):
        return False
    if (run.ended_at or run.started_at) > cand.started_at:
        return False
    return all(getattr(run, n) == getattr(cand, n) for n in RUN_FIELDS)


def _recency(run: SuiteRun) -> tuple[datetime, str]:
    return (run.ended_at or run.started_at, run.run_id)


def eligible_baselines(store: Store, cand: Arm) -> list[SuiteRun]:
    """Every run that may be the candidate's baseline, most recent first."""
    dim = cand.run.candidate_dimension
    want = normalized_key(cand.keys, dim)
    found: list[SuiteRun] = []
    for run in stored_runs(store):
        if not _eligible(run, cand.run) or store.is_draft(run.run_id):
            continue
        keys = {
            r.case_id: r.comparability_key.model_dump(mode="json")
            for r in store.read_records(run.run_id)
        }
        if normalized_key(keys, dim) == want:
            found.append(run)
    return sorted(found, key=_recency, reverse=True)


def select_baseline(store: Store, cand: Arm, requested: str) -> Arm:
    """The most recent kept baseline; a named one is refused unless it is that run."""
    eligible = eligible_baselines(store, cand)
    if requested == LATEST:
        if not eligible:
            raise Refusal(
                f"no kept baseline for {cand.run.run_id}: none has its suite, case set, trial "
                "count and normalized key"
            )
        return load_arm(store, eligible[0].run_id, "baseline")
    base = load_arm(store, requested, "baseline")
    require_comparable(base, cand)
    if plugin_delta(base, cand):
        return base
    if not _eligible(base.run, cand.run):
        raise Refusal(
            f"baseline {requested} is a {base.run.state} {base.run.arm}-arm "
            f"{base.run.purpose} run; a baseline is a kept run or a complete baseline round"
        )
    if eligible and eligible[0].run_id != requested:
        raise Refusal(
            f"{eligible[0].run_id} is a more recent kept baseline than {requested}; "
            "compare against it, or pass latest"
        )
    return base


def counts(base: Arm, cand: Arm, case_id: str, **extra: Any) -> CaseCounts:
    return CaseCounts(
        case_id=case_id,
        baseline_passes=base.passes(case_id),
        baseline_trials=base.trials(case_id),
        candidate_passes=cand.passes(case_id),
        candidate_trials=cand.trials(case_id),
        **extra,
    )


def classify(base: Arm, cand: Arm) -> dict[str, list[CaseCounts]]:
    """The four lists. Regressions and improvements start as suspected."""
    lists: dict[str, list[CaseCounts]] = {
        "regressions": [],
        "improvements": [],
        "unchanged": [],
        "changed_not_decisive": [],
    }
    for case_id in sorted(base.by_case):
        bp, bk = base.passes(case_id), base.trials(case_id)
        cp, ck = cand.passes(case_id), cand.trials(case_id)
        if bp == bk and cp < ck:
            lists["regressions"].append(counts(base, cand, case_id, status="suspected"))
        elif cp == ck and bp < bk:
            lists["improvements"].append(counts(base, cand, case_id, status="suspected"))
        elif bp == cp:
            lists["unchanged"].append(counts(base, cand, case_id))
        else:
            lists["changed_not_decisive"].append(counts(base, cand, case_id))
    return lists


def regression_confirmed(
    base_failures: int, base_k: int, cand_failures: int, cand_k: int, confidence: float
) -> bool:
    """The candidate's lower bound on failure rate exceeds the baseline's upper bound."""
    return failure_rate_lower_bound(cand_failures, cand_k, confidence) > failure_rate_upper_bound(
        base_failures, base_k, confidence
    )


def improvement_confirmed(
    base_failures: int, base_k: int, cand_failures: int, cand_k: int, confidence: float
) -> bool:
    """The candidate's upper bound on failure rate is below the baseline's lower bound."""
    return failure_rate_upper_bound(cand_failures, cand_k, confidence) < failure_rate_lower_bound(
        base_failures, base_k, confidence
    )


@dataclass(frozen=True)
class Attempt:
    """One `compare --confirm` launch; `pair` is its (baseline, candidate) arms once both
    completed, else None."""

    attempt_id: str
    pair: tuple[Arm, Arm] | None


def apply_confirmation(
    lists: dict[str, list[CaseCounts]], attempts: list[Attempt], plan: ConfirmationPlan
) -> None:
    """Confirm or clear each suspected case from the counted attempts that ran it.

    A case is confirmed when any completed attempt that ran it confirms it at the plan's bound
    confidence, with that attempt's counts. It is cleared, moving to changed, not decisive, only
    when as many completed attempts as the plan allows ran it without confirming it; until then
    it stays suspected with the latest such attempt's counts.
    """
    pairs = [a.pair for a in attempts if a.pair is not None]
    rules = {"regressions": regression_confirmed, "improvements": improvement_confirmed}
    for name, rule in rules.items():
        kept: list[CaseCounts] = []
        for entry in lists[name]:
            c = entry.case_id
            seen: list[tuple[bool, ArmCounts]] = []
            for b, k in pairs:
                if c not in b.by_case or c not in k.by_case:
                    continue
                conf = ArmCounts(
                    baseline_passes=b.passes(c),
                    baseline_trials=b.trials(c),
                    candidate_passes=k.passes(c),
                    candidate_trials=k.trials(c),
                )
                hit = rule(
                    conf.baseline_trials - conf.baseline_passes,
                    conf.baseline_trials,
                    conf.candidate_trials - conf.candidate_passes,
                    conf.candidate_trials,
                    plan.bound_confidence,
                )
                seen.append((hit, conf))
            confirming = next((conf for hit, conf in seen if hit), None)
            if confirming is not None:
                confirmed = {"status": "confirmed", "confirmation": confirming}
                kept.append(entry.model_copy(update=confirmed))
            elif len(seen) >= plan.max_attempts:
                cleared = {"status": "not-confirmed", "confirmation": seen[-1][1]}
                lists["changed_not_decisive"].append(entry.model_copy(update=cleared))
            else:
                last = seen[-1][1] if seen else None
                kept.append(entry.model_copy(update={"confirmation": last}))
        lists[name] = kept
    lists["changed_not_decisive"].sort(key=lambda e: e.case_id)


def suspected(lists: dict[str, list[CaseCounts]]) -> list[str]:
    return sorted(
        c.case_id
        for name in ("regressions", "improvements")
        for c in lists[name]
        if c.status == "suspected"
    )


def deterministic_failures(cand_confirmation: Arm) -> set[str]:
    """Cases with a confirmation trial that a deterministic grader failed, blocking or not.

    Determinism is the grader's kind, recorded per result; a judge a calibration lets block is
    still not deterministic.
    """
    return {
        case_id
        for case_id, recs in cand_confirmation.by_case.items()
        if any(g.deterministic and g.passed is False for r in recs for g in r.grader_results)
    }


def decide(
    lists: dict[str, list[CaseCounts]],
    split: str,
    waived: waivers.WaiverCheck,
    deterministic: set[str],
) -> tuple[str, bool, str | None]:
    """(verdict, promotable, waiver_ref) from the lists.

    A suspected regression holds the verdict. Confirmed regressions revert, unless waivers that
    validate cover every one of them (keep-with-waiver) or a waiver is filed that does not
    (waiver-pending). A waived regression a deterministic grader caught (AD-5), or any waived
    regression on the sealed split, leaves the candidate not promotable.
    """
    regressions = lists["regressions"]
    if any(c.status == "suspected" for c in regressions):
        return "hold-for-confirmation", False, None
    confirmed = {c.case_id for c in regressions if c.status == "confirmed"}
    if not confirmed:
        return "keep", True, None
    if confirmed <= waived.covered:
        promotable = split != "sealed" and not confirmed & deterministic
        return "keep-with-waiver", promotable, ",".join(waived.refs)
    if waived.filed:
        return "waiver-pending", False, None
    return "revert", False, None


def arms_key(base: Arm, cand: Arm) -> str:
    """The identity of the two arms across reruns of either: the suite, split, case set and
    plugin arm, the candidate dimension, the normalized comparability key, and each arm's
    values in that dimension. Run ids are not part of it, so running the candidate again on the
    same value meets the same confirmation plan, attempts, ablation and reduction."""
    delta = plugin_delta(base, cand)
    dim = "plugin_arm" if delta else cand.run.candidate_dimension or ""

    def values(arm: Arm) -> list[str]:
        if delta:
            return [str(arm.run.plugin_arm)]
        return sorted({str(key.get(dim)) for key in arm.keys.values()})

    identity = {
        "suite": cand.run.suite,
        "split": cand.run.split,
        "case_set_sha256": cand.run.case_set_sha256,
        "plugin_arm": None if delta else cand.run.plugin_arm,
        "dimension": dim,
        "normalized_key": normalized_key(cand.keys, None if delta else dim),
        "baseline": values(base),
        "candidate": values(cand),
    }
    return sha256_text(canonical_json(identity))


def plan_confirmation(
    cfg: Config, key: str, regressions: list[str], improvements: list[str]
) -> ConfirmationPlan:
    """The preregistered confirmation for an arms key's suspected cases, from the config now.

    Bonferroni over the two one-sided bounds of each of the `m` allowed attempts: each bound at
    `1 - (1 - confidence) / (2m)`, so a case with no real change is confirmed in any attempt with
    probability at most `1 - confidence`.
    """
    m = cfg.compare.max_confirmation_attempts
    confidence = cfg.compare.confidence
    return ConfirmationPlan(
        arms_key=key,
        regression_case_ids=sorted(regressions),
        improvement_case_ids=sorted(improvements),
        trials_per_arm=cfg.compare.confirm_trials,
        max_attempts=m,
        confidence=confidence,
        bound_confidence=1 - (1 - confidence) / (2 * m),
        planned_at=datetime.now(UTC),
    )


def stored_plan(store: Store, key: str) -> ConfirmationPlan | None:
    """The plan the arms key already fixed; one that does not load is refused."""
    path = store.plan_path(key)
    if not path.is_file():
        return None
    try:
        return ConfirmationPlan.model_validate_json(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise Refusal(f"confirmation plan {path.name} does not load: {exc}") from exc


def _carry_planned(
    lists: dict[str, list[CaseCounts]], plan: ConfirmationPlan, base: Arm, cand: Arm
) -> None:
    """Keep every planned case suspected in its planned direction, whatever this pair's
    discovery counts say, so a rerun of either arm cannot settle it without confirmation."""
    for name, planned in (
        ("regressions", plan.regression_case_ids),
        ("improvements", plan.improvement_case_ids),
    ):
        listed = {e.case_id for e in lists[name]}
        for case_id in planned:
            if case_id in listed or case_id not in base.by_case:
                continue
            for other in ("unchanged", "changed_not_decisive"):
                lists[other] = [e for e in lists[other] if e.case_id != case_id]
            lists[name].append(counts(base, cand, case_id, status="suspected"))
        lists[name].sort(key=lambda e: e.case_id)


def _amended(
    cfg: Config, key: str, plan: ConfirmationPlan | None, lists: dict[str, list[CaseCounts]]
) -> ConfirmationPlan:
    """The plan with every case this pair suspects; a new plan when there was none."""
    regressions = sorted({e.case_id for e in lists["regressions"]})
    improvements = sorted({e.case_id for e in lists["improvements"]})
    if plan is None:
        return plan_confirmation(cfg, key, regressions, improvements)
    update = {
        "regression_case_ids": sorted({*plan.regression_case_ids, *regressions}),
        "improvement_case_ids": sorted({*plan.improvement_case_ids, *improvements}),
    }
    return plan.model_copy(update=update)


def _confirmation(
    cfg: Config, store: Store, key: str, base: Arm, cand: Arm
) -> tuple[dict[str, list[CaseCounts]], ConfirmationPlan | None, list[Attempt]]:
    """The four lists after the arms key's plan and attempts have decided what they can."""
    lists = classify(base, cand)
    plan = stored_plan(store, key)
    if plan is not None:
        _carry_planned(lists, plan, base, cand)
    if not suspected(lists):
        return lists, plan, []
    plan = _amended(cfg, key, plan, lists)
    attempts = confirmation_attempts(store, key, base, cand, plan)
    apply_confirmation(lists, attempts, plan)
    return lists, plan, attempts


def _attempt_pair(
    store: Store, runs: list[SuiteRun], base: Arm, cand: Arm
) -> tuple[Arm, Arm] | None:
    """The attempt's two completed arms, checked to reproduce their originals' keys; None until
    both completed."""
    done = [r for r in runs if r.state == "complete"]
    found: tuple[SuiteRun, SuiteRun] | None = None
    if plugin_delta(base, cand):
        siblings = {r.control_of: r for r in done if r.control_of}
        found = next(
            ((siblings[m.run_id], m) for m in done if not m.control_of and m.run_id in siblings),
            None,
        )
    else:
        arms = {r.arm: r for r in done if r.control_of is None}
        if len(arms) == 2:
            found = (arms["baseline"], arms["candidate"])
    if found is None:
        return None
    pair = (
        load_arm(store, found[0].run_id, "baseline confirmation"),
        load_arm(store, found[1].run_id, "candidate confirmation"),
    )
    for conf, original in zip(pair, (base, cand), strict=True):
        for case_id, key in conf.keys.items():
            diff = key_differences(original.keys.get(case_id, {}), key)
            if diff:
                raise KeyMismatch(
                    f"confirmation run {conf.run.run_id} does not reproduce its arm: case "
                    f"{case_id} differs in {', '.join(diff)}",
                    details={"differences": [f"{case_id}: {f}" for f in diff]},
                )
    return pair


def confirmation_attempts(
    store: Store, key: str, base: Arm, cand: Arm, plan: ConfirmationPlan
) -> list[Attempt]:
    """Every `--confirm` attempt launched for these arms, under any run ids, in launch order, up
    to the plan's cap. An attempt counts once launched, whether or not it completed; one past
    the cap (which `compare` never launches) is ignored."""
    groups: dict[str, list[SuiteRun]] = defaultdict(list)
    for r in stored_runs(store):
        if r.purpose == "confirmation" and r.arms_key == key:
            groups[r.confirmation_attempt or r.control_of or r.run_id].append(r)
    order = sorted(groups, key=lambda a: (min(r.started_at for r in groups[a]), a))
    return [
        Attempt(a, _attempt_pair(store, groups[a], base, cand)) for a in order[: plan.max_attempts]
    ]


def launch_confirmation(
    cfg: Config, cid: str, base: Arm, cand: Arm, plan: ConfirmationPlan, cases: list[str]
) -> None:
    """Run both arms afresh over the unsettled cases, alternately, at the plan's trials per arm.

    Each arm is rebuilt from its recorded commit and artifact digest; a case whose key the
    current config would not reproduce refuses the launch before any trial starts. A plugin
    delta's two arms come from one launch per trial, so one run confirms both.
    """
    attempt = f"{cid}-{secrets.token_hex(4)}"
    tag = {"confirmation_attempt": attempt, "arms_key": plan.arms_key}
    if plugin_delta(base, cand):
        first = cand.keys[cases[0]]
        prep = prepare_run(
            cfg,
            cand.run.suite,
            cand.run.arm,
            cand.run.candidate_dimension,
            plan.trials_per_arm,
            cases,
            first["artifact_digest"],
            first["harness_commit"],
            purpose="confirmation",
            comparison_id=cid,
            full_case_set=True,
            expect_keys={c: cand.keys[c] for c in cases},
        )
        prep.run = prep.run.model_copy(update=tag)
        execute_runs([prep])
        return
    preps = []
    for arm, name, dimension in (
        (base, "baseline", None),
        (cand, "candidate", cand.run.candidate_dimension),
    ):
        first = arm.keys[cases[0]]
        preps.append(
            prepare_run(
                cfg,
                arm.run.suite,
                name,
                dimension,
                plan.trials_per_arm,
                cases,
                first["artifact_digest"],
                first["harness_commit"],
                purpose="confirmation",
                comparison_id=cid,
                full_case_set=True,
                expect_keys={c: arm.keys[c] for c in cases},
            )
        )
    for prep in preps:
        prep.run = prep.run.model_copy(update=tag)
    execute_runs(preps)


def _carry_review(store: Store, cid: str) -> dict[str, Any]:
    """Fields a person wrote on an earlier comparison of the same pair, kept across a re-run."""
    path = store.comparison_path(cid)
    if not path.is_file():
        return {}
    old = store.read_comparison(path)
    return old.model_dump(include={"review_outcome", "reviewed_by", "reviewed_at", *MARK_FIELDS})


def _write_verdict(store: Store, cmp: Comparison, cand: SuiteRun, *, state: bool = True) -> None:
    """Write the arms key's plan if it changed, the comparison, then the candidate's state;
    drop any refusal of the same pair.

    A plugin delta measures the plugin and decides no round, so it leaves the state alone, and
    so does the write that records a comparison's plan before its confirmation launches: the
    final verdict, after any ablation, sets the state.
    """
    plan = cmp.confirmation_plan
    if plan is not None and stored_plan(store, plan.arms_key) != plan:
        store.write_json(store.plan_path(plan.arms_key), plan)
    cid = cmp.comparison_id or ""
    store.write_json(store.comparison_path(cid), cmp)
    refusal = store.refusal_path(cid)
    if refusal.is_file():
        refusal.unlink()
    if cmp.candidate_dimension == "plugin_arm" or not state:
        return
    to = RUN_STATE.get(cmp.verdict, "complete")
    decided_by = cid if to != "complete" else None
    if (cand.state, cand.comparison_id) != (to, decided_by):
        store.write_suite_run(cand.model_copy(update={"state": to, "comparison_id": decided_by}))


def record_refusal(
    store: Store, baseline_run_id: str, candidate_run_id: str, exc: TogiError
) -> None:
    """Record why a comparison was refused and withdraw any verdict it had before.

    The pair's earlier comparison is moved aside, and so is the comparison that kept or
    reverted the candidate, read from its stored SuiteRun without trusting its records: a
    `latest` request that refuses before it chose a baseline still withdraws that verdict. The
    candidate's state returns to `complete`, so no keep or revert stands for a candidate that
    now refuses, and each withdrawn pair gets the refusal as its standing record.
    """
    if not (_SAFE_ID.match(baseline_run_id) and _SAFE_ID.match(candidate_run_id)):
        return
    cand = None
    if store.suite_run_path(candidate_run_id).is_file():
        try:
            cand = store.read_suite_run(candidate_run_id)
        except TogiError:
            cand = None
    decided = cand.comparison_id if cand and cand.state in ("kept", "reverted") else None
    pairs = {comparison_id(baseline_run_id, candidate_run_id)}
    if decided and _SAFE_ID.match(decided):
        pairs.add(decided)
    details = exc.details or {}
    for cid in sorted(pairs):
        base_id = cid.partition("__")[0]
        refusal = ComparisonRefusal(
            comparison_id=cid,
            baseline_run_id=None if base_id == LATEST else base_id,
            candidate_run_id=candidate_run_id,
            error=str(exc),
            exit_code=exc.exit_code,
            differences=[str(d) for d in details.get("differences", [])],
            refused_at=datetime.now(UTC),
        )
        store.write_json(store.refusal_path(cid), refusal)
        previous = store.comparison_path(cid)
        if previous.is_file():
            previous.replace(previous.with_name(f"{cid}.superseded.json"))
    if cand is not None and decided is not None:
        store.write_suite_run(cand.model_copy(update={"state": "complete", "comparison_id": None}))


SEVERITY = (
    "keep",
    "keep-with-waiver",
    "keep-provisional",
    "hold-for-confirmation",
    "waiver-pending",
    "revert",
)
ABLATION_DIMENSIONS = ("harness_commit", "artifact_digest")


def compare_runs(
    cfg: Config, baseline_run_id: str, candidate_run_id: str, confirm: bool = False
) -> Comparison:
    """Compare a candidate run with its baseline and write the Comparison.

    `baseline_run_id` may be `latest`. `confirm` launches what the verdict needs: the next
    attempt of the arms key's confirmation plan for a suspected case and, after a keep, the
    leave-one-out ablation of the configured clauses and the reduced candidate. A refusal writes
    a ComparisonRefusal for the pair and leaves no verdict for it; an attempt past the plan's cap
    is refused before anything is written, the negative control's comparison included.
    """
    store = Store(cfg.records_path)
    chosen = baseline_run_id
    try:
        cand = load_arm(store, candidate_run_id, "candidate")
        base = select_baseline(store, cand, baseline_run_id)
        chosen = base.run.run_id
        require_comparable(base, cand)
        control = None
        if is_advisory(cfg, base, cand):
            cmp, pending = _advisory(store, base, cand), []
        else:
            if confirm:
                _require_attempt_left(cfg, store, base, cand)
            if not plugin_delta(base, cand):
                control = negative_control(cfg, store, cand, confirm)
            cmp, pending = _assess(cfg, store, base, cand, control)
    except (ConfirmationCapReached, DraftRefused):
        raise
    except TogiError as exc:
        record_refusal(store, chosen, candidate_run_id, exc)
        raise
    if cmp.verdict == ADVISORY:
        _write_verdict(store, cmp, cand.run)
        return cmp
    if confirm and pending:
        cid = cmp.comparison_id or ""
        plan = cmp.confirmation_plan
        assert plan is not None
        _write_verdict(store, cmp, cand.run, state=False)
        try:
            launch_confirmation(cfg, cid, base, cand, plan, pending)
        except TogiError as exc:
            held = cmp.model_copy(update={"refusals": [*cmp.refusals, f"confirmation run: {exc}"]})
            store.write_json(store.comparison_path(cid), held)
            raise Refusal(
                f"{cid}: the confirmation run was refused, so the verdict stays "
                f"{cmp.verdict}: {exc}",
                details={"comparison_id": cid, "verdict": cmp.verdict},
            ) from exc
        try:
            cmp, _ = _assess(cfg, store, base, cand, control)
        except TogiError as exc:
            record_refusal(store, chosen, candidate_run_id, exc)
            raise
    cmp = ablation(cfg, store, cmp, base, cand, confirm)
    _write_verdict(store, cmp, cand.run)
    return cmp


def is_advisory(cfg: Config, base: Arm, cand: Arm) -> bool:
    """Whether the pair is advisory: either run or any of its signed records says so, or the
    config marks the suite advisory now. Any one of them is enough, so neither a config edit
    nor a cleared SuiteRun flag turns an advisory round into a keep or a revert."""
    configured = next((s for s in cfg.suites if s.name == cand.run.suite), None)
    if configured is not None and configured.advisory:
        return True
    return any(
        arm.run.advisory or any(r.advisory for recs in arm.by_case.values() for r in recs)
        for arm in (base, cand)
    )


def _advisory(store: Store, base: Arm, cand: Arm) -> Comparison:
    """An advisory suite's comparison: the four lists, reported as they stand, with verdict
    `advisory`. No confirmation plan, negative control, ablation or state change follows."""
    cid = comparison_id(base.run.run_id, cand.run.run_id)
    carried = _carry_review(store, cid)
    return Comparison(
        comparison_id=cid,
        baseline_run_id=base.run.run_id,
        candidate_run_id=cand.run.run_id,
        candidate_dimension="plugin_arm"
        if plugin_delta(base, cand)
        else cand.run.candidate_dimension or "",
        key_diff=require_comparable(base, cand),
        split=cand.run.split,
        arms_key=arms_key(base, cand),
        verdict=ADVISORY,
        promotable=False,
        confirmation_plan=None,
        confirmation_attempts=[],
        reduction=None,
        compared_at=datetime.now(UTC),
        **classify(base, cand),
        **carried,
        useful=bool(carried.get("marked_useful_by")),
    )


def _require_attempt_left(cfg: Config, store: Store, base: Arm, cand: Arm) -> None:
    """Refuse `--confirm`, before the negative control or anything else runs or is written,
    when a case is unsettled and the plan's attempts are all used."""
    key = arms_key(base, cand)
    lists, plan, attempts = _confirmation(cfg, store, key, base, cand)
    pending = suspected(lists)
    if not pending or plan is None or len(attempts) < plan.max_attempts:
        return
    cid = comparison_id(base.run.run_id, cand.run.run_id)
    path = store.comparison_path(cid)
    verdict = store.read_comparison(path).verdict if path.is_file() else "hold-for-confirmation"
    raise ConfirmationCapReached(
        f"{cid}: the confirmation plan allows {plan.max_attempts} attempt(s) "
        "(compare.max_confirmation_attempts when these arms first held) and "
        f"{len(attempts)} were launched; case(s) {', '.join(pending)} stay unsettled and the "
        f"verdict stays {verdict}",
        details={"comparison_id": cid, "verdict": verdict},
    )


NO_WAIVERS = waivers.WaiverCheck(filed=False, covered=frozenset(), refs=(), problems=())


def rerun_comparison(cfg: Config, cid: str) -> dict[str, Any]:
    """Re-execute a stored comparison's two arms from their pinned commits and decide again.

    The stored records are not trusted (contract section 11.5): both arms run afresh over every
    case at their recorded trial count, each from its recorded harness commit and artifact
    digest, and a case whose comparability key the current config would not reproduce, its case
    set included, refuses the re-run before any trial starts. Both stored runs' chains and
    signatures are verified (`load_arm`) before any of their fields is read. The verdict comes
    from the fresh runs alone, with no waiver applied; the stored comparison is left as it is.
    """
    store = Store(cfg.records_path)
    stored = load_comparison(store, cid)
    if not isinstance(stored, Comparison):
        raise Refusal(f"{cid} was refused, so it decided nothing to re-run")
    base = load_arm(store, stored.baseline_run_id, "baseline")
    cand = load_arm(store, stored.candidate_run_id, "candidate")
    if plugin_delta(base, cand):
        raise Refusal(f"{cid} measures a plugin and decides no round, so it has nothing to re-run")
    if stored.verdict == ADVISORY or is_advisory(cfg, base, cand):
        raise Refusal(f"{cid} is an advisory suite's comparison and decides nothing to re-run")
    preps = []
    for arm, name, dimension in (
        (base, "baseline", None),
        (cand, "candidate", cand.run.candidate_dimension),
    ):
        cases = sorted(arm.by_case)
        first = arm.keys[cases[0]]
        preps.append(
            prepare_run(
                cfg,
                arm.run.suite,
                name,
                dimension,
                arm.run.trial_count,
                cases,
                first["artifact_digest"],
                first["harness_commit"],
                purpose="rerun",
                comparison_id=cid,
                expect_keys=arm.keys,
            )
        )
    b_run, c_run = execute_runs(preps)
    fresh_base = load_arm(store, b_run.run_id, "baseline re-run")
    fresh_cand = load_arm(store, c_run.run_id, "candidate re-run")
    lists = classify(fresh_base, fresh_cand)
    # A waiver names the stored runs, never these fresh ones, so none applies here.
    verdict, promotable, _ = decide(lists, cand.run.split, NO_WAIVERS, set())
    return {
        "comparison_id": cid,
        "stored_verdict": stored.verdict,
        "verdict": verdict,
        "promotable": promotable,
        "agrees": verdict == stored.verdict,
        "rerun_run_ids": [b_run.run_id, c_run.run_id],
        **{name: [c.model_dump(mode="json") for c in found] for name, found in lists.items()},
    }


def _assess(
    cfg: Config,
    store: Store,
    base: Arm,
    cand: Arm,
    control: Comparison | None,
) -> tuple[Comparison, list[str]]:
    """Build the comparison from the two runs, the attempts of its confirmation plan and the
    negative control's comparison. Returns it with the cases still awaiting confirmation."""
    key_diff = require_comparable(base, cand)
    cid = comparison_id(base.run.run_id, cand.run.run_id)
    key = arms_key(base, cand)
    lists, plan, attempts = _confirmation(cfg, store, key, base, cand)
    deterministic: set[str] = set()
    for a in attempts:
        if a.pair is not None:
            deterministic |= deterministic_failures(a.pair[1])
    waived = waivers.check(cfg, store, cid, base.run.run_id, cand.run.run_id)
    verdict, promotable, waiver_ref = decide(lists, cand.run.split, waived, deterministic)
    control_entry = None
    if control is not None:
        verdict = max(verdict, control.verdict, key=SEVERITY.index)
        promotable = promotable and control.promotable and verdict not in NON_PROMOTABLE_VERDICTS
        control_entry = NegativeControl(
            suite=store.read_suite_run(control.candidate_run_id).suite,
            comparison_id=control.comparison_id or "",
            run_ids=[control.baseline_run_id, control.candidate_run_id],
            verdict=control.verdict,
        )
    carried = _carry_review(store, cid)
    surfaced = any(c.status == "confirmed" for c in [*lists["regressions"], *lists["improvements"]])
    useful = (
        surfaced
        or (control is not None and control.useful)
        or bool(carried.get("marked_useful_by"))
    )
    cmp = Comparison(
        comparison_id=cid,
        baseline_run_id=base.run.run_id,
        candidate_run_id=cand.run.run_id,
        candidate_dimension="plugin_arm"
        if plugin_delta(base, cand)
        else cand.run.candidate_dimension or "",
        key_diff=key_diff,
        split=cand.run.split,
        arms_key=key,
        verdict=verdict,
        promotable=promotable,
        waiver_ref=waiver_ref,
        waiver_problems=list(waived.problems),
        confirmation_run_ids=[
            arm.run.run_id for a in attempts if a.pair is not None for arm in a.pair
        ],
        confirmation_plan=plan,
        confirmation_attempts=[a.attempt_id for a in attempts],
        reduction=None,
        negative_control=control_entry,
        compared_at=datetime.now(UTC),
        useful=useful,
        **lists,
        **carried,
    )
    return cmp, suspected(lists)


def negative_control(cfg: Config, store: Store, cand: Arm, confirm: bool) -> Comparison | None:
    """Compare the candidate's negative-control run with that suite's latest kept baseline.

    A candidate round of a suite that names a negative control must have its control run, on
    the same candidate value; without one the comparison is refused, never kept.
    """
    if cand.run.purpose != "round":
        return None
    configured = next((s for s in cfg.suites if s.name == cand.run.suite), None)
    control_suite = configured.negative_control if configured else None
    control_id = cand.run.negative_control_run_id
    if control_suite is None and control_id is None:
        return None
    if control_id is None:
        raise Refusal(
            f"suite {cand.run.suite!r} names negative control {control_suite!r}, but candidate "
            f"run {cand.run.run_id} has no control run; run the candidate round again"
        )
    control_run = store.read_suite_run(control_id)
    dim = cand.run.candidate_dimension or ""
    values = {
        key.get(dim)
        for r in store.read_records(control_id)
        for key in [r.comparability_key.model_dump(mode="json")]
    }
    want = {k.get(dim) for k in cand.keys.values()}
    if control_run.candidate_dimension != dim or values != want:
        raise KeyMismatch(
            f"negative-control run {control_id} does not test the same candidate {dim}",
            details={"differences": [f"negative control {dim}: {sorted(map(str, values))}"]},
        )
    try:
        found = compare_runs(cfg, LATEST, control_id, confirm=confirm)
    except ConfirmationCapReached as exc:
        message = f"negative control {control_run.suite!r}: {exc}"
        raise ConfirmationCapReached(message, details=exc.details) from exc
    except TogiError as exc:
        raise Refusal(f"negative control {control_run.suite!r}: {exc}") from exc
    if found.verdict == ADVISORY:
        raise Refusal(
            f"negative control {control_run.suite!r} is advisory, and an advisory verdict "
            "cannot fold into a keep or revert"
        )
    return found


def _solved(arm: Arm) -> dict[str, bool]:
    return {c: arm.passes(c) == arm.trials(c) for c in arm.by_case}


def ablation(
    cfg: Config, store: Store, cmp: Comparison, base: Arm, cand: Arm, confirm: bool
) -> Comparison:
    """After a keep, a leave-one-out run per configured clause (design D-16).

    It applies when the verdict keeps a candidate round and `[ablation] clauses` declares two
    or more clauses; one run per clause, at the candidate's trial count, so the clause count
    caps it. Runs are keyed by the arms key, and the first complete run of a clause decides it.
    A clause whose removal changes no case's verdict (every trial passing, or not) is dead. The
    keep is `keep-provisional` while any clause has no decided run, and then while a dead clause
    stands (`reduce`). Runs launch only with `confirm`. Neither a negative control's comparison
    nor a reduced candidate's is ablated.
    """
    clauses = cfg.ablation.clauses
    if cmp.verdict not in KEEPS or len(clauses) < 2:
        return cmp
    if cmp.candidate_dimension == "plugin_arm":
        return cmp
    if cand.run.purpose != "round" or cand.run.reduction_of is not None:
        return cmp
    if is_negative_control(store, cand.run):
        return cmp
    cid = cmp.comparison_id or ""
    dim = cand.run.candidate_dimension or ""
    refusals = list(cmp.refusals)
    if dim not in ABLATION_DIMENSIONS:
        # A clause is a change to the harness or the artifact; a candidate that differs in
        # another dimension has no clauses of its own to leave out, so its keep stands.
        refusals.append(f"ablation: candidate dimension {dim!r} cannot leave a clause out")
        return cmp.model_copy(update={"refusals": refusals})
    first: dict[str, SuiteRun] = {}
    for run in stored_runs(store):
        clause_id = run.ablation_clause
        if run.purpose != "ablation" or run.arms_key != cmp.arms_key or run.state != "complete":
            continue
        if clause_id and (clause_id not in first or _recency(run) < _recency(first[clause_id])):
            first[clause_id] = run
    existing = {clause_id: run.run_id for clause_id, run in first.items()}
    full = _solved(cand)
    entries = []
    for clause in clauses:
        run_id = existing.get(clause.id)
        if run_id is None and confirm:
            try:
                run_id = _ablate(cfg, cid, cmp.arms_key, cand, dim, clause.id, clause.without)
            except TogiError as exc:
                refusals.append(f"ablation of {clause.id}: {exc}")
        if run_id is None:
            entries.append(
                AblationEntry(
                    clause_id=clause.id, run_id=None, verdict_changed=None, refuted_by=None
                )
            )
            continue
        solved = _solved(load_arm(store, run_id, f"ablation {clause.id}"))
        changed = sorted(c for c in full if solved.get(c) != full[c])
        entries.append(
            AblationEntry(
                clause_id=clause.id,
                run_id=run_id,
                verdict_changed=bool(changed),
                changed_case_ids=changed,
                refuted_by=None,
            )
        )
    cmp = cmp.model_copy(update={"ablation": entries, "refusals": refusals})
    if any(e.verdict_changed is None for e in entries):
        return _provisional(cmp, cmp.reduction, cmp.refusals)
    dead = [e.clause_id for e in entries if e.verdict_changed is False]
    return reduce(cfg, store, cmp, base, cand, dead, confirm) if dead else cmp


def _provisional(cmp: Comparison, reduction: Reduction | None, refusals: list[str]) -> Comparison:
    return cmp.model_copy(
        update={
            "verdict": "keep-provisional",
            "promotable": False,
            "reduction": reduction,
            "refusals": refusals,
        }
    )


def is_negative_control(store: Store, run: SuiteRun) -> bool:
    """Whether a stored candidate round names this run as its negative control."""
    return any(r.negative_control_run_id == run.run_id for r in stored_runs(store))


def _launch_value(cfg: Config, dim: str, value: str) -> str | None:
    """The comparability-key value a launch of `value` records in the candidate dimension."""
    return resolve_harness_commit(cfg, value) if dim == "harness_commit" else value


def stored_pin(store: Store, key: str) -> ReductionPin | None:
    path = store.reduction_path(key)
    if not path.is_file():
        return None
    try:
        return ReductionPin.model_validate_json(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise Refusal(f"reduction pin {path.name} does not load: {exc}") from exc


def _reduction_target(
    cfg: Config, store: Store, key: str, cand: Arm, dim: str, dead: list[str]
) -> ReductionPin | None:
    """The reduced candidate to run: the pinned one, else `[ablation] reduced` now (pinned when
    its run first starts). Refuses a configured value that differs from the pin, a pin for other
    dead clauses, and a reduced candidate that is the candidate itself."""
    pin = stored_pin(store, key)
    value = cfg.ablation.reduced or None
    if pin is not None:
        if pin.dead_clause_ids != dead:
            raise Refusal(
                f"the reduction was pinned for dead clause(s) {', '.join(pin.dead_clause_ids)}, "
                f"but the ablation now names {', '.join(dead)}"
            )
        if value is not None and value != pin.value:
            raise Refusal(
                f"[ablation] reduced is {value!r}, but {pin.value!r} was pinned when the "
                "reduction first ran; a reduced candidate is not swapped after it runs"
            )
        return pin
    if value is None:
        return None
    want = _launch_value(cfg, dim, value)
    if {want} == {k.get(dim) for k in cand.keys.values()}:
        raise Refusal(
            f"[ablation] reduced {value!r} is the candidate itself; name the candidate with "
            f"clause(s) {', '.join(dead)} left out"
        )
    return ReductionPin(
        arms_key=key,
        dead_clause_ids=dead,
        value=value,
        launch_value=want,
        pinned_at=datetime.now(UTC),
    )


def reduce(
    cfg: Config,
    store: Store,
    cmp: Comparison,
    base: Arm,
    cand: Arm,
    dead: list[str],
    confirm: bool,
) -> Comparison:
    """A keep with dead clauses stays `keep-provisional` until the reduced candidate keeps.

    The reduced candidate is `[ablation] reduced`, the candidate with every dead clause left
    out; togi cannot check that it is, only that it differs from the candidate in the
    candidate dimension alone. Its value is pinned to the arms key when its run first starts.
    With `confirm` it runs once as a candidate round (its negative control beside it) and is
    compared with this comparison's baseline; the keep is final only when that comparison
    keeps. When it confirms a regression, the dead clauses are refuted: each entry names that
    comparison, and the keep stays provisional.
    """
    key = cmp.arms_key
    dim = cand.run.candidate_dimension or ""
    refusals = list(cmp.refusals)
    reduction = Reduction(
        dead_clause_ids=dead,
        value=cfg.ablation.reduced or None,
        run_id=None,
        comparison_id=None,
        verdict=None,
    )
    reduced: Comparison | None = None
    try:
        target = _reduction_target(cfg, store, key, cand, dim, dead)
        if target is not None:
            reduction.value = target.value
            run_id = _reduced_run(store, key, dim, target.launch_value)
            if run_id is None and confirm:
                run_id = _launch_reduced(cfg, store, target, cand, dim)
            if run_id is not None:
                if stored_pin(store, key) is None:
                    store.write_json(store.reduction_path(key), target)
                reduction.run_id = run_id
                reduction.comparison_id = comparison_id(base.run.run_id, run_id)
                reduced = _reduced_comparison(cfg, store, base.run.run_id, run_id, confirm)
                reduction.verdict = reduced.verdict
    except TogiError as exc:
        refusals.append(f"reduced candidate: {exc}")
    if reduced is not None and reduced.verdict in KEEPS:
        promotable = cmp.promotable and reduced.promotable
        return cmp.model_copy(
            update={"reduction": reduction, "refusals": refusals, "promotable": promotable}
        )
    if reduced is not None and any(c.status == "confirmed" for c in reduced.regressions):
        refuted = [
            e.model_copy(update={"refuted_by": reduction.comparison_id})
            if e.clause_id in dead
            else e
            for e in cmp.ablation or []
        ]
        cmp = cmp.model_copy(update={"ablation": refuted})
    return _provisional(cmp, reduction, refusals)


def _reduced_run(store: Store, key: str, dim: str, want: str | None) -> str | None:
    """The first finished reduced-candidate round for these arms at the pinned value; a later
    rerun cannot replace its result."""
    found = [
        run
        for run in stored_runs(store)
        if run.reduction_of == key
        and run.state not in ("running", "invalid")
        and {r.comparability_key.model_dump().get(dim) for r in store.read_records(run.run_id)}
        == {want}
    ]
    return min(found, key=_recency).run_id if found else None


def _reduced_comparison(
    cfg: Config, store: Store, baseline_run_id: str, run_id: str, confirm: bool
) -> Comparison:
    """The reduced candidate's standing keep, else its comparison with the baseline now."""
    path = store.comparison_path(comparison_id(baseline_run_id, run_id))
    if path.is_file() and not store.refusal_path(comparison_id(baseline_run_id, run_id)).is_file():
        stored = store.read_comparison(path)
        if stored.verdict in KEEPS:
            return stored
    return compare_runs(cfg, baseline_run_id, run_id, confirm=confirm)


def _launch_reduced(cfg: Config, store: Store, target: ReductionPin, cand: Arm, dim: str) -> str:
    """Run the reduced candidate as a round, with its negative control; refuse before any trial
    if anything but the candidate dimension would change. The pin is written once the launch
    is prepared, before its first trial."""
    value = target.value
    first = next(iter(cand.keys.values()))
    commit = value if dim == "harness_commit" else first["harness_commit"]
    artifact = value if dim == "artifact_digest" else first["artifact_digest"]
    prep, control = prepare_round(
        cfg,
        cand.run.suite,
        "candidate",
        dim,
        cand.run.trial_count,
        cand.run.case_ids,
        artifact,
        commit,
    )
    _require_only_dimension(cand, prep.keys, dim)
    store.write_json(store.reduction_path(target.arms_key), target)
    prep.run = prep.run.model_copy(update={"reduction_of": target.arms_key})
    return execute_round(prep, control).run_id


def _require_only_dimension(cand: Arm, keys: dict[str, dict[str, Any]], dim: str) -> None:
    for case_id, key in keys.items():
        outside = [f for f in key_differences(cand.keys.get(case_id, {}), key) if f != dim]
        if outside:
            raise KeyMismatch(f"case {case_id} would also change {', '.join(outside)}")


def _ablate(
    cfg: Config, cid: str, key: str, cand: Arm, dim: str, clause_id: str, without: str
) -> str:
    """Run the candidate with one clause left out; refuse before any trial if anything but the
    candidate dimension would change."""
    first = next(iter(cand.keys.values()))
    commit = without if dim == "harness_commit" else first["harness_commit"]
    artifact = without if dim == "artifact_digest" else first["artifact_digest"]
    prep = prepare_run(
        cfg,
        cand.run.suite,
        "candidate",
        dim,
        cand.run.trial_count,
        None,
        artifact,
        commit,
        purpose="ablation",
        comparison_id=cid,
    )
    _require_only_dimension(cand, prep.keys, dim)
    prep.run = prep.run.model_copy(update={"ablation_clause": clause_id, "arms_key": key})
    (run,) = execute_runs([prep])
    return run.run_id
