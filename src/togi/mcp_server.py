"""`togi mcp`: the contract section 8 tools over stdio, on the official MCP Python SDK.

Each tool calls the same `togi.commands` function as its CLI command and returns the
payload `--json` prints, as JSON text and as structured content. A refusal or error returns the
CLI's `{error, exit_code}` payload with `is_error` set. The config is read at every call, from
the `--config` the server was started with or by searching upward from its working directory.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from togi.errors import install_line

try:
    from mcp.server import MCPServer
    from mcp.types import CallToolResult, TextContent
except ImportError as exc:  # the optional extra
    raise ImportError(f"the MCP server needs the mcp extra: {install_line('mcp')}") from exc

from togi import __version__, commands
from togi.commands import Outcome

INSTRUCTIONS = (
    "togi runs a repository's recorded agent eval suites and keeps hash-chained records. "
    "Call validate before run_suite, report to read a run's pass counts and bounds, compare to "
    "keep or revert a candidate run against its baseline, rounds to count the useful rounds, "
    "and verify to check a run's record chain."
)


def _result(fn: Callable[[], Outcome]) -> CallToolResult:
    (payload, _text, _code), failed = commands.invoke(fn)
    text = json.dumps(payload, indent=2, sort_keys=True, default=str)
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=json.loads(text),
        is_error=failed,
    )


def build_server(config: Path | None = None) -> MCPServer:
    server = MCPServer("togi", version=__version__, instructions=INSTRUCTIONS)

    def load() -> Any:
        return commands.load(config)

    @server.tool(description="List the suites the config declares, with their settings.")
    def list_suites() -> CallToolResult:
        return _result(lambda: commands.list_suites(load()))

    @server.tool(description="Check the config and every case; same JSON as `validate --json`.")
    def validate() -> CallToolResult:
        return _result(lambda: commands.validate(load()))

    @server.tool(
        description=(
            "Run a suite and return its SuiteRun and outcome totals, as `run --json` prints. "
            "arm is baseline or candidate; a candidate run names candidate_dimension. draft "
            "runs unadmitted cases into a draft run that nothing compares."
        )
    )
    def run_suite(
        suite: str,
        arm: str = "baseline",
        trials: int | None = None,
        cases: list[str] | None = None,
        candidate_dimension: str | None = None,
        artifact_digest: str | None = None,
        commit: str | None = None,
        draft: bool = False,
    ) -> CallToolResult:
        return _result(
            lambda: commands.run(
                load(),
                suite,
                arm=arm,
                candidate_dimension=candidate_dimension,
                trials=trials,
                case_ids=cases,
                artifact_digest=artifact_digest,
                commit=commit,
                draft=draft,
            )
        )

    @server.tool(description="A run's per-case pass counts with their failure-rate bounds.")
    def report(run_id: str) -> CallToolResult:
        return _result(lambda: commands.report(load(), run_id))

    @server.tool(
        description=(
            "Keep or revert: compare a candidate run with its baseline case by case and return "
            "the Comparison, as `compare --json` prints. baseline_run_id may be `latest`. "
            "confirm launches the fresh confirmation run of both arms a suspected regression "
            "needs. A key mismatch is an error naming each difference."
        )
    )
    def compare(
        baseline_run_id: str, candidate_run_id: str, confirm: bool = False
    ) -> CallToolResult:
        return _result(lambda: commands.compare(load(), baseline_run_id, candidate_run_id, confirm))

    @server.tool(
        description=(
            "Count the useful rounds (a confirmed regression or improvement, or a human's mark) "
            "and say whether the nightly job may be enabled; it needs two."
        )
    )
    def rounds() -> CallToolResult:
        return _result(lambda: commands.rounds(load()))

    @server.tool(
        description=(
            "Recompute a run's hash chain and signatures; an error names the first break. With "
            "rerun, run_id is a comparison id whose two arms run again from their pinned "
            "commits, which spends budget like any round."
        )
    )
    def verify(run_id: str, rerun: bool = False) -> CallToolResult:
        return _result(lambda: commands.verify(load(), run_id, rerun))

    @server.tool(
        description=(
            "A trial's transcript redacted for analysis: allowlisted fields as values, every "
            "other value as a sha256 hash, and no span a secret scanner flagged. allow adds "
            "field paths such as message.content[].text."
        )
    )
    def read_trace(
        run_id: str, case_id: str, trial: int = 1, allow: list[str] | None = None
    ) -> CallToolResult:
        return _result(lambda: commands.trace(load(), run_id, case_id, trial, allow))

    @server.tool(
        description=(
            "A configured model judge's id (a digest of its prompt text, model id and grading "
            "parameters), its model and family, as `judge --json` prints."
        )
    )
    def judge(name: str) -> CallToolResult:
        return _result(lambda: commands.judge(load(), name))

    @server.tool(
        description=(
            "Score a model judge on a label set (default [judges] label_set) from its verdicts "
            "file or recorded runs: TPR, TNR, Gwet's AC1, confusion counts, the false-revert "
            "rate, proposed floors and whether it may block, as `calibrate --json` prints. Only "
            "run_ids, verified and signed, store a calibration; a verdicts file is report-only."
        )
    )
    def calibrate(
        judge: str,
        labels: str | None = None,
        verdicts: str | None = None,
        run_ids: list[str] | None = None,
    ) -> CallToolResult:
        return _result(
            lambda: commands.calibrate(
                load(),
                judge,
                Path(labels) if labels else None,
                Path(verdicts) if verdicts else None,
                run_ids,
            )
        )

    @server.tool(
        description=(
            "Record a human's review of a reverted round: outcome upheld or overturned; by is a "
            "human listed in [waivers] authorities."
        )
    )
    def review_revert(comparison_id: str, outcome: str, by: str) -> CallToolResult:
        return _result(lambda: commands.review_revert(load(), comparison_id, outcome, by))

    @server.tool(
        description=(
            "Record a human's approval of the configured judge policy (policy_ref, confidence "
            "and floors); by is a human listed in [judges] policy_authorities."
        )
    )
    def approve_judge_policy(by: str) -> CallToolResult:
        return _result(lambda: commands.approve_judge_policy(load(), by))

    @server.tool(description="The loop-4 fix brief header, with the deterrence sentence verbatim.")
    def fix_brief() -> CallToolResult:
        return _result(commands.fix_brief)

    @server.tool(
        description=(
            "Check a loop-4 fix diff base..head: an error naming each path when it edits a "
            "case, grader, fixture, anchor, sealed case or the config."
        )
    )
    def check_fix_diff(base: str, head: str) -> CallToolResult:
        return _result(lambda: commands.check_fix_diff(load(), base, head))

    @server.tool(
        description=(
            "Record a second verifier's verdict (pass or fail) on the fix diff base..head. "
            "verifier_kind is human or agent; an agent names its model family."
        )
    )
    def record_fix_verdict(
        base: str,
        head: str,
        author_id: str,
        author_family: str,
        verifier_id: str,
        verifier_kind: str,
        verdict: str,
        verifier_family: str | None = None,
        detail: str = "",
    ) -> CallToolResult:
        return _result(
            lambda: commands.record_verdict(
                load(),
                base,
                head,
                author_id,
                author_family,
                verifier_id,
                verifier_kind,
                verifier_family,
                verdict,
                detail,
            )
        )

    @server.tool(
        description=(
            "Probe what an analysis or fix agent started under the launcher argv prefix could "
            "reach; an error names each sealed case or protected path it could read or write."
        )
    )
    def check_agent_reach(prefix: list[str], agent_id: str | None = None) -> CallToolResult:
        return _result(lambda: commands.fix_reach(load(), prefix, agent_id))

    @server.tool(
        description=(
            "Whether a loop-4 fix may ship: decision ship with a passing verdict from a verifier "
            "that is not the author and not of the author's model family and a passing reach "
            "check of the author's launch (launch_sha256 from check_agent_reach), hold otherwise."
        )
    )
    def fix_gate(
        base: str, head: str, author_id: str, author_family: str, launch_sha256: str
    ) -> CallToolResult:
        return _result(
            lambda: commands.fix_gate(load(), base, head, author_id, author_family, launch_sha256)
        )

    return server


def serve(config: Path | None = None) -> None:
    build_server(config).run()
