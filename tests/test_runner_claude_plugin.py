"""The `claude-plugin` runner, driven through `togi run` with a fake `claude` on PATH."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.agents import (
    artifacts,
    install_fake,
    ledger,
    needs_bwrap,
    paid_project,
    records,
    run,
)
from tests.helpers import cli
from togi import plugins
from togi.store import Store

PLUGIN = {
    "fixture/.claude-plugin/plugin.json": '{"name": "greet"}',
    "fixture/skills/greet/SKILL.md": "---\nname: greet\n---\nReply with the greeting token.\n",
}
CASE = """
prompt = "Give me the greeting."
grants = ["Skill"]

[plugin]
path = "."
graders = [{ name = "token", type = "regex", pattern = "PROBE-1" }]

[[graders]]
type = "exit_code"
spec = { equals = 0 }
"""


def result_json(tmp_path: Path) -> dict[str, Any]:
    return json.loads((artifacts(tmp_path) / "result.json").read_text())


def summary(tmp_path: Path) -> dict[str, Any]:
    return json.loads((artifacts(tmp_path) / "stdout.txt").read_text())


def test_given_the_installed_package_when_runners_are_listed_then_claude_plugin_is_registered() -> (
    None
):
    assert plugins.runners()["claude-plugin"].name == "claude-plugin"


@needs_bwrap
def test_given_a_plugin_case_when_a_trial_runs_then_the_vendor_gets_the_cap_and_no_publish_and_the_with_arm_is_graded(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake(tmp_path, monkeypatch, {"total_cost": 0.07, "arm": {"passed": True}})
    cfg = paid_project(tmp_path, monkeypatch, "claude-plugin", CASE, files=PLUGIN)
    code, data = run(cfg)
    assert code == 0, data
    probe = result_json(tmp_path)["probe"]
    argv = probe["argv"]
    assert argv[:2] == ["plugin", "eval"]
    assert "--no-publish" in argv and "--trust-plugin" in argv
    assert argv[argv.index("--max-cost-usd") + 1] == "0.5"
    assert argv[argv.index("--runs") + 1] == "1"
    assert argv[argv.index("--ablation") + 1] == "with-without"
    assert argv[argv.index("--model") + 1] == "m-1"
    assert argv[argv.index("--allow-tools") + 1] == "Skill"
    assert probe["case"]["execution"] == {
        "prompt": "Give me the greeting.",
        "max_turns": 3,
        "timeout_seconds": 120,
        "allowed_tools": ["Skill"],
    }
    assert probe["case"]["graders"] == [{"name": "token", "type": "regex", "pattern": "PROBE-1"}]
    run_id = data["run"]["run_id"]
    assert data["run"]["plugin_arm"] == "with"
    (rec,) = records(tmp_path, run_id)
    assert (rec.outcome, rec.plugin_arm, rec.cost_usd) == ("pass", "with", pytest.approx(0.07))
    assert summary(tmp_path)["without"]["passed"] is False
    (entry,) = ledger(tmp_path).entries
    # The cap plus one run in flight: max_turns calls at the worst-case call price.
    assert entry.reserved_usd == pytest.approx(0.5 + 3 * 0.003)
    assert (entry.state, entry.actual_usd) == ("settled", pytest.approx(0.07))


@needs_bwrap
def test_given_the_with_arm_fails_when_graded_then_the_trial_fails(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake(tmp_path, monkeypatch, {"arm": {"passed": False}})
    cfg = paid_project(tmp_path, monkeypatch, "claude-plugin", CASE, files=PLUGIN)
    code, data = run(cfg)
    assert code == 5
    (rec,) = records(tmp_path, data["run"]["run_id"])
    assert rec.outcome == "fail"


@needs_bwrap
def test_given_a_run_error_naming_a_credential_failure_when_read_then_the_round_is_refused(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = "exit 1: API Error: Could not load credentials · Token is expired"
    install_fake(
        tmp_path,
        monkeypatch,
        {"total_cost": 0, "exit": 1, "arm": {"passed": False, "error": error}},
    )
    cfg = paid_project(tmp_path, monkeypatch, "claude-plugin", CASE, files=PLUGIN)
    code, data = run(cfg, trials=3)
    assert code == 2
    assert "credential error" in data["error"]
    (run_dir,) = (tmp_path / "rec" / "runs").iterdir()
    store = Store(tmp_path / "rec")
    assert store.read_records(run_dir.name) == []
    assert store.read_suite_run(run_dir.name).state == "invalid"


@needs_bwrap
def test_given_a_trial_when_the_agent_shell_looks_then_the_graders_and_vendor_output_are_hidden(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shell = [
        "cat .claude-plugin/plugin.json",
        "cat x/c/case.yaml",
        'ls "$(dirname "$CLAUDE_CODE_SHELL_PREFIX")/o"',
    ]
    install_fake(tmp_path, monkeypatch, {"shell": shell})
    cfg = paid_project(tmp_path, monkeypatch, "claude-plugin", CASE, files=PLUGIN)
    code, data = run(cfg)
    assert code == 0, data
    plugin_file, case_file, out_dir = result_json(tmp_path)["probe"]["shell"]
    assert '"greet"' in plugin_file["out"]
    assert "PROBE-1" not in case_file["out"]
    assert out_dir["out"] == ""


@needs_bwrap
def test_given_no_result_file_when_the_vendor_exits_then_usage_is_unresolved_and_the_round_fails(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake(tmp_path, monkeypatch, {"no_result": True, "exit": 1})
    cfg = paid_project(tmp_path, monkeypatch, "claude-plugin", CASE, files=PLUGIN)
    code, data = run(cfg)
    assert code == 2
    assert "unresolved" in data["error"]


@needs_bwrap
def test_given_a_with_without_launch_when_recorded_then_the_no_plugin_arm_is_its_own_chained_run(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake(tmp_path, monkeypatch, {"arm": {"passed": True, "cost": 0.004}})
    cfg = paid_project(tmp_path, monkeypatch, "claude-plugin", CASE, files=PLUGIN)
    code, data = run(cfg, trials=2)
    assert code == 0, data
    run_id = data["run"]["run_id"]
    store = Store(tmp_path / "rec")
    sibling = store.read_suite_run(f"{run_id}-without")
    assert (sibling.arm, sibling.plugin_arm, sibling.control_of, sibling.state) == (
        "baseline",
        "without",
        run_id,
        "complete",
    )
    without = records(tmp_path, sibling.run_id)
    with_arm = records(tmp_path, run_id)
    assert [(r.plugin_arm, r.outcome) for r in without] == [("without", "fail")] * 2
    assert [r.plugin_arm for r in with_arm] == ["with"] * 2
    assert {r.trial for r in without} == {1, 2}
    assert all(r.cost_usd == pytest.approx(0.004) for r in without)
    assert all(r.trace_ref.endswith("/without") for r in without)
    assert [w.comparability_key for w in without] == [r.comparability_key for r in with_arm]
    assert cli("verify", sibling.run_id, "--config", str(cfg)).exit_code == 0
    assert len(ledger(tmp_path).entries) == 2  # one launch per trial, settled once


@needs_bwrap
def test_given_a_plugin_run_when_compared_with_its_no_plugin_arm_then_the_delta_is_a_comparison_and_confirm_settles_it(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake(tmp_path, monkeypatch, {"arm": {"passed": True}})
    cfg = paid_project(tmp_path, monkeypatch, "claude-plugin", CASE, files=PLUGIN)
    with cfg.open("a", encoding="utf-8") as fh:
        fh.write("\n[compare]\nconfirm_trials = 6\n")
    _, data = run(cfg, trials=2)
    run_id = data["run"]["run_id"]

    result = cli("compare", f"{run_id}-without", run_id, "--config", str(cfg), "--json")
    delta = json.loads(result.stdout)
    assert (result.exit_code, delta["verdict"], delta["candidate_dimension"]) == (
        0,
        "keep",
        "plugin_arm",
    )
    assert delta["key_diff"] == []
    assert [(c["case_id"], c["status"]) for c in delta["improvements"]] == [("a", "suspected")]
    assert Store(tmp_path / "rec").read_suite_run(run_id).state == "complete"

    result = cli("compare", f"{run_id}-without", run_id, "--confirm", "--config", str(cfg), "--json")  # fmt: skip
    confirmed = json.loads(result.stdout)
    (entry,) = confirmed["improvements"]
    assert entry["status"] == "confirmed"
    assert entry["confirmation"] == {
        "baseline_passes": 0,
        "baseline_trials": 6,
        "candidate_passes": 6,
        "candidate_trials": 6,
    }
    without_conf, with_conf = confirmed["confirmation_run_ids"]
    assert without_conf == f"{with_conf}-without"
    rounds = json.loads(cli("rounds", "--config", str(cfg), "--json").stdout)
    assert (rounds["rounds"], rounds["useful"]) == (0, 0)


def test_given_a_paid_plugin_grader_when_the_case_loads_then_it_is_refused(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake(tmp_path, monkeypatch, {})
    paid = CASE.replace('type = "regex", pattern = "PROBE-1"', 'type = "llm", rubric = "r"')
    cfg = paid_project(tmp_path, monkeypatch, "claude-plugin", paid, files=PLUGIN)
    code, data = run(cfg)
    assert code == 2
    assert "not budgeted" in data["error"]
