"""The `claude-plugin` runner: one `claude plugin eval` invocation per trial, sandboxed.

The case's clone holds the plugin (at `[plugin].path`). For each trial the runner writes a
one-case suite beside it from the case's prompt, the runner's turn and time limits, the case's
grants and `[plugin].graders`, then runs it once per arm: `--runs 1`, the configured
`--ablation`, and the trial cap as `--max-cost-usd`, which the vendor checks before each run
launches. A run already in flight can pass the cap, so the declared overshoot is one run:
`max_turns` calls. `--no-publish` is always passed, so no report leaves the host.

The result is read from the `--json` file, written to a directory only the vendor process can
change. The graded arm is `with`: `exit_code` is 0 when its run passed and 1 when it failed (the
vendor's own exit status is kept in `usage`), and `stdout.txt` holds a summary of both arms. A run
error naming a credential failure is a host refusal, never a failing trial.

The `without` arm of the same launch is returned as the result's `control`, graded by the same
graders, and recorded as its own RoundRecords under plugin_arm `without`, so the plugin's
with-without delta is a comparison like any other. Its cost is the arm's own `costUsd`; the
`with` record keeps the launch's total, which the ledger settled.
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from togi import __version__
from togi.errors import CaseError
from togi.protocols import RunnerIdentity, TrialResult, TrialSpec, TrialWorkspace
from togi.records import EvalCase
from togi.runners.agent import (
    AgentSettings,
    agent_identity,
    credential_error,
    launch,
    read_text,
    trial_base,
)

SUITE_DIR = "x"  # trial-visible names stay neutral (vocabulary blinding)
CASE_NAME = "c"
OUT_DIR = "o"
RESULT_FILE = "r.json"
ARM_KEYS = ("passed", "score", "costUsd", "judgeCostUsd", "turns", "durationSeconds", "error")


class PluginSettings(AgentSettings):
    ablation: Literal["none", "with-without"] = "with-without"


def suite_case(case: EvalCase, settings: PluginSettings) -> dict[str, Any]:
    """The vendor case file; JSON is valid YAML, so no YAML writer is needed."""
    assert case.plugin is not None
    return {
        "schema_version": "1.1",
        "name": CASE_NAME,
        "description": CASE_NAME,
        "runs": 1,
        "execution": {
            "prompt": case.prompt,
            "max_turns": settings.max_turns,
            "timeout_seconds": int(settings.timeout_s),
            "allowed_tools": list(case.grants),
        },
        "graders": case.plugin.graders,
    }


def _first_run(arms: dict[str, Any], arm: str) -> dict[str, Any] | None:
    runs = arms.get(arm) or []
    return runs[0] if runs and isinstance(runs[0], dict) else None


def read_result(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(read_text(path, limit=50_000_000))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def total_cost(result: dict[str, Any] | None) -> float | None:
    if result is None:
        return None
    top = result.get("costUsd")
    if isinstance(top, int | float):
        return float(top)
    return None


def _copy_trace(run: dict[str, Any] | None, into: Path) -> Path | None:
    trace = Path(str(run.get("tracePath") or "")) if run else None
    if trace is None or not trace.is_absolute() or not trace.is_file():
        return None
    target = into / f"trace{trace.suffix}"
    shutil.copyfile(trace, target)
    return target


class ClaudePluginRunner:
    reach_checked = True  # it launches every trial through sandbox.wrap, so the reach check runs
    name = "claude-plugin"

    def __init__(self, settings: dict[str, Any]) -> None:
        self.settings = PluginSettings.model_validate(settings)

    def identity(self) -> RunnerIdentity:
        s = self.settings
        return agent_identity(
            s,
            __version__,
            overshoot_calls=s.max_turns,
            limits={"ablation": s.ablation, "runs_per_trial": 1},
            plugin_arm="with",
        )

    def argv(self, plugin_dir: Path, out: Path, grants: list[str]) -> list[str]:
        s = self.settings
        argv = ["plugin", "eval", str(plugin_dir), "--eval-dir", SUITE_DIR, "--case", CASE_NAME]
        argv += ["--runs", "1", "--ablation", s.ablation]
        argv += ["--max-cost-usd", str(s.per_trial_cap_usd), "--no-publish", "--trust-plugin"]
        argv += ["--model", s.model, "--json", str(out / RESULT_FILE)]
        argv += ["--output-dir", str(out / "results"), "--report", str(out / "report.html")]
        if grants:
            argv += ["--allow-tools", *grants]
        return argv

    def run_trial(self, case: EvalCase, workspace: TrialWorkspace, trial: TrialSpec) -> TrialResult:
        if case.plugin is None:
            raise CaseError(f"case {case.case_id}: the claude-plugin runner needs a [plugin] table")
        art = workspace.artifacts_dir
        stdout_path = art / "stdout.txt"
        stderr_path = art / "stderr.txt"
        vendor_out = art / "vendor-stdout.txt"
        plugin_dir = (workspace.path / case.plugin.path).resolve()
        suite_dir = plugin_dir / SUITE_DIR
        if not plugin_dir.is_relative_to(workspace.path) or suite_dir.exists():
            raise CaseError(f"case {case.case_id}: plugin.path is outside the clone or has ./x")
        (suite_dir / CASE_NAME).mkdir(parents=True)
        (suite_dir / CASE_NAME / "case.yaml").write_text(
            json.dumps(suite_case(case, self.settings), indent=2), encoding="utf-8"
        )
        out = trial_base(workspace) / OUT_DIR
        out.mkdir()
        started = datetime.now(UTC)
        state, code, pid = launch(
            self.settings,
            workspace,
            self.argv(plugin_dir, out, list(case.grants)),
            vendor_out,
            stderr_path,
            writable=(out,),
            hidden=(suite_dir,),
        )
        ended = datetime.now(UTC)
        result = read_result(out / RESULT_FILE)
        if result is not None:
            shutil.copyfile(out / RESULT_FILE, art / "result.json")
        cases = (result or {}).get("cases") or []
        arms = (cases[0].get("arms") or {}) if cases and isinstance(cases[0], dict) else {}
        with_run = _first_run(arms, "with")
        without_run = _first_run(arms, "without")
        summary = {
            "arm": "with",
            "with": {k: with_run.get(k) for k in ARM_KEYS} if with_run else None,
            "without": {k: without_run.get(k) for k in ARM_KEYS} if without_run else None,
            "partial": (result or {}).get("partial"),
        }
        stdout_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        errors = [str(r.get("error") or "") for r in (with_run, without_run) if r]
        refusal = credential_error(
            self.settings.credential_error_patterns, *errors, read_text(stderr_path)
        )
        usage = {
            "process_id": pid,
            "process_exit_code": code,
            "provider_cache_state": "unknown",
            "claude_version": (result or {}).get("claudeVersion"),
        }
        control = None
        if without_run is not None:
            control_dir = art / "without"
            control_dir.mkdir(exist_ok=True)
            control_out = control_dir / "stdout.txt"
            control_out.write_text(
                json.dumps({"arm": "without", "without": summary["without"]}, indent=2) + "\n",
                encoding="utf-8",
            )
            arm_cost = without_run.get("costUsd")
            control = TrialResult(
                exit_state=state,  # type: ignore[arg-type]
                exit_code=0 if without_run.get("passed") is True else 1,
                stdout_path=control_out,
                stderr_path=stderr_path,
                transcript_path=_copy_trace(without_run, control_dir),
                started_at=started,
                ended_at=ended,
                cost_usd=float(arm_cost) if isinstance(arm_cost, int | float) else None,
                usage=usage,
            )
        if with_run is None:
            exit_state, verdict = ("error" if state == "completed" else state), None
        else:
            exit_state, verdict = state, 0 if with_run.get("passed") is True else 1
        return TrialResult(
            exit_state=exit_state,  # type: ignore[arg-type]
            exit_code=verdict,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            transcript_path=_copy_trace(with_run, art),
            started_at=started,
            ended_at=ended,
            cost_usd=0.0 if pid is None else total_cost(result),
            usage=usage,
            refusal=f"credential error ({refusal})" if refusal else None,
            control=control if with_run is not None and not refusal else None,
        )
