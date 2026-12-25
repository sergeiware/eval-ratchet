"""The budget ledger (design T-1.4), driven through `togi run` and `togi admit`."""

from __future__ import annotations

import dataclasses
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import cli, write_case, write_config
from togi import plugins
from togi.budget import Ledger
from togi.config import Budget
from togi.errors import BudgetExceeded, BudgetRefused
from togi.protocols import RunnerIdentity, TrialResult
from togi.records import BudgetLedger
from togi.store import Store

CASE = 'prompt = "go"\n[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
DECISION = "decision:docs/plans/example.md#D-8"
# 1000 input and 1000 output tokens at 1 and 2 USD per million: 0.003 USD per call.
PRICING = '[budget.pricing."m-1"]\ninput_usd_per_mtok = 1.0\noutput_usd_per_mtok = 2.0\n'
CALL = 0.003


class SpendingRunner:
    """A stand-in agent runner: it spends what its settings say and logs every launch."""

    name = "spender"
    reach_checked = True  # a stand-in that starts no trial process, so there is nothing to probe

    def __init__(self, settings: dict[str, Any]) -> None:
        self.settings = settings

    def identity(self) -> RunnerIdentity:
        return RunnerIdentity(
            agent_model=self.settings.get("model", "m-1"),
            effort=None,
            runner_version="1",
            resource_limits={},
            spends=True,
            per_trial_cap_usd=None if self.settings.get("cap") == "none" else 0.5,
            call_max_input_tokens=1000,
            call_max_output_tokens=1000,
            overshoot_calls=self.settings.get("overshoot_calls", 1),
        )

    def run_trial(self, case: Any, workspace: Any, trial: Any) -> TrialResult:
        with Path(self.settings["launches"]).open("a") as fh:
            fh.write(f"{trial.trial}\n")
        out = workspace.artifacts_dir / "stdout.txt"
        out.write_text("ok\n")
        now = datetime.now(UTC)
        cost = self.settings.get("cost", 0.1)
        return TrialResult(
            exit_state="completed",
            exit_code=0,
            stdout_path=out,
            stderr_path=None,
            transcript_path=None,
            started_at=now,
            ended_at=now,
            cost_usd=None if cost == "unknown" else cost,
        )


class BatchSpendingRunner(SpendingRunner):
    """A spending runner that launches every trial of a case at once, as Inspect epochs do."""

    def __init__(self, settings: dict[str, Any]) -> None:
        super().__init__(settings)
        self.held: set[int] = set()

    def identity(self) -> RunnerIdentity:
        return dataclasses.replace(super().identity(), batch_trials=True)

    def holds_result(self, trial: Any) -> bool:
        return trial.trial in self.held

    def run_trial(self, case: Any, workspace: Any, trial: Any) -> TrialResult:
        if trial.trial not in self.held:
            with Path(self.settings["launches"]).open("a") as fh:
                fh.write("launch\n")
            self.held = set(range(1, trial.trials + 1))
        self.held.discard(trial.trial)
        out = workspace.artifacts_dir / "stdout.txt"
        out.write_text("ok\n")
        now = datetime.now(UTC)
        return TrialResult("completed", 0, out, None, None, now, now, cost_usd=0.1)


@pytest.fixture
def spender(monkeypatch: pytest.MonkeyPatch) -> None:
    installed = plugins.runners()
    monkeypatch.setattr(
        plugins,
        "runners",
        lambda: {**installed, "spender": SpendingRunner, "batch-spender": BatchSpendingRunner},
    )


def setup(
    tmp_path: Path,
    budget: str,
    runner: str = "",
    suite_extra: str = "",
    pricing: str = PRICING,
) -> tuple[Path, Path]:
    launches = tmp_path / "launches.txt"
    extra = f'\n[runners.spender]\nlaunches = "{launches}"\n{runner}\n[budget]\n{budget}\n{pricing}'
    cfg = write_config(
        tmp_path / "p",
        tmp_path / "rec",
        extra=extra,
        suite_extra='runner = "spender"\n' + suite_extra,
    )
    write_case(tmp_path / "p", "a", CASE)
    return cfg, launches


def run(cfg: Path, trials: int = 1) -> tuple[int, dict[str, Any]]:
    result = cli("run", "--suite", "s", "--trials", str(trials), "--config", str(cfg), "--json")
    return result.exit_code, json.loads(result.stdout)


def launches(path: Path) -> int:
    return len(path.read_text().splitlines()) if path.exists() else 0


def ledgers(tmp_path: Path) -> list[BudgetLedger]:
    root = tmp_path / "rec" / "ledgers"
    return [BudgetLedger.model_validate_json(p.read_text()) for p in sorted(root.glob("*.json"))]


def test_given_headroom_when_an_agent_trial_runs_then_cap_plus_overshoot_is_reserved_and_settled_to_actual(
    tmp_path: Path, spender: None
) -> None:
    cfg, log = setup(tmp_path, f'hard_limit_usd = 2.0\nlimit_source = "{DECISION}"')
    code, data = run(cfg, trials=2)
    assert code == 0
    assert launches(log) == 2
    (ledger,) = ledgers(tmp_path)
    assert ledger.round_id == data["run"]["run_id"]
    assert ledger.limit_source == DECISION
    assert [e.state for e in ledger.entries] == ["settled", "settled"]
    for entry in ledger.entries:
        assert entry.reserved_usd == pytest.approx(0.5 + CALL)
        assert entry.actual_usd == pytest.approx(0.1)
    records = Store(tmp_path / "rec").read_records(data["run"]["run_id"])
    assert [r.cost_usd for r in records] == [pytest.approx(0.1)] * 2


def test_given_a_reservation_past_the_hard_limit_when_a_trial_would_launch_then_the_launch_is_refused(
    tmp_path: Path, spender: None
) -> None:
    cfg, log = setup(tmp_path, f'hard_limit_usd = 0.55\nlimit_source = "{DECISION}"')
    code, data = run(cfg, trials=2)
    assert code == 2
    assert "hard limit" in data["error"]
    assert launches(log) == 1
    (ledger,) = ledgers(tmp_path)
    assert [e.state for e in ledger.entries] == ["settled", "refused"]
    run_id = ledger.round_id
    assert Store(tmp_path / "rec").read_suite_run(run_id).state == "invalid"


def test_given_a_model_with_no_price_when_a_round_starts_then_it_is_refused_before_any_launch(
    tmp_path: Path, spender: None
) -> None:
    cfg, log = setup(
        tmp_path, f'hard_limit_usd = 2.0\nlimit_source = "{DECISION}"', runner='model = "m-2"'
    )
    code, data = run(cfg)
    assert code == 2
    assert "pricing is unknown for model 'm-2'" in data["error"]
    assert launches(log) == 0
    assert not (tmp_path / "rec" / "runs").exists()


def test_given_a_charge_beyond_its_reservation_when_usage_arrives_then_the_overshoot_is_recorded_and_the_round_fails(
    tmp_path: Path, spender: None
) -> None:
    cfg, log = setup(
        tmp_path, f'hard_limit_usd = 5.0\nlimit_source = "{DECISION}"', runner="cost = 0.9"
    )
    code, data = run(cfg, trials=3)
    assert code == 2
    assert "beyond its" in data["error"]
    assert launches(log) == 1
    (ledger,) = ledgers(tmp_path)
    (entry,) = ledger.entries
    assert entry.state == "overshoot"
    assert entry.actual_usd == pytest.approx(0.9)
    assert entry.overshoot_usd == pytest.approx(0.9 - 0.5 - CALL)
    store = Store(tmp_path / "rec")
    assert store.read_suite_run(ledger.round_id).state == "invalid"
    assert len(store.read_records(ledger.round_id)) == 1


def test_given_an_overshoot_when_another_call_is_reserved_then_it_is_refused(
    tmp_path: Path,
) -> None:
    ledger = _ledger(Budget(hard_limit_usd=5.0, limit_source=DECISION), tmp_path / "l.json")
    ledger.reserve("t1", 0.5)
    with pytest.raises(BudgetExceeded):
        ledger.settle("t1", 0.8)
    with pytest.raises(BudgetRefused, match="disabled"):
        ledger.reserve("t2", 0.1)


def test_given_usage_that_never_arrives_when_a_trial_ends_then_the_reservation_stays_counted_and_the_round_fails(
    tmp_path: Path, spender: None
) -> None:
    cfg, _ = setup(
        tmp_path, f'hard_limit_usd = 2.0\nlimit_source = "{DECISION}"', runner='cost = "unknown"'
    )
    code, data = run(cfg, trials=2)
    assert code == 2
    assert "unresolved" in data["error"]
    (ledger,) = ledgers(tmp_path)
    assert [e.state for e in ledger.entries] == ["reserved"]
    assert Ledger.committed_usd(ledger) == pytest.approx(0.5 + CALL)


@pytest.mark.parametrize(
    "budget",
    [
        "hard_limit_usd = 2.0",
        'hard_limit_usd = 2.0\nlimit_source = "my notes"',
        f'limit_source = "{DECISION}"',
    ],
    ids=["no-source", "not-a-decision", "no-hard-limit"],
)
def test_given_a_limit_without_a_decision_record_when_a_paid_round_starts_then_it_is_refused(
    tmp_path: Path, spender: None, budget: str
) -> None:
    cfg, log = setup(tmp_path, budget)
    code, _ = run(cfg)
    assert code == 2
    assert launches(log) == 0


def test_given_a_blocking_suite_with_an_uncapped_runner_when_it_runs_then_the_suite_is_refused(
    tmp_path: Path, spender: None
) -> None:
    budget = f'hard_limit_usd = 2.0\nlimit_source = "{DECISION}"'
    uncapped = 'cap = "none"\novershoot_calls = 10\ncost = 0.01'
    cfg, log = setup(tmp_path, budget, runner=uncapped, suite_extra="blocking = true")
    code, data = run(cfg)
    assert code == 2
    assert "no per-trial cost cap" in data["error"]
    assert launches(log) == 0

    advisory, log2 = setup(tmp_path / "advisory", budget, runner=uncapped)
    code, data = run(advisory)
    assert code == 0, data
    assert launches(log2) == 1


def test_given_a_spending_case_when_admitted_past_the_hard_limit_then_admission_launches_nothing(
    tmp_path: Path, spender: None
) -> None:
    cfg, log = setup(tmp_path, f'hard_limit_usd = 0.1\nlimit_source = "{DECISION}"')
    case_dir = write_case(tmp_path / "p", "b", CASE, admitted=False)
    (case_dir / "reference").mkdir()
    result = cli("admit", str(case_dir), "--config", str(cfg))
    assert result.exit_code == 2
    assert "hard limit" in result.stderr
    assert launches(log) == 0
    (ledger,) = ledgers(tmp_path)
    assert ledger.round_id.startswith("admit-b-")
    assert [e.state for e in ledger.entries] == ["refused"]


# Judge calls: no judge ships yet, so the ledger's call API is the entry point a judge will use.


def _ledger(budget: Budget, path: Path) -> Ledger:
    return Ledger(path, budget, "r")


def _judge_budget(hard: float) -> Budget:
    return Budget.model_validate(
        {
            "hard_limit_usd": hard,
            "limit_source": DECISION,
            "pricing": {"j-1": {"input_usd_per_mtok": 1.0, "output_usd_per_mtok": 2.0}},
        }
    )


def test_given_a_priced_judge_when_a_call_is_reserved_then_the_worst_case_price_is_held(
    tmp_path: Path,
) -> None:
    ledger = _ledger(_judge_budget(1.0), tmp_path / "l.json")
    assert ledger.reserve_call("j1", "j-1", 1000, 1000) == pytest.approx(CALL)
    assert ledger.settle("j1", 0.001).state == "settled"


@pytest.mark.parametrize(
    ("model", "hard", "earlier", "reason"),
    [
        ("j-2", 1.0, False, "pricing is unknown"),
        ("j-1", 0.002, False, "hard limit"),
        ("j-1", 1.0, True, "earlier usage is unresolved"),
    ],
    ids=["unknown-pricing", "past-hard-limit", "unresolved-usage"],
)
def test_given_a_judge_call_when_it_cannot_be_reserved_then_it_is_refused_before_the_call(
    tmp_path: Path, model: str, hard: float, earlier: bool, reason: str
) -> None:
    ledger = _ledger(_judge_budget(hard), tmp_path / "l.json")
    if earlier:
        ledger.reserve("trial-1", 0.1)
    with pytest.raises(BudgetRefused, match=reason):
        ledger.reserve_call("j1", model, 1000, 1000)
    assert ledger.read().entries[-1].state == "refused"


def test_given_concurrent_writers_when_they_reserve_then_the_hard_limit_is_never_exceeded(
    tmp_path: Path,
) -> None:
    budget = Budget(hard_limit_usd=5.0, limit_source=DECISION)
    path = tmp_path / "l.json"
    _ledger(budget, path)
    granted: list[str] = []

    def reserve(i: int) -> None:
        try:
            _ledger(budget, path).reserve(f"t{i}", 1.0)
            granted.append(f"t{i}")
        except BudgetRefused:
            pass

    threads = [threading.Thread(target=reserve, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(granted) == 5
    final = _ledger(budget, path).read()
    assert len(final.entries) == 20
    assert Ledger.committed_usd(final) == pytest.approx(5.0)


def test_given_a_batch_runner_when_its_launch_starts_then_every_trial_of_the_case_is_reserved_first(
    tmp_path: Path, spender: None
) -> None:
    cfg, log = setup(tmp_path, f'hard_limit_usd = 2.0\nlimit_source = "{DECISION}"')
    cfg.write_text(
        cfg.read_text()
        .replace('"spender"', '"batch-spender"')
        .replace("[runners.spender]", "[runners.batch-spender]")
    )
    code, _ = run(cfg, trials=3)
    assert code == 0
    assert launches(log) == 1
    (ledger,) = ledgers(tmp_path)
    assert len(ledger.entries) == 3
    assert all("--batch-" in e.call_or_trial_id for e in ledger.entries)
    assert [e.state for e in ledger.entries] == ["settled"] * 3


def test_given_headroom_for_fewer_than_all_trials_when_a_batch_would_launch_then_it_is_refused_before_launch(
    tmp_path: Path, spender: None
) -> None:
    cfg, log = setup(tmp_path, f'hard_limit_usd = 1.2\nlimit_source = "{DECISION}"')
    cfg.write_text(
        cfg.read_text()
        .replace('"spender"', '"batch-spender"')
        .replace("[runners.spender]", "[runners.batch-spender]")
    )
    code, data = run(cfg, trials=3)
    assert code == 2
    assert "hard limit" in data["error"]
    assert launches(log) == 0
