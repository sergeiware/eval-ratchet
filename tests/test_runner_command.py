from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, write_case, write_config
from togi import plugins
from togi.errors import ConfigError
from togi.protocols import Runner, TrialSpec, TrialWorkspace
from togi.records import EvalCase
from togi.runners.command import CommandRunner
from togi.sandbox import Protected
from togi.store import Store

EXIT0 = """
[[graders]]
type = "exit_code"
spec = { equals = 0 }
"""


def run_case(tmp_path: Path, body: str, files: dict[str, str] | None = None, extra: str = ""):
    root = tmp_path / "p"
    cfg = write_config(root, tmp_path / "rec", extra=extra)
    write_case(root, "c1", body, files)
    result = cli("run", "--suite", "s", "--config", str(cfg))
    run_id = result.stdout.strip()
    store = Store(tmp_path / "rec")
    art = store.run_dir(run_id) / "artifacts" / "c1" / "1"
    return result, store.read_records(run_id), art


def test_given_the_installed_package_when_runners_are_discovered_then_command_is_registered() -> (
    None
):
    found = plugins.runners()
    assert found["command"] is CommandRunner
    assert isinstance(CommandRunner({}), Runner)
    assert {"exit_code", "command", "file_exists", "regex"} <= set(plugins.graders())


def test_given_an_unknown_runner_name_when_resolved_then_refused() -> None:
    with pytest.raises(ConfigError, match="unknown runner 'nope'"):
        plugins.runner_class("nope")


@needs_bwrap
def test_given_no_command_table_when_run_then_the_prompt_runs_with_bash_and_output_is_captured(
    tmp_path: Path,
) -> None:
    result, records, art = run_case(
        tmp_path, 'prompt = "echo OUT-MARK; echo ERR-MARK >&2"\n' + EXIT0
    )
    assert result.exit_code == 0, result.stderr
    assert (art / "stdout.txt").read_text() == "OUT-MARK\n"
    assert (art / "stderr.txt").read_text() == "ERR-MARK\n"
    assert records[0].trace_ref.endswith("artifacts/c1/1")
    record_json = records[0].model_dump_json()
    assert "OUT-MARK" not in record_json and "ERR-MARK" not in record_json


@needs_bwrap
def test_given_a_command_table_with_stdin_and_cwd_when_run_then_both_apply(tmp_path: Path) -> None:
    body = (
        """
prompt = "unused"

[command]
argv = ["bash", "-c", "pwd; cat"]
stdin_file = "input.txt"
cwd = "sub"
"""
        + EXIT0
    )
    result, _, art = run_case(
        tmp_path, body, {"input.txt": "from-stdin\n", "fixture/sub/keep.txt": "x\n"}
    )
    assert result.exit_code == 0, result.stderr
    lines = (art / "stdout.txt").read_text().splitlines()
    assert lines[0].endswith("/repo/sub")
    assert lines[1] == "from-stdin"


@needs_bwrap
def test_given_a_trial_past_its_timeout_when_run_then_it_is_killed_and_recorded_as_error(
    tmp_path: Path,
) -> None:
    result, records, _ = run_case(
        tmp_path,
        'prompt = "sleep 30"\n' + EXIT0,
        extra="\n[runners.command]\ntimeout_s = 0.5\n",
    )
    assert result.exit_code == 5
    assert records[0].outcome == "error"
    assert records[0].comparability_key.resource_limits["timeout_s"] == 0.5


def test_given_a_missing_executable_when_run_then_the_trial_is_an_error(tmp_path: Path) -> None:
    body = '[command]\nargv = ["togi-no-such-binary"]\n'
    result, records, art = run_case(tmp_path, 'prompt = "x"\n' + body + EXIT0)
    assert result.exit_code == 5
    assert records[0].outcome == "error"
    assert "could not start" in (art / "stderr.txt").read_text()


def test_given_a_runner_instance_when_identity_is_read_then_it_has_no_side_effects_and_does_not_spend(
    tmp_path: Path,
) -> None:
    before = set(os.listdir(tmp_path))
    ident = CommandRunner({"timeout_s": 7}).identity()
    assert set(os.listdir(tmp_path)) == before
    assert (ident.agent_model, ident.effort, ident.spends) == (None, None, False)
    assert ident.resource_limits == {"timeout_s": 7}


@needs_bwrap
def test_given_a_workspace_when_run_directly_then_only_the_workspace_and_artifacts_are_written(
    tmp_path: Path,
) -> None:
    clone, art, home, case_dir = (tmp_path / n for n in ("clone", "art", "home", "case"))
    for d in (clone, art, home, case_dir):
        d.mkdir()
    case = EvalCase.model_validate(
        {
            "case_id": "c",
            "suite": "s",
            "kind": "regression",
            "split": "development",
            "author": {"id": "a", "kind": "human"},
            "origin": {"type": "bug", "ref": "r"},
            "prompt": "echo hi > made.txt",
            "workspace": {"fixture": "fixture"},
            "graders": [{"type": "exit_code", "spec": {"equals": 0}}],
        }
    )
    nothing = Protected(write=(), read=())
    ws = TrialWorkspace(clone, art, (), "0" * 40, home, case_dir, protected=nothing)
    res = CommandRunner({}).run_trial(case, ws, TrialSpec("r", "c", 1, 0, 0))
    assert res.exit_state == "completed" and res.exit_code == 0
    assert (clone / "made.txt").read_text() == "hi\n"
    assert sorted(p.name for p in art.iterdir()) == ["stderr.txt", "stdout.txt"]
    assert res.started_at <= res.ended_at <= datetime.now(UTC)


def test_given_a_required_executable_missing_from_path_when_run_then_the_round_is_a_host_refusal(
    tmp_path: Path,
) -> None:
    body = (
        'prompt = "x"\n[command]\nargv = ["bash", "-c", "exit 0"]\n'
        'requires = ["bash", "no-such-tool-4f1c"]\n' + EXIT0
    )
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    write_case(tmp_path / "p", "c1", body)
    result = cli("run", "--suite", "s", "--config", str(cfg))
    assert result.exit_code == 2
    assert "missing from PATH: no-such-tool-4f1c" in result.stderr
    (run_dir,) = (tmp_path / "rec" / "runs").iterdir()
    store = Store(tmp_path / "rec")
    assert store.read_suite_run(run_dir.name).state == "invalid"
    assert store.read_records(run_dir.name) == []


@needs_bwrap
def test_given_every_required_executable_on_path_when_run_then_the_trial_runs(
    tmp_path: Path,
) -> None:
    body = 'prompt = "x"\n[command]\nargv = ["bash", "-c", "exit 0"]\nrequires = ["bash"]\n' + EXIT0
    result, records, _ = run_case(tmp_path, body)
    assert result.exit_code == 0, result.stderr
    assert [r.outcome for r in records] == ["pass"]
