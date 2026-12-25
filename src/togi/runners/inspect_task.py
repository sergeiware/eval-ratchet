"""The `inspect` runner: a case's Inspect AI task, run once with one epoch per trial.

The first trial of a case to run launches `inspect eval` on the case's `[inspect].task` with
`--epochs` equal to the run's trial count, in that trial's sealed clone, and writes the log as
JSON into its artifacts. The log is read with Inspect's own `read_eval_log`; each sample epoch
becomes the TrialResult of the trial with that number, and the later trials of the case return
theirs without launching again. Because every epoch comes from one process they share a
`process_id`, so the report labels the case correlated and states no nominal bound.

A trial passes when every score of its sample epoch converts to 1.0 with Inspect's
`value_to_float` (`C`, `True`, 1). The case must resolve to one sample: a task with one sample,
or an `[inspect].sample_id`. The Inspect process runs in the trial sandbox
(`togi.sandbox`): the clone, the trial `HOME` and an output directory read-write, and the
Python installation, the executable's directory, the task file and the cost config read-only; the
task's own Inspect sandbox isolates its tools inside that. A model other than `mockllm/` can
spend: the cap is
passed as Inspect's per-sample `--cost-limit`, and the engine reserves the whole launch before it
starts.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from togi import __version__, sandbox
from togi.cases import inspect_task_file
from togi.config import expand_home
from togi.errors import CaseError, ConfigError, install_line
from togi.protocols import RunnerIdentity, TrialResult, TrialSpec, TrialWorkspace
from togi.records import EvalCase
from togi.runners.command import run_process, trial_env

FREE_PROVIDERS = ("mockllm/",)
LOG_DIR = "inspect-log"
OUT_DIR = "o"  # trial-visible, so neutral (vocabulary blinding)
EXTRA_MISSING = f"the inspect runner needs the inspect extra: {install_line('inspect')}"


class InspectSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1)
    executable: list[str] = Field(
        default_factory=lambda: [sys.executable, "-m", "inspect_ai"], min_length=1
    )
    timeout_s: float = Field(default=1800, gt=0)
    per_trial_cap_usd: float | None = Field(default=None, gt=0)
    max_input_tokens_per_call: int | None = Field(default=None, ge=1)
    max_output_tokens_per_call: int | None = Field(default=None, ge=1)
    model_cost_config: str | None = None
    pass_env: list[str] = Field(default_factory=list)
    set_env: dict[str, str] = Field(default_factory=dict)


@dataclass(frozen=True)
class Epoch:
    """One sample epoch of a launch, or the reason the launch produced none."""

    state: str
    passed: bool
    scores: dict[str, Any]
    sample: Any | None
    detail: str
    cost_usd: float | None
    tokens: dict[str, int]
    tool_calls: list[str]
    pid: int | None
    exit_code: int | None
    launch_dir: Path
    started_at: datetime
    ended_at: datetime


def _require_inspect() -> Any:
    try:
        from inspect_ai import log as inspect_log
        from inspect_ai.scorer import value_to_float
    except ImportError as exc:
        raise ConfigError(EXTRA_MISSING) from exc
    return inspect_log, value_to_float()


def _passed(scores: dict[str, Any], to_float: Any) -> bool:
    values = []
    for score in scores.values():
        value = score.value
        values.extend(value.values() if isinstance(value, dict) else [value])
    try:
        return bool(values) and all(to_float(v) >= 1.0 for v in values)
    except (TypeError, ValueError):
        return False


def _usage(sample: Any) -> tuple[float | None, dict[str, int]]:
    costs, tokens = [], {"input_tokens": 0, "output_tokens": 0}
    for usage in sample.model_usage.values():
        costs.append(usage.total_cost)
        tokens["input_tokens"] += usage.input_tokens
        tokens["output_tokens"] += usage.output_tokens
    if not costs or any(c is None for c in costs):
        return None, tokens
    return float(sum(costs)), tokens


def _when(value: Any, default: datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return default


def _tool_calls(sample: Any) -> list[str]:
    return [
        call.function
        for message in sample.messages
        if message.role == "assistant"
        for call in (getattr(message, "tool_calls", None) or [])
    ]


class InspectRunner:
    reach_checked = True  # it launches every trial through sandbox.wrap, so the reach check runs
    name = "inspect"

    def __init__(self, settings: dict[str, Any]) -> None:
        if importlib.util.find_spec("inspect_ai") is None:
            raise ConfigError(EXTRA_MISSING)
        self.settings = InspectSettings.model_validate(settings)
        self._held: dict[tuple[str, str], dict[int, Epoch]] = {}

    @property
    def spends(self) -> bool:
        return not self.settings.model.startswith(FREE_PROVIDERS)

    def identity(self) -> RunnerIdentity:
        s = self.settings
        return RunnerIdentity(
            agent_model=s.model,
            effort=None,
            runner_version=__version__,
            resource_limits={"timeout_s": s.timeout_s, "cost_limit_usd": s.per_trial_cap_usd},
            spends=self.spends,
            per_trial_cap_usd=s.per_trial_cap_usd,
            call_max_input_tokens=s.max_input_tokens_per_call,
            call_max_output_tokens=s.max_output_tokens_per_call,
            overshoot_calls=1,
            batch_trials=True,
        )

    def check_case(self, case: EvalCase) -> None:
        """Before any trial: refuse an `executable` that is a Python shim script."""
        name = expand_home(self.settings.executable[0])
        found = shutil.which(name)
        shim = sandbox.python_shim(name, Path(found)) if found else None
        sandbox.refuse_python_shims(
            [shim] if shim else [],
            f"case {case.case_id}",
            "Name a real interpreter by absolute path in [runners.inspect] executable, or put "
            "one first on the run's PATH.",
        )

    def holds_result(self, trial: TrialSpec) -> bool:
        return trial.trial in self._held.get((trial.run_id, trial.case_id), {})

    def argv(self, case: EvalCase, task: str, log_dir: Path, epochs: int, art: Path) -> list[str]:
        s = self.settings
        spec = case.inspect
        assert spec is not None
        argv = [
            expand_home(s.executable[0]),
            *s.executable[1:],
            "eval",
            task,
            "--model",
            s.model,
            "--epochs",
            str(epochs),
        ]
        argv += ["--log-dir", str(log_dir), "--log-format", "json", "--display", "none"]
        argv += ["--no-fail-on-error", "--no-score-display"]
        if spec.task_args:
            config = art / "task-args.json"
            config.write_text(json.dumps(spec.task_args), encoding="utf-8")
            argv += ["--task-config", str(config)]
        if spec.sample_id is not None:
            argv += ["--sample-id", str(spec.sample_id)]
        if s.per_trial_cap_usd is not None:
            argv += ["--cost-limit", str(s.per_trial_cap_usd)]
        if s.max_output_tokens_per_call is not None:
            argv += ["--max-tokens", str(s.max_output_tokens_per_call)]
        if s.model_cost_config:
            argv += ["--model-cost-config", expand_home(s.model_cost_config)]
        return argv

    def jail(
        self, ws: TrialWorkspace, out: Path, executable: str, task_file: Path | None
    ) -> sandbox.Jail:
        """The clone, HOME and out writable; Python, the executable and the task read-only."""
        ro: list[sandbox.Mount] = []
        for prefix in dict.fromkeys((sys.prefix, sys.base_prefix, sys.exec_prefix)):
            ro += sandbox.visible_at(Path(prefix), directory=True)
        forbid = sandbox.forbidden(ws.protected)
        for exe in (sys.executable, shutil.which(executable)):
            if exe:
                ro += sandbox.visible_at(Path(exe), install=True, forbid=forbid)
        files = [task_file] if task_file is not None else []
        if self.settings.model_cost_config:
            files.append(Path(expand_home(self.settings.model_cost_config)))
        ro += [sandbox.Mount(f.resolve(), f) for f in files if f.exists()]
        mounts = (
            sandbox.Mount(ws.path, ws.path, writable=True),
            sandbox.Mount(ws.home, ws.home, writable=True),
            sandbox.Mount(out, out, writable=True),
            *dict.fromkeys(ro),
        )
        return sandbox.Jail(mounts=mounts, cwd=ws.path)

    def _launch(self, case: EvalCase, ws: TrialWorkspace, epochs: int) -> dict[int, Epoch]:
        inspect_log, to_float = _require_inspect()
        spec = case.inspect
        if spec is None:
            raise CaseError(f"case {case.case_id}: the inspect runner needs an [inspect] table")
        task_file = inspect_task_file(spec.task)
        task = spec.task
        if task_file is not None:
            task = str(ws.case_dir / task_file) + spec.task[len(task_file) :]
        art = ws.artifacts_dir
        out = ws.home.parent / OUT_DIR
        out.mkdir(exist_ok=True)
        log_dir = out / LOG_DIR
        env = trial_env((*ws.env, *self.settings.pass_env), ws.home)
        env.update(self.settings.set_env)
        argv = self.argv(case, task, log_dir, epochs, out)
        box = self.jail(ws, out, argv[0], ws.case_dir / task_file if task_file else None)
        started = datetime.now(UTC)
        state, code, pid = run_process(
            sandbox.wrap(sandbox.bwrap(), box, None, argv, ws.protected),
            ws.path,
            env,
            art / "inspect-stdout.txt",
            art / "stderr.txt",
            self.settings.timeout_s,
        )
        ended = datetime.now(UTC)
        if log_dir.is_dir():
            shutil.copytree(log_dir, art / LOG_DIR, dirs_exist_ok=True)
            log_dir = art / LOG_DIR

        def missing(detail: str, launch_state: str = "error") -> dict[int, Epoch]:
            return {
                e: Epoch(
                    state=launch_state,
                    passed=False,
                    scores={},
                    sample=None,
                    detail=detail,
                    cost_usd=None,
                    tokens={},
                    tool_calls=[],
                    pid=pid,
                    exit_code=code,
                    launch_dir=art,
                    started_at=started,
                    ended_at=ended,
                )
                for e in range(1, epochs + 1)
            }

        logs = sorted(log_dir.glob("*.json")) if log_dir.is_dir() else []
        if state != "completed" or not logs:
            return missing(f"inspect {state} (exit {code}) with {len(logs)} log(s)", state)
        log = inspect_log.read_eval_log(str(logs[-1]))
        by_epoch: dict[int, list[Any]] = {}
        for sample in log.samples or []:
            by_epoch.setdefault(sample.epoch, []).append(sample)
        found: dict[int, Epoch] = {}
        for e in range(1, epochs + 1):
            samples = by_epoch.get(e, [])
            if len(samples) != 1:
                found[e] = missing(f"epoch {e} has {len(samples)} samples, not 1")[e]
                continue
            sample = samples[0]
            scores = sample.scores or {}
            cost, tokens = _usage(sample)
            found[e] = Epoch(
                state="error" if sample.error else "completed",
                passed=_passed(scores, to_float),
                scores={name: score.value for name, score in scores.items()},
                sample=sample,
                detail=(sample.error or "")[:300] or (sample.limit or ""),
                cost_usd=cost,
                tokens=tokens,
                tool_calls=_tool_calls(sample),
                pid=pid,
                exit_code=code,
                launch_dir=art,
                started_at=_when(sample.started_at, started),
                ended_at=_when(sample.completed_at, ended),
            )
        return found

    def run_trial(self, case: EvalCase, workspace: TrialWorkspace, trial: TrialSpec) -> TrialResult:
        key = (trial.run_id, trial.case_id)
        if not self.holds_result(trial):
            self._held[key] = self._launch(case, workspace, trial.trials)
        epoch = self._held[key].pop(trial.trial)
        art = workspace.artifacts_dir
        stdout_path = art / "stdout.txt"
        stderr_path = art / "stderr.txt"
        summary = {
            "epoch": trial.trial,
            "passed": epoch.passed,
            "scores": epoch.scores,
            "detail": epoch.detail,
            "launch_artifacts": str(epoch.launch_dir),
        }
        stdout_path.write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")
        if epoch.launch_dir != art:
            stderr_path.write_text(f"see {epoch.launch_dir / 'stderr.txt'}\n", encoding="utf-8")
        transcript = None
        if epoch.sample is not None:
            transcript = art / "sample.json"
            transcript.write_text(epoch.sample.model_dump_json(indent=2), encoding="utf-8")
        cost = (epoch.cost_usd if epoch.sample is not None else None) if self.spends else 0.0
        return TrialResult(
            exit_state=epoch.state,  # type: ignore[arg-type]
            exit_code=(0 if epoch.passed else 1) if epoch.state == "completed" else None,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            transcript_path=transcript,
            started_at=epoch.started_at,
            ended_at=epoch.ended_at,
            tool_calls=epoch.tool_calls,
            cost_usd=cost,
            usage={
                "process_id": epoch.pid,
                "process_exit_code": epoch.exit_code,
                "epoch": trial.trial,
                "provider_cache_state": "unknown" if self.spends else "none",
                **epoch.tokens,
            },
        )
