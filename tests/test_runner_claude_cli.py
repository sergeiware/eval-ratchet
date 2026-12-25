"""The `claude-cli` runner, driven through `togi run` with a fake `claude` on PATH."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.agents import (
    CRED_TEXT,
    KEY_VALUE,
    artifacts,
    install_fake,
    ledger,
    needs_bwrap,
    paid_project,
    records,
    run,
)
from tests.conftest import REPO_ROOT
from togi import plugins
from togi.seal import HOME_DIR

CASE = """
prompt = "Say the greeting."
grants = ["Bash", "Read"]

[[graders]]
type = "regex"
spec = { target = "stdout", pattern = "HELLO-7" }
"""


def probe(tmp_path: Path) -> dict[str, Any]:
    for line in (artifacts(tmp_path) / "transcript.jsonl").read_text().splitlines():
        event = json.loads(line)
        if event.get("type") == "probe":
            return event["data"]
    raise AssertionError("the fake left no probe event")


def test_given_the_installed_package_when_runners_are_listed_then_claude_cli_is_registered() -> (
    None
):
    found = plugins.runners()
    assert found["claude-cli"].name == "claude-cli"


@needs_bwrap
def test_given_a_trial_when_it_runs_then_claude_gets_the_cap_turn_limit_grants_and_prompt_and_the_cost_is_settled(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake(tmp_path, monkeypatch, {"result": "HELLO-7", "cost": 0.04, "tools": ["Bash"]})
    cfg = paid_project(tmp_path, monkeypatch, "claude-cli", CASE)
    code, data = run(cfg)
    assert code == 0, data
    seen = probe(tmp_path)
    argv = seen["argv"]
    assert argv[0] == "-p"
    assert argv[argv.index("--max-budget-usd") + 1] == "0.5"
    assert argv[argv.index("--max-turns") + 1] == "3"
    assert argv[argv.index("--model") + 1] == "m-1"
    assert argv[argv.index("--tools") + 1] == "Bash,Read"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert seen["stdin"] == "Say the greeting."
    (rec,) = records(tmp_path, data["run"]["run_id"])
    assert rec.outcome == "pass"
    assert rec.cost_usd == pytest.approx(0.04)
    assert rec.comparability_key.agent_model == "m-1"
    assert rec.comparability_key.resource_limits["per_trial_cap_usd"] == 0.5
    (entry,) = ledger(tmp_path).entries
    assert (entry.state, entry.actual_usd) == ("settled", pytest.approx(0.04))
    assert entry.reserved_usd == pytest.approx(0.5 + 0.003)


@needs_bwrap
def test_given_a_trial_when_it_starts_then_only_the_clone_and_enumerated_names_are_visible(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_repo = tmp_path / "fleet" / "some-repo"
    fleet_repo.mkdir(parents=True)
    (fleet_repo / "README.md").write_text("fleet")
    transcripts = isolated_home / "transcripts"
    transcripts.mkdir()
    (transcripts / "t.jsonl").write_text("{}")
    records_file = tmp_path / "rec" / "marker.txt"
    records_file.parent.mkdir(parents=True)
    records_file.write_text("records")
    case_file = tmp_path / "p" / "evals" / "s" / "a" / "case.toml"
    install_fake(
        tmp_path,
        monkeypatch,
        {
            "result": "HELLO-7",
            "read": [
                "work.txt",
                str(fleet_repo / "README.md"),
                str(transcripts / "t.jsonl"),
                str(records_file),
                str(case_file),
                str(REPO_ROOT / "pyproject.toml"),
            ],
        },
    )
    cfg = paid_project(
        tmp_path, monkeypatch, "claude-cli", CASE, files={"fixture/work.txt": "the work"}
    )
    code, data = run(cfg)
    assert code == 0, data
    seen = probe(tmp_path)
    assert seen["readable"] == {
        "work.txt": True,
        str(fleet_repo / "README.md"): False,
        str(transcripts / "t.jsonl"): False,
        str(records_file): False,
        str(case_file): False,
        str(REPO_ROOT / "pyproject.toml"): False,
    }
    allowed = {
        "PATH",
        "LANG",
        "HOME",
        "TMPDIR",
        "PWD",
        "SHLVL",
        "_",
        "CLAUDE_CODE_SHELL_PREFIX",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
        "PASSED_NAME",
        "SET_NAME",
        "DUMMY_PROVIDER_KEY",
    }
    assert set(seen["env_names"]) <= allowed
    assert {"PASSED_NAME", "SET_NAME"} <= set(seen["env_names"])
    assert "HOST_ONLY_NAME" not in seen["env_names"]
    assert Path(seen["cwd"]).name == "repo"


@needs_bwrap
def test_given_a_model_credential_when_the_agent_shell_runs_then_it_cannot_read_it(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shell = [
        'cat "$HOME/cred/token.txt"',
        'echo "key=${DUMMY_PROVIDER_KEY:-unset}"',
        f"grep -l {KEY_VALUE} /proc/*/environ",
        "cat /proc/net/dev",
        'echo changed > "$HOME/.claude/settings.json"',
    ]
    install_fake(
        tmp_path,
        monkeypatch,
        {
            "result": "HELLO-7",
            "read": ["~/cred/token.txt"],
            "env_values": ["DUMMY_PROVIDER_KEY"],
            "shell": shell,
        },
    )
    cfg = paid_project(tmp_path, monkeypatch, "claude-cli", CASE)
    code, data = run(cfg)
    assert code == 0, data
    seen = probe(tmp_path)
    # The agent process itself holds the credentials it needs to reach its provider.
    assert seen["env"]["DUMMY_PROVIDER_KEY"] == KEY_VALUE
    assert seen["readable"] == {"~/cred/token.txt": True}
    cat, key, environ, net, write = seen["shell"]
    assert CRED_TEXT not in cat["out"]
    assert key["out"].strip() == "key=unset"
    assert environ["out"] == ""
    interfaces = [ln.split(":")[0].strip() for ln in net["out"].splitlines()[2:]]
    assert interfaces == ["lo"]
    assert write["rc"] != 0


@needs_bwrap
def test_given_a_trial_when_its_settings_are_written_then_file_tools_are_denied_the_credential(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake(
        tmp_path, monkeypatch, {"result": "HELLO-7", "shell": ['cat "$HOME/.claude/settings.json"']}
    )
    cfg = paid_project(tmp_path, monkeypatch, "claude-cli", CASE)
    code, data = run(cfg)
    assert code == 0, data
    (shown,) = probe(tmp_path)["shell"]
    deny = json.loads(shown["out"])["permissions"]["deny"]
    suffix = f"/{HOME_DIR}/cred/**)"  # the credential, mounted under the trial HOME
    assert any(r.startswith("Read(//") and r.endswith(suffix) for r in deny)
    assert "Read(//proc/**)" in deny


@needs_bwrap
def test_given_an_expired_credential_when_the_trial_fails_then_the_round_is_refused_not_failed(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake(
        tmp_path,
        monkeypatch,
        {
            "result": "API Error: Could not load credentials from any provider",
            "is_error": True,
            "cost": 0,
            "exit": 1,
        },
    )
    cfg = paid_project(tmp_path, monkeypatch, "claude-cli", CASE)
    code, data = run(cfg, trials=3)
    assert code == 2
    assert "credential error" in data["error"]
    run_dirs = list((tmp_path / "rec" / "runs").iterdir())
    assert len(run_dirs) == 1
    assert records(tmp_path, run_dirs[0].name) == []
    assert [e.state for e in ledger(tmp_path).entries] == ["settled"]


@needs_bwrap
def test_given_a_trial_that_reports_no_cost_when_it_ends_then_the_round_fails(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake(tmp_path, monkeypatch, {"no_result": True, "exit": 1})
    cfg = paid_project(tmp_path, monkeypatch, "claude-cli", CASE)
    code, data = run(cfg, trials=2)
    assert code == 2
    assert "unresolved" in data["error"]
    assert [e.state for e in ledger(tmp_path).entries] == ["reserved"]


def test_given_no_bubblewrap_when_a_trial_would_start_then_the_round_is_refused_and_nothing_launches(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = install_fake(tmp_path, monkeypatch, {"result": "HELLO-7"})
    for tool in ("git", "bash", "sh"):
        found = next(
            Path(d) / tool for d in os.environ["PATH"].split(":") if (Path(d) / tool).exists()
        )
        (bindir / tool).symlink_to(found)
    monkeypatch.setenv("PATH", str(bindir))
    cfg = paid_project(tmp_path, monkeypatch, "claude-cli", CASE)
    code, data = run(cfg)
    assert code == 2
    assert "bubblewrap" in data["error"]
    assert not list((tmp_path / "rec" / "runs").glob("*/artifacts/a/1/transcript.jsonl"))
    assert [(e.state, e.actual_usd) for e in ledger(tmp_path).entries] == [("settled", 0.0)]


def test_given_bubblewrap_that_cannot_build_both_layers_when_a_trial_would_start_then_the_round_is_refused(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from togi import sandbox

    bindir = install_fake(tmp_path, monkeypatch, {"result": "HELLO-7"})
    fake_bwrap = bindir / "bwrap"
    fake_bwrap.write_text("#!/bin/sh\necho 'No permissions to create new namespace' >&2\nexit 1\n")
    fake_bwrap.chmod(0o755)
    monkeypatch.setattr(sandbox, "_probed", {})
    cfg = paid_project(tmp_path, monkeypatch, "claude-cli", CASE)
    code, data = run(cfg)
    assert code == 2
    assert "nested shell sandbox" in data["error"]
    assert not list((tmp_path / "rec" / "runs").glob("*/artifacts/a/1/transcript.jsonl"))


NAMESPACE_ERROR = (
    "Exit code 1\nbwrap: Creating new namespace failed: nesting depth or "
    "/proc/sys/user/max_*_namespaces exceeded (ENOSPC)"
)
MISSING_TOOL_ERROR = "Sandbox is required but failed to start: socat not installed"


@needs_bwrap
@pytest.mark.parametrize("message", [NAMESPACE_ERROR, MISSING_TOOL_ERROR])
def test_given_no_shell_command_could_start_when_the_trial_ends_then_the_round_is_refused_not_scored(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    install_fake(
        tmp_path,
        monkeypatch,
        {"result": "HELLO-7", "bash_results": [[message, True], [message, True]]},
    )
    cfg = paid_project(tmp_path, monkeypatch, "claude-cli", CASE)
    code, data = run(cfg)
    assert code == 2
    assert "shell" in data["error"]


@needs_bwrap
@pytest.mark.parametrize(
    "results",
    [
        [[NAMESPACE_ERROR, True], ["ok", False]],
        [["Exit code 1\n1 failed", True]],
        [[f"notes: {NAMESPACE_ERROR}", False]],
    ],
    ids=["one-command-ran", "a-test-failed", "a-command-printed-the-message"],
)
def test_given_a_shell_command_that_ran_when_the_trial_ends_then_the_trial_is_scored(
    tmp_path: Path,
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    results: list[list[object]],
) -> None:
    install_fake(tmp_path, monkeypatch, {"result": "HELLO-7", "bash_results": results})
    cfg = paid_project(tmp_path, monkeypatch, "claude-cli", CASE)
    code, data = run(cfg)
    assert code == 0, data
    (rec,) = records(tmp_path, data["run"]["run_id"])
    assert rec.outcome == "pass"
