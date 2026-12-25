"""The pre-trial reach check: a trial whose sandbox can reach a protected path never runs."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, write_case, write_config
from togi import plugins, sandbox
from togi.errors import IntegrityRefused
from togi.store import Store

PASSING = 'prompt = "true"\n[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'


def run(cfg: Path, suite: str = "s") -> tuple[int, dict]:
    result = cli("run", "--suite", suite, "--config", str(cfg), "--json")
    return result.exit_code, json.loads(result.stdout)


def project(tmp_path: Path, extra: str = "", suite_extra: str = "") -> Path:
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra=extra, suite_extra=suite_extra)
    write_case(tmp_path / "p", "a", PASSING)
    return cfg


def no_records(tmp_path: Path, run_id: str | None = None) -> bool:
    runs = sorted((tmp_path / "rec" / "runs").glob("*"))
    return all(not Store(tmp_path / "rec").read_records(r.name) for r in runs)


@needs_bwrap
def test_given_a_command_trial_when_it_writes_outside_its_clone_then_the_host_is_unchanged(
    tmp_path: Path,
) -> None:
    cases = tmp_path / "p" / "evals"
    records = tmp_path / "rec"
    body = (
        f'prompt = "echo x > {cases}/s/a/pwn; echo x > {records}/pwn; '
        f'ls {records}/keys && exit 1; exit 0"\n'
        '[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
    )
    cfg = write_config(tmp_path / "p", records)
    write_case(tmp_path / "p", "a", body)
    code, data = run(cfg)
    assert code == 0, data
    assert not (cases / "s" / "a" / "pwn").exists()
    assert not (records / "pwn").exists()


@needs_bwrap
def test_given_records_mounted_into_the_trial_when_a_round_starts_then_it_aborts_before_grading(
    tmp_path: Path,
) -> None:
    records = tmp_path / "rec"
    records.mkdir()
    cfg = project(tmp_path, extra=f'\n[runners.command]\nro_paths = ["{records}"]\n')
    code, data = run(cfg)
    assert code == 2
    assert "could reach protected paths" in data["error"]
    assert f"readable {records}" in data["error"]
    assert no_records(tmp_path)


@needs_bwrap
def test_given_a_read_write_mount_over_the_cases_when_a_round_starts_then_it_aborts(
    tmp_path: Path,
) -> None:
    cases = tmp_path / "p" / "evals"
    cfg = project(tmp_path, extra=f'\n[runners.command]\nrw_paths = ["{cases}"]\n')
    code, data = run(cfg)
    assert code == 2
    assert f"writable {cases}" in data["error"]
    assert no_records(tmp_path)


@needs_bwrap
def test_given_a_read_write_mount_holding_a_hard_link_to_a_case_when_a_round_starts_then_it_aborts(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    cfg = project(tmp_path, extra=f'\n[runners.command]\nrw_paths = ["{state}"]\n')
    case = tmp_path / "p" / "evals" / "s" / "a" / "case.toml"
    os.link(case, state / "innocent.txt")
    code, data = run(cfg)
    assert code == 2
    assert f"{state / 'innocent.txt'} is a hard link to {case}" in data["error"]
    assert no_records(tmp_path)


@needs_bwrap
def test_given_another_sealed_case_mounted_when_a_round_starts_then_it_aborts(
    tmp_path: Path,
) -> None:
    cases = tmp_path / "p" / "evals"
    sealed = '[[suites]]\nname = "hidden"\ntrials = 1\nsplit = "sealed"\n'
    cfg = project(tmp_path, extra=f'\n{sealed}\n[runners.command]\nro_paths = ["{cases}"]\n')
    write_case(tmp_path / "p", "h", PASSING, suite="hidden")
    code, data = run(cfg)
    assert code == 2
    assert f"readable {cases / 'hidden' / 'h'}" in data["error"]
    assert no_records(tmp_path)


@needs_bwrap
def test_given_a_sealed_case_when_its_own_trial_runs_then_it_may_read_its_own_case(
    tmp_path: Path,
) -> None:
    sealed = 'split = "sealed"'
    cfg = project(tmp_path, suite_extra=sealed)
    code, data = run(cfg)
    assert code == 0, data


@needs_bwrap
def test_given_a_writable_mount_of_a_protected_path_when_checked_then_the_trial_is_refused(
    tmp_path: Path,
) -> None:
    cases = tmp_path / "cases"
    (cases / "s").mkdir(parents=True)
    clone = tmp_path / "clone"
    clone.mkdir()
    jail = sandbox.Jail(
        mounts=(
            sandbox.Mount(clone, clone, writable=True),
            sandbox.Mount(cases / "s", tmp_path / "elsewhere", writable=True),
        ),
        cwd=clone,
    )
    protected = sandbox.Protected(write=(cases,), read=())
    with pytest.raises(IntegrityRefused, match=f"writable {tmp_path / 'elsewhere'}"):
        sandbox.wrap(sandbox.bwrap(), jail, None, ["true"], protected)
    assert sorted(os.listdir(cases / "s")) == []


@needs_bwrap
def test_given_no_protected_paths_when_a_trial_launches_then_it_is_refused(tmp_path: Path) -> None:
    jail = sandbox.Jail(mounts=(sandbox.Mount(tmp_path, tmp_path, writable=True),), cwd=tmp_path)
    with pytest.raises(IntegrityRefused, match="cannot be checked"):
        sandbox.wrap(sandbox.bwrap(), jail, None, ["true"], None)


def test_given_a_host_without_bubblewrap_when_a_command_round_starts_then_it_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("git", "bash", "sh"):
        found = next(
            Path(d) / name for d in os.environ["PATH"].split(":") if (Path(d) / name).exists()
        )
        (bindir / name).symlink_to(found)
    monkeypatch.setenv("PATH", str(bindir))
    cfg = project(tmp_path)
    code, data = run(cfg)
    assert code == 2
    assert "bubblewrap" in data["error"]
    assert no_records(tmp_path)


def test_given_a_bubblewrap_probe_that_does_not_finish_when_a_round_starts_then_it_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "bwrap").write_text("#!/bin/sh\nsleep 5\n")
    (bindir / "bwrap").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setattr(sandbox, "_probed", {})
    monkeypatch.setattr(sandbox, "PROBE_TIMEOUT_S", 0.5)
    cfg = project(tmp_path)
    code, data = run(cfg)
    assert code == 2
    assert "did not finish" in data["error"]
    assert no_records(tmp_path)


def test_given_a_hung_probe_with_a_child_when_it_times_out_then_the_whole_group_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    argv_file, pid_file = tmp_path / "argv", tmp_path / "child.pid"
    (bindir / "bwrap").write_text(
        f'#!/bin/sh\necho "$@" > {argv_file}\nsleep 60 &\necho $! > {pid_file}\nwait\n'
    )
    (bindir / "bwrap").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setattr(sandbox, "_probed", {})
    monkeypatch.setattr(sandbox, "PROBE_TIMEOUT_S", 1.0)
    code, data = run(project(tmp_path))
    assert code == 2
    assert "did not finish" in data["error"]
    assert "--die-with-parent" in argv_file.read_text().split(" -- ")[0].split()
    child = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def sealed_project(tmp_path: Path) -> tuple[Path, Path]:
    cases = tmp_path / "p" / "evals"
    sealed = '[[suites]]\nname = "hidden"\ntrials = 1\nsplit = "sealed"\n'
    cfg = project(tmp_path, extra=f"\n{sealed}")
    write_case(tmp_path / "p", "h", PASSING, suite="hidden")
    return cfg, cases / "hidden" / "h"


def reach(cfg: Path, *prefix: str) -> tuple[int, dict]:
    result = cli("fix", "reach", "--config", str(cfg), "--json", "--", *prefix)
    return result.exit_code, json.loads(result.stdout)


def test_given_an_unsandboxed_fix_agent_when_its_reach_is_checked_then_sealed_cases_refuse(
    tmp_path: Path,
) -> None:
    cfg, sealed = sealed_project(tmp_path)
    code, data = reach(cfg)
    assert code == 2
    assert f"readable {sealed}" in data["error"]


@needs_bwrap
def test_given_a_fix_agent_launcher_that_hides_the_repo_when_checked_then_it_passes(
    tmp_path: Path,
) -> None:
    cfg, _ = sealed_project(tmp_path)
    code, data = reach(cfg, sandbox.bwrap(), "--unshare-all", *sandbox.system_args(), "--")
    assert code == 0, data


@needs_bwrap
def test_given_a_fix_agent_launcher_that_mounts_the_cases_when_checked_then_it_is_refused(
    tmp_path: Path,
) -> None:
    cfg, sealed = sealed_project(tmp_path)
    cases = str(tmp_path / "p" / "evals")
    prefix = [sandbox.bwrap(), "--unshare-all", *sandbox.system_args()]
    code, data = reach(cfg, *prefix, "--ro-bind", cases, cases, "--")
    assert code == 2
    assert f"readable {sealed}" in data["error"]


class UncheckedRunner:
    """A runner plugin that never runs the reach check."""

    name = "unchecked"

    def __init__(self, settings: dict) -> None:
        self.settings = settings


def test_given_a_runner_plugin_that_does_not_declare_the_reach_check_when_a_round_starts_then_it_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed = plugins.runners()
    monkeypatch.setattr(plugins, "runners", lambda: {**installed, "unchecked": UncheckedRunner})
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    write_case(tmp_path / "p", "a", 'runner = "unchecked"\n' + PASSING)
    code, data = run(cfg)
    assert code == 2
    assert "does not declare reach_checked" in data["error"]
    assert no_records(tmp_path)
