"""The `inspect` runner, driven through `togi run` on Inspect's `mockllm/model`."""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, write_case, write_config
from togi import __version__
from togi.store import Store

needs_inspect = pytest.mark.skipif(
    importlib.util.find_spec("inspect_ai") is None, reason="the inspect extra is not installed"
)
TASK = """
from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import includes
from inspect_ai.solver import generate


@task
def echo(target: str = "Default output", samples: int = 1):
    return Task(
        dataset=[Sample(id=f"s{i}", input="say it", target=target) for i in range(samples)],
        solver=generate(),
        scorer=includes(),
    )
"""
CASE = """
prompt = ""
runner = "inspect"
inspect = {{ task = "task.py@echo", task_args = {args} }}

[[graders]]
type = "exit_code"
spec = {{ equals = 0 }}
"""
RUNNER = '\n[runners.inspect]\nmodel = "mockllm/model"\ntimeout_s = 300\n'


def project(tmp_path: Path, args: str = "{}") -> Path:
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra=RUNNER)
    write_case(tmp_path / "p", "a", CASE.format(args=args), files={"task.py": TASK})
    return cfg


def run(cfg: Path, trials: int) -> tuple[int, dict[str, Any]]:
    result = cli("run", "--suite", "s", "--trials", str(trials), "--config", str(cfg), "--json")
    return result.exit_code, json.loads(result.stdout)


@needs_bwrap
@needs_inspect
def test_given_an_inspect_task_when_a_suite_runs_k_trials_then_one_launch_scores_each_epoch_as_a_trial(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path)
    code, data = run(cfg, trials=3)
    assert code == 0, data
    run_id = data["run"]["run_id"]
    records = Store(tmp_path / "rec").read_records(run_id)
    assert sorted(r.trial for r in records) == [1, 2, 3]
    assert {r.outcome for r in records} == {"pass"}
    assert {r.comparability_key.agent_model for r in records} == {"mockllm/model"}
    assert {r.comparability_key.resource_limits["runner"] for r in records} == {
        f"inspect@{__version__}"
    }
    assert len({r.dependence.process_id for r in records}) == 1
    logs = list((tmp_path / "rec" / "runs" / run_id).glob("artifacts/a/*/inspect-log/*.json"))
    assert len(logs) == 1
    for trial in (1, 2, 3):
        summary = json.loads(
            (
                tmp_path / "rec" / "runs" / run_id / "artifacts" / "a" / str(trial) / "stdout.txt"
            ).read_text()
        )
        assert summary["epoch"] == trial and summary["scores"] == {"includes": "C"}
    report = cli("report", run_id, "--config", str(cfg), "--json")
    (entry,) = json.loads(report.stdout)["cases"]
    assert entry["label"] == "correlated"


@needs_bwrap
@needs_inspect
def test_given_a_target_the_model_misses_when_run_then_every_trial_fails_with_exit_5(
    tmp_path: Path,
) -> None:
    code, data = run(project(tmp_path, args='{ target = "never said" }'), trials=2)
    assert code == 5
    assert data["totals"] == {"pass": 0, "fail": 2, "error": 0}


@needs_bwrap
@needs_inspect
def test_given_a_task_with_two_samples_and_no_sample_id_when_run_then_the_trials_error(
    tmp_path: Path,
) -> None:
    code, data = run(project(tmp_path, args="{ samples = 2 }"), trials=1)
    assert code == 5
    assert data["totals"]["error"] == 1


def test_given_no_inspect_extra_when_an_inspect_case_runs_then_exit_2_names_the_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name, *a: None if name == "inspect_ai" else real(name)
    )
    code, data = run(project(tmp_path), trials=1)
    assert code == 2
    assert (
        "uv tool install 'togi[inspect] @ git+https://github.com/sergeiware/togi'" in data["error"]
    )


@needs_bwrap
@needs_inspect
def test_given_an_inspect_launcher_in_a_home_level_bin_when_run_then_its_interpreter_loads_and_the_parent_stays_unmounted(
    tmp_path: Path,
) -> None:
    if any(Path(sys.base_prefix).is_relative_to(d) for d in ("/usr", "/bin", "/lib")):
        pytest.skip("the test runner's Python is a system interpreter")
    script = shutil.which("inspect", path=str(Path(sys.executable).parent))
    assert script is not None, "the inspect extra installs an inspect console script"
    local = tmp_path / "h" / ".local"
    (local / "bin").mkdir(parents=True)
    (local / "bin" / "inspect").symlink_to(script)
    records = local / "state" / "rec"
    extra = RUNNER + f"executable = {json.dumps([str(local / 'bin' / 'inspect')])}\n"
    cfg = write_config(tmp_path / "p", records, extra=extra)
    write_case(tmp_path / "p", "a", CASE.format(args="{}"), files={"task.py": TASK})
    code, data = run(cfg, trials=1)
    assert code == 0, data
    assert data["totals"] == {"pass": 1, "fail": 0, "error": 0}


@needs_inspect
def test_given_an_inspect_executable_that_is_a_python_shim_script_when_run_then_exit_2_names_it_before_any_trial(
    tmp_path: Path,
) -> None:
    shim = tmp_path / "shim" / "bin" / "python3"
    shim.parent.mkdir(parents=True)
    shim.write_text('#!/usr/bin/env bash\nexec "$VIRTUAL_ENV/bin/python" "$@"\n', "utf-8")
    shim.chmod(0o755)
    extra = RUNNER + f"executable = {json.dumps([str(shim), '-m', 'inspect_ai'])}\n"
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra=extra)
    write_case(tmp_path / "p", "a", CASE.format(args="{}"), files={"task.py": TASK})
    code, data = run(cfg, trials=1)
    assert code == 2, data
    assert f"resolves to {shim}, a script (#!/usr/bin/env bash)" in data["error"]
    assert "[runners.inspect] executable" in data["error"]
    assert not (tmp_path / "rec" / "runs").exists()
