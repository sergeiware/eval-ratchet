"""The runner and grader protocols plugins implement (contract sections 3 and 4)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from togi.records import EvalCase, GraderResult
from togi.sandbox import Protected


@dataclass(frozen=True)
class RunnerIdentity:
    agent_model: str | None
    effort: str | None
    runner_version: str
    resource_limits: dict[str, Any]
    spends: bool = False
    per_trial_cap_usd: float | None = None
    # A spending runner's worst case beyond its cap: overshoot_calls model calls, each at most
    # these token counts, priced from [budget.pricing] for agent_model.
    call_max_input_tokens: int | None = None
    call_max_output_tokens: int | None = None
    overshoot_calls: int = 1
    plugin_arm: Literal["with", "without"] | None = None
    # True when one launch runs every trial of a case (an Inspect task's epochs): the runner then
    # implements holds_result(trial), and the engine reserves the whole launch before it starts.
    batch_trials: bool = False


@dataclass(frozen=True)
class TrialWorkspace:
    path: Path
    artifacts_dir: Path
    env: tuple[str, ...]
    commit: str
    home: Path
    case_dir: Path
    # What the trial process must not reach; a sandboxed launch refuses to start without it.
    protected: Protected | None = None


@dataclass(frozen=True)
class TrialSpec:
    run_id: str
    case_id: str
    trial: int
    seed: int
    order_index: int
    trials: int = 1  # the run's trial count for this case


@dataclass(frozen=True)
class TrialResult:
    exit_state: Literal["completed", "timeout", "error"]
    exit_code: int | None
    stdout_path: Path | None
    stderr_path: Path | None
    transcript_path: Path | None
    started_at: datetime
    ended_at: datetime
    tool_calls: list[str] = field(default_factory=list)
    cost_usd: float | None = 0.0  # None: a spending runner could not read what it spent
    usage: dict[str, Any] = field(default_factory=dict)
    refusal: str | None = None  # set when the host, not the case, stopped the trial
    # The same launch's no-plugin arm, for a runner that plays both: graded like the trial and
    # recorded under plugin_arm `without` in the run's control sibling.
    control: TrialResult | None = None


@runtime_checkable
class Runner(Protocol):
    name: str
    # True only when every trial launches through sandbox.wrap with workspace.protected, so the
    # pre-trial reach check runs; the engine refuses a runner without it (contract 11.2).
    reach_checked: bool
    # Optional `check_case(case)`: the engine calls it for every case before a round's or an
    # admission's first trial; it raises a Refusal for a case this host cannot run (contract 11.2).

    def __init__(self, settings: dict[str, Any]) -> None: ...

    def identity(self) -> RunnerIdentity: ...

    def run_trial(
        self, case: EvalCase, workspace: TrialWorkspace, trial: TrialSpec
    ) -> TrialResult: ...


@runtime_checkable
class Grader(Protocol):
    type: str
    deterministic: bool

    def grade(
        self,
        case: EvalCase,
        spec: dict[str, Any],
        result: TrialResult,
        workspace: TrialWorkspace,
    ) -> GraderResult: ...
