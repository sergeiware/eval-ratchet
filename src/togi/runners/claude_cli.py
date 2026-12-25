"""The `claude-cli` runner: one headless `claude -p` session per trial, sandboxed.

The trial's cap goes to `--max-budget-usd`, its turn limit to `--max-turns` and the per-call output
maximum to `CLAUDE_CODE_MAX_OUTPUT_TOKENS`. Claude Code stops after the call that crosses its cap,
so the declared overshoot is one call. The prompt is fed on stdin; the stream-json events are the
transcript, and the final `result` event gives the answer text (written to `stdout.txt` for the
graders), the cost and the turn count.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from togi import __version__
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

PROMPT_FILE = "i"
SHELL_DOWN = ("bwrap: ", "Sandbox is required but failed")


def parse_stream(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """The final `result` event (or None) and the ordered tool names the agent called."""
    result: dict[str, Any] | None = None
    tools: list[str] = []
    for line in read_text(path, limit=50_000_000).splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            result = event
        elif event.get("type") == "assistant":
            content = (event.get("message") or {}).get("content") or []
            tools += [
                c.get("name", "")
                for c in content
                if isinstance(c, dict) and c.get("type") == "tool_use"
            ]
    return result, tools


def shell_down(path: Path) -> str | None:
    """The error of the last Bash call, when the agent made some and none of them could start."""
    calls: set[str] = set()
    last: str | None = None
    for line in read_text(path, limit=50_000_000).splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") not in ("assistant", "user"):
            continue
        content = (event.get("message") or {}).get("content")
        for part in content if isinstance(content, list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use" and part.get("name") == "Bash":
                calls.add(str(part.get("id")))
            elif part.get("type") == "tool_result" and part.get("tool_use_id") in calls:
                text = _result_text(part.get("content"))
                message = next((ln for ln in text.splitlines() if ln.startswith(SHELL_DOWN)), None)
                if not part.get("is_error") or message is None:
                    return None
                last = message
    return last


def _result_text(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return str(content or "")


def cache_state(result: dict[str, Any] | None) -> str | None:
    if result is None:
        return None
    usage = result.get("usage") or {}
    return "warm" if usage.get("cache_read_input_tokens") else "cold"


class ClaudeCliRunner:
    reach_checked = True  # it launches every trial through sandbox.wrap, so the reach check runs
    name = "claude-cli"

    def __init__(self, settings: dict[str, Any]) -> None:
        self.settings = AgentSettings.model_validate(settings)

    def identity(self) -> RunnerIdentity:
        return agent_identity(self.settings, __version__, overshoot_calls=1, limits={})

    def argv(self, case: EvalCase) -> list[str]:
        s = self.settings
        tools = ",".join(case.grants)
        argv = ["-p", "--output-format", "stream-json", "--verbose", "--model", s.model]
        argv += ["--max-turns", str(s.max_turns), "--max-budget-usd", str(s.per_trial_cap_usd)]
        argv += ["--tools", tools]
        if tools:
            argv += ["--allowedTools", tools]
        if s.effort:
            argv += ["--effort", s.effort]
        return argv

    def run_trial(self, case: EvalCase, workspace: TrialWorkspace, trial: TrialSpec) -> TrialResult:
        art = workspace.artifacts_dir
        transcript = art / "transcript.jsonl"
        stdout_path = art / "stdout.txt"
        stderr_path = art / "stderr.txt"
        prompt = trial_base(workspace) / PROMPT_FILE
        prompt.write_text(case.prompt, encoding="utf-8")
        started = datetime.now(UTC)
        state, code, pid = launch(
            self.settings, workspace, self.argv(case), transcript, stderr_path, prompt
        )
        ended = datetime.now(UTC)
        result, tools = parse_stream(transcript)
        answer = str(result.get("result", "")) if result else ""
        stdout_path.write_text(answer, encoding="utf-8")
        refusal = None
        if result is None or result.get("is_error") or code not in (0, None):
            refusal = credential_error(
                self.settings.credential_error_patterns, answer, read_text(stderr_path)
            )
        dead = shell_down(transcript)
        reason = f"credential error ({refusal})" if refusal else None
        if reason is None and dead:
            reason = f"no shell command of the agent could start ({dead[:160]})"
        if pid is None:
            cost: float | None = 0.0  # the sandbox never started, so nothing was spent
        else:
            raw = result.get("total_cost_usd") if result else None
            cost = float(raw) if isinstance(raw, int | float) else None
        return TrialResult(
            exit_state=state,  # type: ignore[arg-type]
            exit_code=code,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            transcript_path=transcript,
            started_at=started,
            ended_at=ended,
            tool_calls=tools,
            cost_usd=cost,
            usage={
                "process_id": pid,
                "provider_cache_state": cache_state(result),
                "num_turns": result.get("num_turns") if result else None,
                "subtype": result.get("subtype") if result else None,
            },
            refusal=reason,
        )
