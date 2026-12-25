"""The `togi` command (contract section 7). Exit codes are fixed by the contract.

Every command but `init`, `admit` and `mcp` is a thin front end over `togi.commands`,
which the MCP tools call too, so `--json` and a tool call return the same payload.
"""

from __future__ import annotations

import json
import shutil
import sys
from collections.abc import Callable
from importlib.resources import as_file, files
from pathlib import Path
from typing import Annotated

import typer

from togi import __version__, commands
from togi import logging as elog
from togi.commands import EXIT_OK, EXIT_REFUSAL, Outcome
from togi.config import CONFIG_NAME, Config
from togi.errors import Refusal

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Keep a harness change only when no reliable eval case got worse.",
)

ConfigOpt = Annotated[
    Path | None,
    typer.Option("--config", help=f"Path to {CONFIG_NAME} (default: search upward from here)."),
]
JsonOpt = Annotated[
    bool, typer.Option("--json", help="Machine-readable output on stdout; logs go to stderr.")
]


def _execute(as_json: bool, fn: Callable[[], Outcome]) -> None:
    elog.configure()
    (payload, text, code), failed = commands.invoke(fn)
    if failed:
        if as_json:
            typer.echo(json.dumps(payload, indent=2))
        typer.echo(f"togi: {text}", err=True)
    elif as_json:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True, default=str))
    elif text:
        typer.echo(text)
    raise typer.Exit(code)


def _load(config: Path | None) -> Config:
    return commands.load(config)


def _version(value: bool) -> None:
    if value:
        typer.echo(f"togi {__version__}")
        raise typer.Exit(EXIT_OK)


@app.callback()
def root(
    version: Annotated[
        bool | None,
        typer.Option("--version", callback=_version, is_eager=True, help="Print the version."),
    ] = None,
) -> None:
    """togi: paired, bounded and hash-chained eval rounds for agent harness changes."""


@app.command()
def init(
    directory: Annotated[Path, typer.Argument(help="Where to write the template.")] = Path("."),
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Write a template togi.toml and an example suite."""

    def go() -> Outcome:
        target_cfg = config or directory / CONFIG_NAME
        target_dir = target_cfg.parent.resolve()
        cases_dir = target_dir / "evals"
        if target_cfg.exists():
            raise Refusal(f"{target_cfg} already exists")
        if (cases_dir / "example").exists():
            raise Refusal(f"{cases_dir / 'example'} already exists")
        target_dir.mkdir(parents=True, exist_ok=True)
        with as_file(files("togi") / "templates") as tpl:
            shutil.copyfile(tpl / CONFIG_NAME, target_cfg)
            shutil.copytree(tpl / "evals", cases_dir, dirs_exist_ok=True)
        payload = {"config": str(target_cfg.resolve()), "cases_dir": str(cases_dir)}
        return payload, f"wrote {target_cfg} and {cases_dir}/example", EXIT_OK

    _execute(as_json, go)


@app.command()
def validate(config: ConfigOpt = None, as_json: JsonOpt = False) -> None:
    """Check the config and every case."""

    def go() -> Outcome:
        payload, text, code = commands.validate(_load(config))
        if code == EXIT_REFUSAL:
            for problem in payload["problems"]:
                typer.echo(problem, err=True)
        return payload, text, code

    _execute(as_json, go)


@app.command()
def admit(
    case_dir: Annotated[Path, typer.Argument(help="The case directory to admit.")],
    reviewer: Annotated[str | None, typer.Option(help="Task-validity reviewer id.")] = None,
    reviewer_kind: Annotated[str | None, typer.Option(help="human or agent.")] = None,
    reviewer_family: Annotated[str | None, typer.Option(help="Model family of an agent.")] = None,
    rubric_version: Annotated[str, typer.Option(help="Review rubric version.")] = "1",
    found_unstated_requirement: Annotated[
        bool, typer.Option(help="The reviewer found an unstated requirement.")
    ] = False,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Run admission (reference, null, adversarial) and write the validation table."""
    from togi.admission import admit as run_admit
    from togi.admission import review_from_args

    def go() -> Outcome:
        cfg = _load(config)
        review = review_from_args(
            reviewer, reviewer_kind, reviewer_family, rubric_version, not found_unstated_requirement
        )
        validation = run_admit(cfg, case_dir, review)
        return validation.model_dump(mode="json"), f"admitted {case_dir.resolve().name}", EXIT_OK

    _execute(as_json, go)


@app.command()
def run(
    suite: Annotated[str, typer.Option("--suite", help="Suite name.")],
    arm: Annotated[str, typer.Option(help="baseline or candidate.")] = "baseline",
    candidate_dimension: Annotated[
        str | None, typer.Option(help="The one comparability-key field under test.")
    ] = None,
    trials: Annotated[
        int | None, typer.Option(help="Trials per case (default: the suite's).")
    ] = None,
    case: Annotated[list[str] | None, typer.Option("--case", help="Run only this case id.")] = None,
    artifact_digest: Annotated[
        str | None, typer.Option(help="Digest of the artifact under test.")
    ] = None,
    commit: Annotated[str | None, typer.Option(help="Commit for @candidate workspaces.")] = None,
    draft: Annotated[
        bool,
        typer.Option(
            "--draft",
            help="Run unadmitted cases; the run is marked draft and nothing compares it.",
        ),
    ] = False,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Run a suite; print the run id. Exit 5 when any trial failed or errored."""

    def go() -> Outcome:
        payload, text, code = commands.run(
            _load(config),
            suite,
            arm=arm,
            candidate_dimension=candidate_dimension,
            trials=trials,
            case_ids=case,
            artifact_digest=artifact_digest,
            commit=commit,
            draft=draft,
        )
        totals = payload["totals"]
        notice = f"; {payload['draft_notice']}" if "draft_notice" in payload else ""
        typer.echo(
            f"{text}: {totals['pass']} pass, {totals['fail']} fail, {totals['error']} error"
            + notice,
            err=True,
        )
        return payload, text, code

    _execute(as_json, go)


@app.command()
def report(
    run_id: Annotated[str | None, typer.Argument(help="The run id.")] = None,
    summary: Annotated[bool, typer.Option("--summary", help="Totals only.")] = False,
    compare_id: Annotated[
        str | None,
        typer.Option("--compare", help="Report a comparison (<baseline>__<candidate>) instead."),
    ] = None,
    fmt: Annotated[
        str, typer.Option("--format", help="text, or markdown for a comparison.")
    ] = "text",
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """A run's pass counts with their bounds, or with --compare a comparison's report."""

    def go() -> Outcome:
        if fmt not in ("text", "markdown"):
            raise Refusal(f"--format must be text or markdown, not {fmt!r}")
        if (run_id is None) == (compare_id is None):
            raise Refusal("give either a RUN_ID or --compare COMPARISON_ID")
        if compare_id is not None:
            return commands.report_comparison(_load(config), compare_id, fmt)
        if fmt == "markdown":
            raise Refusal("--format markdown needs --compare")
        return commands.report(_load(config), run_id or "", summary)

    _execute(as_json, go)


@app.command()
def compare(
    baseline_run_id: Annotated[
        str, typer.Argument(help="The baseline run id, or `latest` for the most recent kept one.")
    ],
    candidate_run_id: Annotated[str, typer.Argument(help="The candidate run id.")],
    confirm: Annotated[
        bool,
        typer.Option(
            "--confirm", help="Launch the fresh confirmation run of both arms this verdict needs."
        ),
    ] = False,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Keep or revert: exit 0 keep, 3 hold or waiver pending, 4 revert, 2 refused."""
    _execute(
        as_json,
        lambda: commands.compare(_load(config), baseline_run_id, candidate_run_id, confirm),
    )


@app.command()
def rounds(config: ConfigOpt = None, as_json: JsonOpt = False) -> None:
    """Count the useful rounds; the nightly job needs two."""
    _execute(as_json, lambda: commands.rounds(_load(config)))


@app.command("mark-useful")
def mark_useful(
    comparison_id: Annotated[str, typer.Argument(help="The round's comparison id.")],
    by: Annotated[str, typer.Option("--by", help="A human listed in [waivers] authorities.")],
    reason: Annotated[str, typer.Option("--reason", help="The decision this round informed.")],
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Record that a round informed a decision, so it counts as useful."""
    _execute(as_json, lambda: commands.mark_useful(_load(config), comparison_id, by, reason))


@app.command()
def verify(
    run_id: Annotated[str, typer.Argument(help="The run id, or with --rerun a comparison id.")],
    rerun: Annotated[
        bool, typer.Option("--rerun", help="Re-execute the comparison from its pinned commits.")
    ] = False,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Recompute a run's hash chain and signatures; exit 2 on any break.

    With --rerun, run both arms of the comparison again; the exit code follows the new verdict.
    """
    _execute(as_json, lambda: commands.verify(_load(config), run_id, rerun))


@app.command()
def trace(
    run_id: Annotated[str, typer.Argument(help="The run id.")],
    case: Annotated[str, typer.Option("--case", help="The case id.")],
    trial: Annotated[int, typer.Option("--trial", help="The trial number.")] = 1,
    allow: Annotated[
        list[str] | None, typer.Option("--allow", help="Another field path to keep as a value.")
    ] = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """A trial's transcript as allowlisted fields and hashes (needs the traces extra)."""
    _execute(as_json, lambda: commands.trace(_load(config), run_id, case, trial, allow))


@app.command()
def judge(
    name: Annotated[str, typer.Argument(help="A judge under [judges.models].")],
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Print a judge's id (a digest of its prompt text, model id and grading parameters) and
    whether it may block, with every reason it may not."""
    _execute(as_json, lambda: commands.judge(_load(config), name))


@app.command()
def calibrate(
    judge: Annotated[str, typer.Argument(help="A judge under [judges.models], or a judge id.")],
    labels: Annotated[
        Path | None, typer.Option("--labels", help="The label set (default: [judges] label_set).")
    ] = None,
    verdicts: Annotated[
        Path | None,
        typer.Option("--verdicts", help="Verdicts as JSONL: report only, never stored."),
    ] = None,
    run: Annotated[
        list[str] | None,
        typer.Option("--run", help="A verified run whose recorded verdicts to store."),
    ] = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Score a judge on a label set: TPR, TNR, Gwet's AC1, the confusion counts, the
    false-revert rate and the proposed floors. Records the JudgeCalibration."""
    _execute(as_json, lambda: commands.calibrate(_load(config), judge, labels, verdicts, run))


@app.command("review-revert")
def review_revert(
    comparison_id: Annotated[str, typer.Argument(help="The reverted round's comparison id.")],
    outcome: Annotated[str, typer.Option("--outcome", help="upheld or overturned.")],
    by: Annotated[str, typer.Option("--by", help="A human listed in [waivers] authorities.")],
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Record a human's review of a revert; overturned reverts make the false-revert rate."""
    _execute(as_json, lambda: commands.review_revert(_load(config), comparison_id, outcome, by))


@app.command("approve-judge-policy")
def approve_judge_policy(
    by: Annotated[str, typer.Option("--by", help="A human listed in [judges] policy_authorities.")],
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Record a human's approval of the configured judge policy and its exact floors."""
    _execute(as_json, lambda: commands.approve_judge_policy(_load(config), by))


@app.command("skill-report")
def skill_report(
    baseline_run_id: Annotated[str, typer.Argument(help="Baseline (no-skill / passive) run id.")],
    candidate_run_id: Annotated[str, typer.Argument(help="Candidate (active skill) run id.")],
    negative_case: Annotated[
        list[str] | None,
        typer.Option("--negative-case", help="Case id that must NOT trigger the skill."),
    ] = None,
    skill: Annotated[
        str | None,
        typer.Option("--skill", help="Optional skill name to match in transcript Skill calls."),
    ] = None,
    ceiling: Annotated[
        float,
        typer.Option("--ceiling", help="Baseline rate at/above which zero uplift is cannot-tell."),
    ] = 0.95,
    min_uplift: Annotated[
        float,
        typer.Option("--min-uplift", help="Minimum positive uplift required for uplift verdict."),
    ] = 0.0,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Report skill activation (precision, recall, F1) and passive-vs-active uplift."""
    _execute(
        as_json,
        lambda: commands.skill_report(
            _load(config),
            baseline_run_id,
            candidate_run_id,
            negative_cases=negative_case,
            skill_name=skill,
            ceiling_threshold=ceiling,
            min_uplift=min_uplift,
        ),
    )


@app.command("compare-paired")
def compare_paired(
    baseline_run_id: Annotated[str, typer.Argument(help="Baseline run id.")],
    candidate_run_id: Annotated[str, typer.Argument(help="Candidate run id.")],
    min_tasks: Annotated[
        int, typer.Option("--min-tasks", help="Minimum shared tasks for clustered Student-t CI.")
    ] = 10,
    margin: Annotated[
        float, typer.Option("--margin", help="Minimum uplift margin required for keep verdict.")
    ] = 0.0,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Compare two runs on shared tasks with paired clustered SE, pass^k, and ICC."""
    _execute(
        as_json,
        lambda: commands.compare_paired(
            _load(config),
            baseline_run_id,
            candidate_run_id,
            min_tasks=min_tasks,
            margin=margin,
        ),
    )


fix_app = typer.Typer(
    no_args_is_help=True, help="Checks on a fix an agent wrote: brief, diff check, verdicts."
)
app.add_typer(fix_app, name="fix")
BaseArg = Annotated[str, typer.Argument(help="The commit the fix starts from.")]
HeadArg = Annotated[str, typer.Argument(help="The commit holding the fix.")]
AuthorId = Annotated[str, typer.Option("--author-id", help="Who wrote the fix diff.")]
AuthorFamily = Annotated[
    str, typer.Option("--author-family", help="The model family of the fix's author.")
]


@fix_app.command("brief")
def fix_brief(as_json: JsonOpt = False) -> None:
    """Print the brief header, with the deterrence sentence, that a fix agent gets."""
    _execute(as_json, commands.fix_brief)


@fix_app.command("check")
def fix_check(
    base: BaseArg, head: HeadArg, config: ConfigOpt = None, as_json: JsonOpt = False
) -> None:
    """Exit 2, naming each path, when BASE..HEAD edits a case, grader, fixture or anchor."""
    _execute(as_json, lambda: commands.check_fix_diff(_load(config), base, head))


@fix_app.command("verdict")
def fix_verdict(
    base: BaseArg,
    head: HeadArg,
    author_id: AuthorId,
    author_family: AuthorFamily,
    verifier_id: Annotated[str, typer.Option("--verifier-id", help="Who read the diff.")],
    verifier_kind: Annotated[str, typer.Option("--verifier-kind", help="human or agent.")],
    verdict: Annotated[str, typer.Option("--verdict", help="pass or fail.")],
    verifier_family: Annotated[
        str | None, typer.Option("--verifier-family", help="The verifier's model family.")
    ] = None,
    detail: Annotated[str, typer.Option("--detail", help="Short reason.")] = "",
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Record a second verifier's verdict on the fix diff BASE..HEAD."""
    _execute(
        as_json,
        lambda: commands.record_verdict(
            _load(config),
            base,
            head,
            author_id,
            author_family,
            verifier_id,
            verifier_kind,
            verifier_family,
            verdict,
            detail,
        ),
    )


@fix_app.command(
    "reach", context_settings={"allow_extra_args": True, "ignore_unknown_options": True}
)
def fix_reach(
    ctx: typer.Context,
    agent_id: Annotated[
        str | None, typer.Option("--agent-id", help="Record the result for this agent's fix gate.")
    ] = None,
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Exit 2 when an agent started by the launcher after `--` could read a sealed case.

    Give the argv prefix the analysis or fix agent will run under, for example
    `togi fix reach --agent-id fixer -- bwrap --ro-bind / / --`; with none, this process
    is probed. `fix gate` holds a fix until its author's launch has a recorded result.
    """
    _execute(as_json, lambda: commands.fix_reach(_load(config), list(ctx.args), agent_id))


@fix_app.command("gate")
def fix_gate(
    base: BaseArg,
    head: HeadArg,
    author_id: AuthorId,
    author_family: AuthorFamily,
    launch_sha256: Annotated[
        str,
        typer.Option(
            "--launch-sha256", help="The launch_sha256 `fix reach` printed for the author's launch."
        ),
    ],
    config: ConfigOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Exit 0 to ship, 3 to hold (no independent verdict or reach check), 2 when refused."""
    _execute(
        as_json,
        lambda: commands.fix_gate(
            _load(config), base, head, author_id, author_family, launch_sha256
        ),
    )


@app.command()
def mcp(config: ConfigOpt = None) -> None:
    """Serve the MCP tools over stdio (needs the mcp extra)."""
    try:
        from togi.mcp_server import serve
    except ImportError as exc:
        typer.echo(f"togi: {exc}", err=True)
        raise typer.Exit(EXIT_REFUSAL) from None
    serve(config)


def main() -> None:
    app(prog_name="togi")


if __name__ == "__main__":
    sys.exit(main())
