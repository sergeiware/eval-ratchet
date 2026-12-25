"""The MCP server (contract section 8), driven through the SDK's own client."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, write_case, write_config
from togi.store import Store

needs_mcp = pytest.mark.skipif(
    importlib.util.find_spec("mcp") is None, reason="the mcp extra is not installed"
)
CASE = 'prompt = "true"\n[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
PLUGIN_MCP = Path(__file__).resolve().parents[1] / "plugins" / "claude-code" / ".mcp.json"
TOOLS = {"list_suites", "validate", "run_suite", "report", "compare", "rounds", "verify",
         "read_trace", "fix_brief", "check_fix_diff", "record_fix_verdict", "fix_gate",
         "check_agent_reach", "judge", "calibrate", "review_revert",
         "approve_judge_policy"}  # fmt: skip


def serve_once(go: Any) -> Any:
    import anyio  # installed with the mcp extra

    return anyio.run(go)


def project(tmp_path: Path) -> Path:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    write_case(tmp_path / "p", "a", CASE)
    return cfg


def call(cfg: Path, tool: str, args: dict[str, Any] | None = None) -> Any:
    from mcp import Client

    from togi.mcp_server import build_server

    async def go() -> Any:
        async with Client(build_server(cfg)) as client:
            return await client.call_tool(tool, args or {})

    return serve_once(go)


@needs_bwrap
@needs_mcp
def test_given_the_packaged_server_when_run_suite_is_called_then_it_returns_the_suite_run_the_store_holds(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path)
    result = call(cfg, "run_suite", {"suite": "s", "trials": 2})
    assert result.is_error is False
    payload = result.structured_content
    run_id = payload["run"]["run_id"]
    written = Store(tmp_path / "rec").read_suite_run(run_id).model_dump(mode="json")
    assert payload["run"] == json.loads(json.dumps(written, sort_keys=True, default=str))
    assert payload["totals"] == {"pass": 2, "fail": 0, "error": 0}
    assert json.loads(result.content[0].text) == payload
    cli_report = cli("report", run_id, "--config", str(cfg), "--json")
    assert call(cfg, "report", {"run_id": run_id}).structured_content == json.loads(
        cli_report.stdout
    )
    assert call(cfg, "verify", {"run_id": run_id}).structured_content["chain"] == "ok"


@needs_mcp
def test_given_the_server_when_tools_are_listed_then_they_are_the_contract_tools(
    tmp_path: Path,
) -> None:
    from mcp import Client

    from togi.mcp_server import build_server

    async def go() -> Any:
        async with Client(build_server(project(tmp_path))) as client:
            return await client.list_tools()

    tools = {t.name: t for t in serve_once(go).tools}
    assert set(tools) == TOOLS
    assert "Keep or revert" in tools["compare"].description


@needs_mcp
def test_given_an_unknown_suite_when_run_suite_is_called_then_it_returns_the_cli_refusal_as_an_error(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path)
    result = call(cfg, "run_suite", {"suite": "nope"})
    via_cli = cli("run", "--suite", "nope", "--config", str(cfg), "--json")
    assert result.is_error is True
    assert result.structured_content == json.loads(via_cli.stdout)
    assert result.structured_content["exit_code"] == 2 == via_cli.exit_code


@needs_mcp
def test_given_two_runs_when_compare_is_called_then_it_returns_the_comparison_compare_json_prints(
    tmp_path: Path,
) -> None:
    from tests.runs import fixture_run

    cfg = project(tmp_path)
    store = Store(tmp_path / "rec")
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppf"}, arm="candidate", minute=5)
    result = call(cfg, "compare", {"baseline_run_id": "base", "candidate_run_id": "cand"})
    assert result.is_error is False
    assert result.structured_content["verdict"] == "hold-for-confirmation"
    via_cli = cli("compare", "base", "cand", "--config", str(cfg), "--json")
    assert via_cli.exit_code == 3
    cli_data = json.loads(via_cli.stdout)
    for data in (cli_data, result.structured_content):
        data.pop("compared_at")
    assert result.structured_content == cli_data


@needs_mcp
def test_given_a_key_mismatch_when_compare_is_called_then_it_returns_the_refusal_as_an_error(
    tmp_path: Path,
) -> None:
    from tests.runs import fixture_run

    cfg = project(tmp_path)
    store = Store(tmp_path / "rec")
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(
        store, "cand", {"a": "ppp"}, arm="candidate", minute=5, key_overrides={"effort": "x"}
    )
    result = call(cfg, "compare", {"baseline_run_id": "base", "candidate_run_id": "cand"})
    assert result.is_error is True
    assert result.structured_content["exit_code"] == 2
    assert "effort differs outside the candidate dimension" in result.structured_content["error"]


@needs_bwrap
@needs_mcp
def test_given_the_plugin_registration_when_a_client_starts_it_over_stdio_then_it_runs_a_suite(
    tmp_path: Path,
) -> None:
    from mcp import Client, StdioServerParameters

    cfg = project(tmp_path)
    (server,) = json.loads(PLUGIN_MCP.read_text())["mcpServers"].values()
    params = StdioServerParameters(
        command=str(Path(sys.executable).parent / server["command"]),
        args=server["args"],
        cwd=cfg.parent,
    )

    async def go() -> Any:
        async with Client(params) as client:
            return await client.call_tool("run_suite", {"suite": "s"})

    result = serve_once(go)
    assert result.is_error is False
    run_id = result.structured_content["run"]["run_id"]
    assert Store(tmp_path / "rec").read_suite_run(run_id).state == "complete"


def test_given_no_mcp_extra_when_mcp_is_started_then_it_exits_2_naming_the_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "mcp", None)
    monkeypatch.setitem(sys.modules, "mcp.server", None)
    monkeypatch.delitem(sys.modules, "togi.mcp_server", raising=False)
    result = cli("mcp", "--config", str(project(tmp_path)))
    assert result.exit_code == 2
    assert "uv tool install 'togi[mcp] @ git+https://github.com/sergeiware/togi'" in result.stderr
