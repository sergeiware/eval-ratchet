#!/usr/bin/env python3
"""A stand-in `claude` executable for tests: it never calls a model.

It reads `spec.json` beside itself and reports, as stream-json (for `-p`) or as a `--json` result
file (for `plugin eval`), what it was given and what it could reach: which paths it can read,
which environment names it sees, and what each probe command printed when run through the shell
guard in `CLAUDE_CODE_SHELL_PREFIX`, the way Claude Code runs a Bash tool call.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = json.loads((HERE / "spec.json").read_text())


def readable(path):
    try:
        with open(os.path.expanduser(path), "rb") as fh:
            fh.read(1)
        return True
    except OSError:
        return False


def observe(stdin_text):
    shell = []
    for cmd in SPEC.get("shell", []):
        out = subprocess.run(
            [os.environ["CLAUDE_CODE_SHELL_PREFIX"], cmd], capture_output=True, text=True
        )
        shell.append({"cmd": cmd, "rc": out.returncode, "out": out.stdout, "err": out.stderr})
    return {
        "argv": sys.argv[1:],
        "stdin": stdin_text,
        "cwd": os.getcwd(),
        "env_names": sorted(os.environ),
        "env": {k: os.environ.get(k) for k in SPEC.get("env_values", [])},
        "readable": {p: readable(p) for p in SPEC.get("read", [])},
        "shell": shell,
    }


def main():
    if sys.argv[1:3] == ["plugin", "eval"]:
        args = sys.argv[3:]
        plugin = Path(args[0])
        suite = args[args.index("--eval-dir") + 1]
        case = json.loads((plugin / suite / "c" / "case.yaml").read_text())
        probe = observe("")
        probe["case"] = case
        arm = SPEC.get("arm", {})
        run = {
            "passed": arm.get("passed", True),
            "score": 1.0,
            "costUsd": arm.get("cost", 0.01),
            "judgeCostUsd": 0,
            "turns": 2,
            "durationSeconds": 1,
            "error": arm.get("error"),
            "tracePath": None,
        }
        arms = {"with": [run]}
        if "with-without" in args:
            arms["without"] = [{**run, "passed": False, "score": 0.0}]
        result = {
            "schemaVersion": 1,
            "claudeVersion": "0.0.0-fake",
            "costUsd": SPEC.get("total_cost", 0.02),
            "partial": False,
            "cases": [{"name": "c", "arms": arms}],
            "probe": probe,
        }
        if not SPEC.get("no_result"):
            Path(args[args.index("--json") + 1]).write_text(json.dumps(result))
        sys.stderr.write(SPEC.get("stderr", ""))
        return SPEC.get("exit", 0)

    probe = observe(sys.stdin.read())
    print(json.dumps({"type": "system", "subtype": "init"}))
    print(json.dumps({"type": "probe", "data": probe}))
    for name in SPEC.get("tools", []):
        message = {"content": [{"type": "tool_use", "name": name, "input": {}}]}
        print(json.dumps({"type": "assistant", "message": message}))
    for i, (text, is_error) in enumerate(SPEC.get("bash_results", [])):
        call = {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {}}
        answer = {"type": "tool_result", "tool_use_id": f"t{i}", "content": text}
        print(json.dumps({"type": "assistant", "message": {"content": [call]}}))
        answer["is_error"] = is_error
        print(json.dumps({"type": "user", "message": {"content": [answer]}}))
    if not SPEC.get("no_result"):
        result = {
            "type": "result",
            "subtype": "success",
            "is_error": SPEC.get("is_error", False),
            "result": SPEC.get("result", "done"),
            "num_turns": 2,
            "total_cost_usd": SPEC.get("cost", 0.01),
            "usage": {"cache_read_input_tokens": SPEC.get("cache_read", 0)},
        }
        print(json.dumps(result))
    sys.stderr.write(SPEC.get("stderr", ""))
    return SPEC.get("exit", 0)


if __name__ == "__main__":
    sys.exit(main())
