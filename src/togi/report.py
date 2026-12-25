"""The advisory comparison report: short, plain markdown a consumer can post on a pull request.

It is built only from the Comparison (or the ComparisonRefusal), the two SuiteRuns and their
records' outcomes and dependence fields: case ids, pass counts, bounds, run ids, costs and wall
times. It never reads a prompt, an artifact or a transcript, and it replaces any absolute path in
a refusal message, so no host detail reaches the page.
"""

from __future__ import annotations

import re
from typing import Any

from togi.bounds import case_bound
from togi.errors import Refusal
from togi.records import CaseCounts, Comparison, ComparisonRefusal, SuiteRun
from togi.store import Store

_ABSOLUTE_PATH = re.compile(r"(?<![\w.])/[^\s'\",;)]+")
LINE_MAX = 300


def redact(text: str) -> str:
    """One line, absolute paths replaced, cut to LINE_MAX characters."""
    flat = " ".join(text.split())
    clean = _ABSOLUTE_PATH.sub("<path>", flat)
    return clean if len(clean) <= LINE_MAX else clean[: LINE_MAX - 3] + "..."


def load(store: Store, comparison_id: str) -> Comparison | ComparisonRefusal:
    """The pair's standing record: its refusal if its latest comparison refused, else the
    comparison."""
    refused = store.refusal_path(comparison_id)
    if refused.is_file():
        return ComparisonRefusal.model_validate_json(refused.read_text(encoding="utf-8"))
    path = store.comparison_path(comparison_id)
    if not path.is_file():
        raise Refusal(f"no comparison {comparison_id!r} in {store.root}")
    return store.read_comparison(path)


def _bound(store: Store, run_id: str, case_id: str) -> str:
    records = [r for r in store.read_records(run_id) if r.case_id == case_id]
    if not records:
        return "no trials"
    entry = case_bound(case_id, records)
    count = f"{entry['passes']}/{entry['trials']}"
    if entry["label"] != "independent":
        return f"{count}, correlated (no nominal bound)"
    return f"{count}, failure rate <= {entry['failure_rate_upper_bound']:.2f}"


def _confirmation(entry: CaseCounts) -> str:
    c = entry.confirmation
    if c is None:
        return "not run"
    return f"{c.baseline_passes}/{c.baseline_trials} vs {c.candidate_passes}/{c.candidate_trials}"


def _plan(cmp: Comparison) -> list[str]:
    plan = cmp.confirmation_plan
    if plan is None:
        return []
    cases = ", ".join(f"`{c}`" for c in plan.case_ids)
    return [
        "",
        "#### Confirmation plan",
        "",
        f"Fixed when these arms first held, whatever runs of them are compared: "
        f"{plan.trials_per_arm} trials per arm over {cases}, at most {plan.max_attempts} "
        f"attempt(s). Each attempt compares one-sided Clopper-Pearson bounds at "
        f"{plan.bound_confidence:.4f}, so a case with no real change is confirmed in any attempt "
        f"with probability at most {1 - plan.confidence:.4f}. A case is cleared only after every "
        "allowed attempt has run it without confirming it.",
        "",
        f"Attempts used: {len(cmp.confirmation_attempts)} of {plan.max_attempts}.",
    ]


def _reduction(cmp: Comparison) -> list[str]:
    r = cmp.reduction
    if r is None:
        return []
    dead = ", ".join(f"`{c}`" for c in r.dead_clause_ids)
    lines = ["", "#### Reduced candidate", "", f"Dead clauses: {dead}."]
    if r.verdict in ("keep", "keep-with-waiver"):
        lines.append(
            f"The candidate without them (`{r.run_id}`) kept against the same baseline "
            f"(`{r.comparison_id}`: {r.verdict}), so this keep is final."
        )
        return lines
    lines.append(
        "This keep is provisional and not promotable until the candidate without them keeps."
    )
    if r.value is None:
        lines.append(
            "Missing: `[ablation] reduced` names no candidate without the dead clauses; set it to "
            "that commit or digest and run `compare --confirm`."
        )
    elif r.run_id is None:
        lines.append(
            f"Missing: no run of the reduced candidate `{r.value}`; run `compare --confirm` to "
            "launch it."
        )
    else:
        lines.append(
            f"Missing: the reduced candidate `{r.run_id}` has verdict {r.verdict or 'none'} "
            f"(`{r.comparison_id}`), not a keep."
        )
    refuted = [a.clause_id for a in cmp.ablation or [] if a.refuted_by]
    if refuted:
        names = ", ".join(f"`{c}`" for c in refuted)
        lines.append(
            f"Refuted: the reduced candidate confirmed a regression, so {names} are not dead; "
            "the candidate needs them."
        )
    return lines


def _undecided(cmp: Comparison) -> list[str]:
    undecided = [a.clause_id for a in cmp.ablation or [] if a.verdict_changed is None]
    if not undecided or cmp.verdict != "keep-provisional":
        return []
    names = ", ".join(f"`{c}`" for c in undecided)
    return [
        "",
        f"This keep is provisional and not promotable: clause(s) {names} have no leave-one-out "
        "result yet; run `compare --confirm` to launch them.",
    ]


def _money(value: float | None) -> str:
    return "n/a" if value is None else f"${value:.4f}"


def _seconds(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f} s"


def _benchmark(runs: list[tuple[str, SuiteRun]]) -> list[str]:
    lines = [
        "| Arm | Run | Solved cases | Cost per solved case | Wall time per solved case |",
        "|---|---|---|---|---|",
    ]
    for label, run in runs:
        lines.append(
            f"| {label} | `{run.run_id}` | {run.solved_cases} | "
            f"{_money(run.cost_per_solved_case_usd)} | "
            f"{_seconds(run.wall_seconds_per_solved_case)} |"
        )
    return lines


def _refused(refusal: ComparisonRefusal) -> str:
    lines = [
        "### Eval comparison: refused",
        "",
        f"No verdict: the comparison was refused (exit {refusal.exit_code}), so this change has "
        "no keep or revert from the eval suite.",
        "",
        f"Baseline `{refusal.baseline_run_id or 'latest'}`, "
        f"candidate `{refusal.candidate_run_id}`.",
        "",
        "#### Refusals",
        "",
    ]
    reasons = refusal.differences or [refusal.error]
    lines += [f"- {redact(r)}" for r in reasons]
    return "\n".join(lines) + "\n"


def render(store: Store, comparison_id: str) -> str:
    """The markdown report for one comparison id."""
    found = load(store, comparison_id)
    if isinstance(found, ComparisonRefusal):
        return _refused(found)
    cmp = found
    promotable = "yes" if cmp.promotable else "no"
    lines = [
        f"### Eval comparison: {cmp.verdict}",
        "",
        f"Verdict: {cmp.verdict}. Promotable: {promotable}.",
        f"Baseline `{cmp.baseline_run_id}`, candidate `{cmp.candidate_run_id}`, "
        f"candidate dimension `{cmp.candidate_dimension}`"
        + (f", split {cmp.split}." if cmp.split else "."),
    ]
    if cmp.verdict == "advisory":
        lines.append(
            "An advisory suite: the cases below are reported, and nothing is kept, reverted or "
            "promoted on them."
        )
    if cmp.waiver_ref:
        lines.append(f"Waivers: {cmp.waiver_ref}.")
    lines += ["", "#### Decisive cases", ""]
    decisive = [("regression", c) for c in cmp.regressions]
    decisive += [("improvement", c) for c in cmp.improvements]
    if decisive:
        lines += [
            "| Case | Change | Status | Baseline | Candidate | "
            "Confirmation (baseline vs candidate) |",
            "|---|---|---|---|---|---|",
        ]
        for kind, c in decisive:
            lines.append(
                f"| `{c.case_id}` | {kind} | {c.status or 'n/a'} | "
                f"{c.baseline_passes}/{c.baseline_trials} | "
                f"{c.candidate_passes}/{c.candidate_trials} | {_confirmation(c)} |"
            )
    else:
        lines.append("None.")
    lines += ["", "#### Changed, not decisive", ""]
    if cmp.changed_not_decisive:
        lines += [
            "| Case | Baseline | Candidate | Confirmation (baseline vs candidate) |",
            "|---|---|---|---|",
        ]
        for c in cmp.changed_not_decisive:
            lines.append(
                f"| `{c.case_id}` | {_bound(store, cmp.baseline_run_id, c.case_id)} | "
                f"{_bound(store, cmp.candidate_run_id, c.case_id)} | {_confirmation(c)} |"
            )
        lines += ["", "These cases moved without meeting either rule and do not enter the verdict."]
    else:
        lines.append("None.")
    lines.append("")
    lines.append(f"Unchanged cases: {len(cmp.unchanged)}.")
    lines += _plan(cmp)
    lines += ["", "#### Cost and wall time per solved case", ""]
    runs = [
        ("baseline", store.read_suite_run(cmp.baseline_run_id)),
        ("candidate", store.read_suite_run(cmp.candidate_run_id)),
    ]
    pairs = list(zip(cmp.confirmation_run_ids[::2], cmp.confirmation_run_ids[1::2], strict=True))
    for n, (b_conf, c_conf) in enumerate(pairs, start=1):
        label = f" {n}" if len(pairs) > 1 else ""
        runs += [
            (f"baseline confirmation{label}", store.read_suite_run(b_conf)),
            (f"candidate confirmation{label}", store.read_suite_run(c_conf)),
        ]
    lines += _benchmark(runs)
    if cmp.negative_control is not None:
        nc = cmp.negative_control
        lines += [
            "",
            "#### Negative control",
            "",
            f"Suite `{nc.suite}`: {nc.verdict} (baseline `{nc.run_ids[0]}`, "
            f"candidate `{nc.run_ids[1]}`).",
        ]
    if cmp.ablation is not None:
        lines += ["", "#### Ablation", "", "| Clause | Result |", "|---|---|"]
        for a in cmp.ablation:
            if a.verdict_changed is None:
                result = "not run"
            elif a.verdict_changed:
                result = "changes " + ", ".join(f"`{c}`" for c in a.changed_case_ids)
            elif a.refuted_by:
                result = f"not dead: the reduced candidate regressed (`{a.refuted_by}`)"
            else:
                result = "dead: removing it changed no case verdict"
            lines.append(f"| `{a.clause_id}` | {result} |")
        lines += _undecided(cmp)
    lines += _reduction(cmp)
    lines += ["", "#### Refusals", ""]
    problems = [*cmp.refusals, *(f"waiver {p}" for p in cmp.waiver_problems)]
    lines += [f"- {redact(p)}" for p in problems] or ["None."]
    return "\n".join(lines) + "\n"


def payload(store: Store, comparison_id: str) -> dict[str, Any]:
    found = load(store, comparison_id)
    kind = "refusal" if isinstance(found, ComparisonRefusal) else "comparison"
    return {kind: found.model_dump(mode="json"), "markdown": render(store, comparison_id)}
