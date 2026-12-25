"""Shared set-up for the Claude Code runner tests: a fake `claude` on PATH and a paid config."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import cli, write_case, write_config
from togi.errors import EnvironmentRefused
from togi.records import BudgetLedger, RoundRecord
from togi.sandbox import bwrap
from togi.store import Store

FAKE = Path(__file__).resolve().parent / "fakes" / "claude.py"
DECISION = "decision:docs/plans/example.md#D-8"
KEY_VALUE = "dummy-provider-key-value-7c1e"
CRED_TEXT = "dummy-credential-file-4b2a"


def bwrap_usable() -> bool:
    try:
        bwrap()
    except EnvironmentRefused:
        return False
    return True


needs_bwrap = pytest.mark.skipif(
    not bwrap_usable(), reason="bubblewrap cannot create a sandbox on this host"
)


def install_fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spec: dict[str, Any]) -> Path:
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    target = bindir / "claude"
    shutil.copyfile(FAKE, target)
    target.chmod(0o755)
    (bindir / "spec.json").write_text(json.dumps(spec))
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return bindir


def runner_table(name: str, extra: str = "") -> str:
    return f"""
[runners.{name}]
model = "m-1"
max_turns = 3
per_trial_cap_usd = 0.5
max_input_tokens_per_call = 1000
max_output_tokens_per_call = 1000
timeout_s = 120
pass_env = ["PASSED_NAME"]
set_env = {{ SET_NAME = "set-value" }}
credential_env = ["DUMMY_PROVIDER_KEY"]
credential_paths = ["~/cred"]
credential_error_patterns = ["Could not load credentials"]
{extra}

[budget]
hard_limit_usd = 2.0
limit_source = "{DECISION}"

[budget.pricing."m-1"]
input_usd_per_mtok = 1.0
output_usd_per_mtok = 2.0
"""


def paid_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runner: str,
    case_body: str,
    runner_extra: str = "",
    files: dict[str, str] | None = None,
) -> Path:
    """A config with one case on `runner`, a dummy credential, and host-only environment."""
    home = Path(os.environ["HOME"])
    (home / "cred").mkdir()
    (home / "cred" / "token.txt").write_text(CRED_TEXT)
    monkeypatch.setenv("DUMMY_PROVIDER_KEY", KEY_VALUE)
    monkeypatch.setenv("PASSED_NAME", "passed-value")
    monkeypatch.setenv("HOST_ONLY_NAME", "host-only-value")
    cfg = write_config(
        tmp_path / "p",
        tmp_path / "rec",
        extra=runner_table(runner, runner_extra),
        suite_extra=f'runner = "{runner}"',
    )
    write_case(tmp_path / "p", "a", case_body, files=files)
    return cfg


def run(cfg: Path, trials: int = 1) -> tuple[int, dict[str, Any]]:
    result = cli("run", "--suite", "s", "--trials", str(trials), "--config", str(cfg), "--json")
    return result.exit_code, json.loads(result.stdout)


def records(tmp_path: Path, run_id: str) -> list[RoundRecord]:
    return Store(tmp_path / "rec").read_records(run_id)


def ledger(tmp_path: Path) -> BudgetLedger:
    (path,) = sorted((tmp_path / "rec" / "ledgers").glob("*.json"))
    return BudgetLedger.model_validate_json(path.read_text())


def artifacts(tmp_path: Path) -> Path:
    (path,) = sorted((tmp_path / "rec" / "runs").glob("*/artifacts/a/1"))
    return path
