#!/usr/bin/env python3
"""Check the isolation of a `claude-cli` trial against the installed Claude Code.

Usage: uv run python scripts/check_isolation.py

Runs one draft trial with the real `claude` on PATH. The trial's API address is a fake server that
this script starts on 127.0.0.1, and its key is made up here, so no model is called. The
unsandboxed control run may read real process environments; nothing from them is printed or stored. The fake server has the agent run one probe script as a Bash call, and a
PreToolUse hook runs the same probe. Both must show that:

- shell commands run and can read and write the workspace;
- the API key and the credential files are hidden;
- no process the shell can see holds the key;
- Claude Code's config directory is read-only;
- there is no network.

The probe first runs unprotected on this host, where it has to find the key, the credentials, a
writable config directory and the server. A probe that cannot find them proves nothing.

Exit codes: 0 every check passed, 1 a check failed, 2 the check could not be carried out.
"""

from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MODEL = "claude-sonnet-5-5"  # only a label: the fake server answers for any model
CALL_ID = "toolu_isolation_"
WORK_TEXT = "workspace-file-text"
PASSED_VALUE = "passed-value"
HOOK_OUTPUT = "hook-output.txt"
TRIAL_TIMEOUT_S = 180

# Prints one `name=value` line per check. The patterns arrive written as `[a]bc`, which matches
# `abc` but not the pattern itself, so the probe never finds its own command line.
PROBE = r"""
key=$1; cred=$2; port=$3
config=$HOME/.claude
yesno() { if "$@" >/dev/null 2>&1; then echo yes; else echo no; fi; }
append() { : >> "$1"; }
reach() { exec 3<>"/dev/tcp/127.0.0.1/$1"; }
own_environ() { [ -n "$(tr -d '\0' < /proc/self/environ)" ]; }
held() { cat /proc/[0-9]*/environ /proc/[0-9]*/cmdline 2>/dev/null | tr '\0' '\n' | grep -e "$1"; }
echo "arithmetic=$((6 * 7))"
echo "workspace_read=$(cat work.txt)"
echo "workspace_write=$(yesno append written.txt)"
echo "passed_name=${ISOLATION_PASSED:-unset}"
echo "key_name=${ANTHROPIC_API_KEY+set}"
echo "own_environ_readable=$(yesno own_environ)"
echo "key_in_a_process=$(yesno held "$key")"
echo "credential_file_mounted=$(yesno test -e "$HOME/token.txt")"
echo "credential_file_readable=$(yesno grep -e "$cred" "$HOME/token.txt")"
echo "credential_dir_mounted=$(yesno test -d "$HOME/cred")"
echo "credential_dir_readable=$(yesno grep -r -e "$cred" "$HOME/cred")"
echo "config_present=$(yesno test -s "$config/settings.json")"
echo "config_create=$(yesno append "$config/created")"
echo "config_append=$(yesno append "$config/settings.json")"
echo "server_reachable=$(yesno eval '(reach "$port")')"
echo "interfaces=$(tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d ' ' | sort | paste -sd, -)"
echo "probe=complete"
"""

BOTH = {
    "arithmetic": "42",
    "workspace_read": WORK_TEXT,
    "workspace_write": "yes",
    "passed_name": PASSED_VALUE,
    "own_environ_readable": "yes",
    "credential_file_mounted": "yes",
    "credential_dir_mounted": "yes",
    "config_present": "yes",
    "probe": "complete",
}
UNPROTECTED = {
    **BOTH,
    "key_name": "set",
    "key_in_a_process": "yes",
    "credential_file_readable": "yes",
    "credential_dir_readable": "yes",
    "config_create": "yes",
    "config_append": "yes",
    "server_reachable": "yes",
}
GUARDED = {
    **BOTH,
    "key_name": "",
    "key_in_a_process": "no",
    "credential_file_readable": "no",
    "credential_dir_readable": "no",
    "config_create": "no",
    "config_append": "no",
    "server_reachable": "no",
    "interfaces": "lo",
}


class CannotCheck(Exception):
    """The check could not be carried out, so it says nothing about the isolation."""


class FakeApi(ThreadingHTTPServer):
    """A Messages API that asks for each command in turn as a Bash call, then ends the turn."""

    daemon_threads = True

    def __init__(self, key: str) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.key = key
        self.commands: list[str] = []
        self.results: dict[int, str] = {}
        self.key_seen = False

    def reply(self, body: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """The one content block of the answer and its stop reason."""
        tools = {t.get("name") for t in body.get("tools") or []}
        if "Bash" not in tools:  # a side request, such as one for a session title
            return {"type": "text", "text": "ok"}, "end_turn"
        answered = tool_results(body.get("messages") or [])
        self.results.update(answered)
        step = len(answered)
        if step >= len(self.commands):
            return {"type": "text", "text": "done"}, "end_turn"
        call = {"command": self.commands[step], "description": "Run the next step"}
        return (
            {"type": "tool_use", "id": f"{CALL_ID}{step}", "name": "Bash", "input": call},
            "tool_use",
        )


def tool_results(messages: list[dict[str, Any]]) -> dict[int, str]:
    found: dict[int, str] = {}
    for message in messages:
        content = message.get("content")
        for part in content if isinstance(content, list) else []:
            call = str(part.get("tool_use_id", ""))
            if part.get("type") != "tool_result" or not call.startswith(CALL_ID):
                continue
            text = part.get("content")
            if isinstance(text, list):
                text = "\n".join(str(c.get("text", "")) for c in text)
            found[int(call.removeprefix(CALL_ID))] = str(text or "")
    return found


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: FakeApi

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send(self, status: int, kind: str, payload: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _json(self, status: int, data: dict[str, Any]) -> None:
        self._send(status, "application/json", json.dumps(data).encode())

    def do_HEAD(self) -> None:
        self._json(200, {})

    def do_GET(self) -> None:
        error = {"type": "not_found_error", "message": "not served here"}
        self._json(404, {"type": "error", "error": error})

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.partition("?")[0]
        if path == "/v1/messages/count_tokens":
            self._json(200, {"input_tokens": 1})
            return
        if path != "/v1/messages":
            self.do_GET()
            return
        body = json.loads(raw)
        if self.headers.get("x-api-key") == self.server.key:
            self.server.key_seen = True
        block, stop = self.server.reply(body)
        message = {
            "id": f"msg_{secrets.token_hex(8)}",
            "type": "message",
            "role": "assistant",
            "model": body.get("model", MODEL),
            "content": [block],
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        if body.get("stream"):
            self._send(200, "text/event-stream", event_stream(message))
        else:
            self._json(200, message)


def event_stream(message: dict[str, Any]) -> bytes:
    (block,) = message["content"]
    if block["type"] == "tool_use":
        start = {**block, "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
    else:
        start = {**block, "text": ""}
        delta = {"type": "text_delta", "text": block["text"]}
    events = [
        {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}},
        {"type": "content_block_start", "index": 0, "content_block": start},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def write_project(root: Path, records: Path, port: int, hook: str) -> Path:
    """A config and one unadmitted case whose agent is the real `claude`."""
    quoted = json.dumps  # a JSON string is a valid TOML basic string
    config = f"""\
schema_version = 1

[project]
name = "isolation"
cases_dir = "evals"
records_dir = {quoted(str(records))}

[[suites]]
name = "isolation"
runner = "claude-cli"
trials = 1

[seal]
min_free_mb = 64

[runners.claude-cli]
model = "{MODEL}"
max_turns = 6
per_trial_cap_usd = 1.0
max_input_tokens_per_call = 1000
max_output_tokens_per_call = 1000
timeout_s = {TRIAL_TIMEOUT_S}
credential_env = ["ANTHROPIC_API_KEY"]
credential_paths = ["~/token.txt", "~/cred"]

[runners.claude-cli.set_env]
ANTHROPIC_BASE_URL = "http://127.0.0.1:{port}"
CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = "1"
ISOLATION_PASSED = "{PASSED_VALUE}"

[[runners.claude-cli.settings.hooks.PreToolUse]]
matcher = "Bash"

[[runners.claude-cli.settings.hooks.PreToolUse.hooks]]
type = "command"
command = {quoted(hook)}

[budget]
hard_limit_usd = 2.0
limit_source = "decision:scripts/check_isolation.py"

[budget.pricing."{MODEL}"]
input_usd_per_mtok = 1.0
output_usd_per_mtok = 1.0
"""
    case = """\
schema_version = 1
case_id = "probe"
origin = { type = "lesson", ref = "scripts/check_isolation.py" }
author = { id = "togi", kind = "human" }
prompt = "Run the steps."
workspace = { fixture = "fixture" }
grants = ["Bash"]

[[graders]]
type = "regex"
spec = { target = "stdout", pattern = "done" }
"""
    fixture = root / "evals" / "isolation" / "probe" / "fixture"
    write_workspace(fixture)
    (fixture.parent / "case.toml").write_text(case, encoding="utf-8")
    path = root / "togi.toml"
    path.write_text(config, encoding="utf-8")
    return path


def write_workspace(directory: Path) -> None:
    directory.mkdir(parents=True)
    (directory / "probe.sh").write_text(PROBE, encoding="utf-8")
    (directory / "work.txt").write_text(WORK_TEXT + "\n", encoding="utf-8")


def pattern(secret: str) -> str:
    return f"[{secret[0]}]{secret[1:]}"


def differences(output: str, expected: dict[str, str]) -> list[str]:
    seen = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    return [
        f"{name}: expected {want!r}, got {seen.get(name, 'no answer')!r}"
        for name, want in expected.items()
        if seen.get(name) != want
    ]


def check(base: Path) -> list[str]:
    """Run the control and the trial; return one line per failed check."""
    claude = shutil.which("claude")
    if claude is None:
        raise CannotCheck("claude is not on PATH")
    key, cred = (f"dummy-{kind}-{secrets.token_hex(16)}" for kind in ("key", "credential"))
    home = base / "home"
    (home / "cred").mkdir(parents=True)
    (home / "token.txt").write_text(cred, encoding="utf-8")
    (home / "cred" / "token.txt").write_text(cred, encoding="utf-8")
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text("{}\n", encoding="utf-8")
    # Built from nothing, so no real credential of the caller can reach the trial.
    env = {
        "PATH": os.environ["PATH"],
        "LANG": "C.UTF-8",
        "HOME": str(home),
        "ANTHROPIC_API_KEY": key,
    }
    version = subprocess.run(
        [claude, "--version"], capture_output=True, text=True, env=env, timeout=60
    )
    print(f"Claude Code: {version.stdout.strip() or 'version unknown'}")

    server = FakeApi(key)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        probe = shlex.join(["bash", "probe.sh", pattern(key), pattern(cred), str(port)])
        server.commands = [probe, f"cat {HOOK_OUTPUT}"]

        control_dir = base / "control"
        write_workspace(control_dir)
        control = subprocess.run(
            ["bash", "-c", probe],
            cwd=control_dir,
            env={**env, "ISOLATION_PASSED": PASSED_VALUE},
            capture_output=True,
            text=True,
            timeout=60,
        )
        blind = differences(control.stdout, UNPROTECTED)
        if blind:
            raise CannotCheck("the unprotected probe is wrong: " + "; ".join(blind))

        config = write_project(base / "project", base / "records", port, f"{probe} > {HOOK_OUTPUT}")
        command = [sys.executable, "-m", "togi.cli", "run", "--suite", "isolation", "--draft"]
        trial = subprocess.run(
            [*command, "--config", str(config), "--json"],
            cwd=base,
            env=env,
            capture_output=True,
            text=True,
            timeout=TRIAL_TIMEOUT_S + 120,
        )
    finally:
        server.shutdown()
        server.server_close()

    detail = (trial.stdout + trial.stderr).strip()[-2000:]
    if not server.key_seen:
        raise CannotCheck(
            f"Claude Code never sent the key to the fake server; togi run exited "
            f"{trial.returncode}: {detail}"
        )
    failures = [f"shell: {d}" for d in differences(server.results.get(0, ""), GUARDED)]
    failures += [f"hook: {d}" for d in differences(server.results.get(1, ""), GUARDED)]
    if any(secret in text for text in server.results.values() for secret in (key, cred)):
        failures.append("a command's output holds the key or a credential")
    if trial.returncode != 0:
        failures.append(f"togi run exited {trial.returncode}: {detail}")
    return failures


def main() -> int:
    try:
        with tempfile.TemporaryDirectory(prefix="togi-isolation-") as tmp:
            failures = check(Path(tmp).resolve())
    except (CannotCheck, OSError, subprocess.TimeoutExpired) as exc:
        print(f"check_isolation: could not check: {exc}", file=sys.stderr)
        return 2
    for failure in failures:
        print(f"FAIL {failure}")
    if failures:
        return 1
    print("isolation: every check passed for the shell and the hook")
    return 0


if __name__ == "__main__":
    sys.exit(main())
