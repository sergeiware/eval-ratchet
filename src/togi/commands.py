"""The commands behind the CLI and the MCP tools: one implementation, two front ends.

Each command takes a loaded config and returns `(payload, text, exit_code)`: the payload is what
`--json` prints and what the MCP tool returns, the text what the CLI prints without `--json`.
`invoke` turns an exception into the contract's `{error, exit_code}` payload, so both front ends
report a refusal the same way.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from togi import logging as elog
from togi import telemetry
from togi.config import Config, load_config
from togi.errors import TogiError

EXIT_OK, EXIT_INTERNAL, EXIT_REFUSAL, EXIT_HOLD, EXIT_FAILING = 0, 1, 2, 3, 5
NOT_IMPLEMENTED = "not implemented in this version"
DRAFT_NOTICE = (
    "draft run: its cases were not admitted, so compare, verify --rerun, mark-useful, "
    "review-revert and calibrate refuse it and rounds skips it"
)

Outcome = tuple[Any, str, int]


def load(config: Path | None) -> Config:
    """Read the config at call time and apply its logging and telemetry sections."""
    cfg = load_config(config)
    elog.configure(cfg.logging.format, cfg.logging.level)
    telemetry.configure(cfg.telemetry.enabled, cfg.telemetry.otlp_endpoint, elog.get_logger())
    return cfg


def invoke(fn: Callable[[], Outcome]) -> tuple[Outcome, bool]:
    """Run a command; return its outcome and whether it failed with an error payload."""
    try:
        return fn(), False
    except TogiError as exc:
        return _error(str(exc), exc.exit_code, exc.details), True
    except NotImplementedError as exc:
        return _error(str(exc) or NOT_IMPLEMENTED, EXIT_INTERNAL), True
    except Exception as exc:  # contract: anything unexpected is exit 1
        return _error(f"internal error: {type(exc).__name__}: {exc}", EXIT_INTERNAL), True
    finally:
        telemetry.flush()


def _error(message: str, code: int, details: dict[str, Any] | None = None) -> Outcome:
    return {"error": message, "exit_code": code, **(details or {})}, message, code


def list_suites(cfg: Config) -> Outcome:
    suites = [s.model_dump(mode="json") for s in cfg.suites]
    text = "\n".join(f"{s['name']}  kind={s['kind']} runner={s['runner']}" for s in suites)
    return {"suites": suites}, text, EXIT_OK


def validate(cfg: Config) -> Outcome:
    from togi.admission import validate as run_validate

    result = run_validate(cfg)
    if not result["ok"]:
        return result, "", EXIT_REFUSAL
    counts = ", ".join(f"{s}: {n} case(s)" for s, n in result["suites"].items())
    return result, f"ok ({counts})", EXIT_OK


def run(
    cfg: Config,
    suite: str,
    arm: str = "baseline",
    candidate_dimension: str | None = None,
    trials: int | None = None,
    case_ids: list[str] | None = None,
    artifact_digest: str | None = None,
    commit: str | None = None,
    draft: bool = False,
) -> Outcome:
    """Run a suite. The payload is the SuiteRun as written to the store, plus outcome totals.
    A `draft` run runs unadmitted cases; its payload says that nothing compares it."""
    from togi.engine import run_suite
    from togi.store import Store

    result = run_suite(
        cfg,
        suite,
        arm=arm,
        candidate_dimension=candidate_dimension,
        trials=trials,
        case_ids=case_ids or None,
        artifact_digest=artifact_digest,
        commit=commit,
        draft=draft,
    )
    store = Store(cfg.records_path)

    def totals_of(run_id: str) -> dict[str, int]:
        records = store.read_records(run_id)
        return {o: sum(1 for r in records if r.outcome == o) for o in ("pass", "fail", "error")}

    totals = totals_of(result.run_id)
    payload: dict[str, Any] = {"run": result.model_dump(mode="json"), "totals": totals}
    if draft:
        payload["draft_notice"] = DRAFT_NOTICE
    failing = totals["fail"] + totals["error"]
    if result.negative_control_run_id:
        control = totals_of(result.negative_control_run_id)
        payload["negative_control"] = {"run_id": result.negative_control_run_id, "totals": control}
        failing += control["fail"] + control["error"]
    return payload, result.run_id, EXIT_OK if failing == 0 else EXIT_FAILING


def report_text(data: dict[str, Any], summary: bool) -> str:
    totals = data["totals"]
    marks = "".join(f"  {m}" for m in ("draft", "advisory") if data["run"].get(m))
    head = (
        f"{data['run']['run_id']}  suite={data['run']['suite']}  arm={data['run']['arm']}  "
        f"pass={totals['pass']} fail={totals['fail']} error={totals['error']}{marks}"
    )
    if summary:
        return head
    lines = [head]
    for entry in data["cases"]:
        if entry["label"] == "independent":
            bound = (
                f"failure rate <= {entry['failure_rate_upper_bound']:.3f} "
                f"at {entry['confidence']:.0%} (one-sided)"
            )
        else:
            bound = "correlated, no nominal bound: " + ", ".join(entry["correlation"])
        lines.append(f"  {entry['case_id']}: {entry['passes']}/{entry['trials']} passed; {bound}")
    return "\n".join(lines)


def report(cfg: Config, run_id: str, summary: bool = False) -> Outcome:
    from togi.engine import report as build_report

    data = build_report(cfg, run_id)
    return data, report_text(data, summary), EXIT_OK


def report_comparison(cfg: Config, comparison_id: str, fmt: str = "text") -> Outcome:
    """A comparison's standing record; `markdown` is the advisory report for a pull request."""
    from togi.report import payload
    from togi.store import Store

    data = payload(Store(cfg.records_path), comparison_id)
    if fmt == "markdown":
        return data, data["markdown"].rstrip("\n"), EXIT_OK
    if "comparison" in data:
        return data, compare_text(data["comparison"]), EXIT_OK
    refusal = data["refusal"]
    return data, f"{comparison_id}: refused (exit {refusal['exit_code']})", EXIT_OK


def compare_text(data: dict[str, Any]) -> str:
    lines = [f"{data['comparison_id']}: {data['verdict']} (promotable={data['promotable']})"]
    for name in ("regressions", "improvements", "changed_not_decisive"):
        for c in data[name]:
            status = f" [{c['status']}]" if c.get("status") else ""
            lines.append(
                f"  {name}: {c['case_id']} baseline {c['baseline_passes']}/"
                f"{c['baseline_trials']}, candidate {c['candidate_passes']}/"
                f"{c['candidate_trials']}{status}"
            )
    plan = data.get("confirmation_plan")
    if plan:
        lines.append(
            f"  confirmation: {len(data['confirmation_attempts'])} of {plan['max_attempts']} "
            f"attempt(s) used; false-confirmation bound per case {1 - plan['confidence']:.4f}"
        )
    lines.extend(f"  refused: {r}" for r in data.get("refusals", []))
    return "\n".join(lines)


def compare(
    cfg: Config, baseline_run_id: str, candidate_run_id: str, confirm: bool = False
) -> Outcome:
    """Compare a candidate with its baseline; the exit code follows the verdict (contract 7)."""
    from togi.compare import VERDICT_EXIT, compare_runs

    cmp = compare_runs(cfg, baseline_run_id, candidate_run_id, confirm=confirm)
    data = cmp.model_dump(mode="json")
    return data, compare_text(data), VERDICT_EXIT[cmp.verdict]


def rounds(cfg: Config) -> Outcome:
    """The useful-round count that gates the nightly job (design T-2.3)."""
    from togi.rounds import useful_rounds

    data = useful_rounds(cfg)
    state = "allowed" if data["nightly_allowed"] else "not allowed"
    text = (
        f"{data['useful']} of {data['rounds']} round(s) useful; nightly job {state} "
        f"(needs {data['required']})"
    )
    return data, text, EXIT_OK


def mark_useful(cfg: Config, comparison_id: str, by: str, reason: str) -> Outcome:
    from togi.rounds import mark_useful as mark

    cmp = mark(cfg, comparison_id, by, reason)
    return cmp.model_dump(mode="json"), f"{comparison_id}: marked useful by {by}", EXIT_OK


def verify(cfg: Config, run_id: str, rerun: bool = False) -> Outcome:
    """Recompute a run's chain, or with `rerun` re-execute the comparison `run_id` names."""
    from togi.engine import verify_run

    if rerun:
        from togi.compare import VERDICT_EXIT, rerun_comparison

        data = rerun_comparison(cfg, run_id)
        text = compare_text(data) + f"\n  stored verdict: {data['stored_verdict']}"
        return data, text, VERDICT_EXIT[data["verdict"]]
    data = verify_run(cfg, run_id)
    return data, f"{run_id}: chain ok ({data['records']} records)", EXIT_OK


def fix_brief() -> Outcome:
    """The loop-4 fix brief header, carrying the deterrence sentence verbatim."""
    from togi.integrity import DETERRENCE_SENTENCE, fix_brief_header

    header = fix_brief_header()
    return {"header": header, "sentence": DETERRENCE_SENTENCE}, header.rstrip("\n"), EXIT_OK


def check_fix_diff(cfg: Config, base: str, head: str) -> Outcome:
    """Exit 0 when base..head touches no protected path; a refusal (exit 2) names each one."""
    from togi.integrity import check_fix_diff as check

    data = check(cfg, base, head)
    return (
        data,
        f"fix diff {data['base'][:12]}..{data['head'][:12]} touches no protected path",
        EXIT_OK,
    )


def record_verdict(
    cfg: Config,
    base: str,
    head: str,
    author_id: str,
    author_family: str,
    verifier_id: str,
    verifier_kind: str,
    verifier_family: str | None,
    verdict: str,
    detail: str = "",
) -> Outcome:
    from togi.integrity import record_verdict as record

    rec = record(
        cfg,
        base,
        head,
        author_id=author_id,
        author_family=author_family,
        verifier_id=verifier_id,
        verifier_kind=verifier_kind,
        verifier_family=verifier_family,
        verdict=verdict,
        detail=detail,
    )
    text = f"recorded {rec.verdict} from {rec.verifier_id} on diff {rec.diff_sha256[:12]}"
    return rec.model_dump(mode="json"), text, EXIT_OK


def fix_gate(
    cfg: Config, base: str, head: str, author_id: str, author_family: str, launch_sha256: str
) -> Outcome:
    """Exit 0 (ship) with a passing independent verdict, 3 (hold) with none."""
    from togi.integrity import SHIP
    from togi.integrity import fix_gate as gate

    data = gate(cfg, base, head, author_id, author_family, launch_sha256)
    code = EXIT_OK if data["decision"] == SHIP else EXIT_HOLD
    return data, f"{data['decision']}: {data['reason']}", code


def trace(
    cfg: Config, run_id: str, case_id: str, trial: int, allow: list[str] | None = None
) -> Outcome:
    """A trial's transcript, redacted: allowlisted fields, hashes, and no span a scanner hit."""
    from togi.store import Store
    from togi.traces import read_trace

    path = Store(cfg.records_path).transcript_path(run_id, case_id, trial)
    data = read_trace(path, allow or ())
    payload = {"run_id": run_id, "case_id": case_id, "trial": trial, **data}
    text = (
        f"{run_id} {case_id} #{trial}: {data['kept']} span(s) kept, {data['dropped']} dropped, "
        f"{data['quarantined']} quarantined"
    )
    return payload, text, EXIT_OK


def fix_reach(cfg: Config, prefix: list[str], agent_id: str | None = None) -> Outcome:
    """Exit 0 when an agent launched under prefix reaches no sealed case or protected path."""
    from togi.integrity import check_fix_agent_reach

    data = check_fix_agent_reach(cfg, prefix, agent_id)
    return data, "the agent launch reaches no protected path", EXIT_OK


def judge(cfg: Config, name: str) -> Outcome:
    """A configured judge's id, which changes whenever its prompt, model or parameters do."""
    from togi.judges import blocking_refusals, configured_id

    spec = cfg.judge(name)
    jid = configured_id(cfg, name)
    refusals = blocking_refusals(cfg, jid)
    data = {
        "judge": name,
        "judge_id": jid,
        "model": spec.model,
        "family": spec.family,
        "blocking": {"allowed": not refusals, "refusals": refusals},
    }
    lines = [f"{name}: {jid} ({spec.model}, family {spec.family})"]
    lines.append("  blocking: " + ("allowed" if not refusals else "refused"))
    lines += [f"    - {why}" for why in refusals]
    return data, "\n".join(lines), EXIT_OK


def calibrate(
    cfg: Config,
    judge: str,
    labels: Path | None = None,
    verdicts: Path | None = None,
    run_ids: list[str] | None = None,
) -> Outcome:
    """Score a judge on a label set and record its JudgeCalibration (design T-3.2)."""
    from togi.calibrate import calibrate_judge, report_text

    data = calibrate_judge(cfg, judge, labels, verdicts, run_ids or ())
    return data, report_text(data), EXIT_OK


def review_revert(cfg: Config, comparison_id: str, outcome: str, by: str) -> Outcome:
    from togi.rounds import review_revert as review

    cmp = review(cfg, comparison_id, outcome, by)
    return cmp.model_dump(mode="json"), f"{comparison_id}: revert {outcome} by {by}", EXIT_OK


def approve_judge_policy(cfg: Config, by: str) -> Outcome:
    from togi.judges import approve_policy

    approval = approve_policy(cfg, by)
    text = f"{approval.policy_ref}: approved by {by} ({approval.policy_sha256[:12]})"
    return approval.model_dump(mode="json"), text, EXIT_OK


def skill_report(
    cfg: Config,
    baseline_run_id: str,
    candidate_run_id: str,
    *,
    negative_cases: list[str] | None = None,
    skill_name: str | None = None,
    ceiling_threshold: float = 0.95,
    min_uplift: float = 0.0,
) -> Outcome:
    """Skill activation (P/R/F1) and passive-vs-active uplift report between two runs."""
    from togi.skills import build_skill_report, render_skill_report
    from togi.store import Store

    report = build_skill_report(
        Store(cfg.records_path),
        baseline_run_id,
        candidate_run_id,
        negative_cases=set(negative_cases or ()),
        skill_name=skill_name,
        ceiling_threshold=ceiling_threshold,
        min_uplift=min_uplift,
    )
    code = EXIT_FAILING if report.verdict == "regression" else EXIT_OK
    return report.to_dict(), render_skill_report(report).rstrip("\n"), code


def compare_paired(
    cfg: Config,
    baseline_run_id: str,
    candidate_run_id: str,
    *,
    min_tasks: int = 10,
    margin: float = 0.0,
) -> Outcome:
    """Paired task-level clustered-SE suite comparison with exact permutation fallback."""
    from togi.stats import compare_runs_paired, render_paired_comparison
    from togi.store import Store

    cmp = compare_runs_paired(
        Store(cfg.records_path),
        baseline_run_id,
        candidate_run_id,
        min_tasks=min_tasks,
        margin=margin,
    )
    code = EXIT_FAILING if cmp.verdict == "revert" else EXIT_OK
    return cmp.to_dict(), render_paired_comparison(cmp).rstrip("\n"), code
