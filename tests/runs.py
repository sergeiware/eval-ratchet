"""Fixture SuiteRuns and RoundRecords written straight into a store, for comparison tests."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from tests.conftest import git, make_repo
from tests.factories import DIGEST, NOW, key, round_fields
from tests.helpers import cli_json, write_case, write_config
from togi.compare import arms_key, load_arm
from togi.engine import normalized_key, solved_rates
from togi.records import SuiteRun
from togi.store import Store

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40


def fixture_run(
    store: Store,
    run_id: str,
    outcomes: dict[str, str],
    *,
    arm: str = "baseline",
    dimension: str | None = None,
    state: str = "complete",
    minute: int = 0,
    suite: str = "s",
    split: str = "development",
    case_set: str = DIGEST,
    key_overrides: dict[str, Any] | None = None,
    case_keys: dict[str, dict[str, Any]] | None = None,
    plugin_arm: str | None = None,
    purpose: str = "round",
    trial_count: int | None = None,
    cost_usd: float | None = None,
    wall_seconds: float = 0.5,
    extra_trials: list[tuple[str, int, str]] | None = None,
    case_ids: list[str] | None = None,
    graders: list[dict[str, Any]] | None = None,
    record_fields: dict[str, Any] | None = None,
    **run_fields: Any,
) -> SuiteRun:
    """Write a finished run whose case `c` has one trial per letter of `outcomes[c]`.

    Letters: p pass, f fail, e error. A candidate run defaults to dimension harness_commit and
    commit B; a baseline run to commit A.
    """
    if arm == "candidate" and dimension is None:
        dimension = "harness_commit"
    if purpose == "confirmation":
        run_fields.setdefault("confirmation_attempt", "attempt-1")
    commit = COMMIT_B if arm == "candidate" else COMMIT_A
    k = trial_count or max(len(v) for v in outcomes.values())
    started = NOW + timedelta(minutes=minute)
    keys: dict[str, dict[str, Any]] = {}
    for case_id in outcomes:
        keys[case_id] = key(
            **{
                "harness_commit": commit,
                "case_set_sha256": case_set,
                **(key_overrides or {}),
                **(case_keys or {}).get(case_id, {}),
            }
        )
    run = SuiteRun(
        run_id=run_id,
        suite=suite,
        arm=arm,
        plugin_arm=plugin_arm,
        split=split,
        candidate_dimension=dimension,
        case_set_sha256=case_set,
        trial_count=k,
        case_ids=case_ids or sorted(outcomes),
        member_record_ids=[],
        normalized_key_sha256=normalized_key(keys, dimension),
        state="running",
        started_at=started,
        purpose=purpose,
        **run_fields,
    )
    store.write_suite_run(run)
    letters = {"p": "pass", "f": "fail", "e": "error"}
    trials = [
        (case_id, t, letters[ch])
        for case_id, seq in outcomes.items()
        for t, ch in enumerate(seq, start=1)
    ]
    members = []
    written = []
    for case_id, t, outcome in trials + (extra_trials or []):
        fields = round_fields(record_id=f"{run_id}-{case_id}-{t}-{len(members)}", case_id=case_id)
        fields.update(
            arm=arm,
            plugin_arm=plugin_arm,
            trial=t,
            outcome=outcome,
            comparability_key=keys[case_id],
            cost_usd=cost_usd,
            wall_seconds=wall_seconds,
            grader_results=[]
            if outcome == "error"
            else graders
            or [
                {
                    "type": "exit_code",
                    "passed": outcome == "pass",
                    "blocking": True,
                    "deterministic": True,
                }
            ],
        )
        fields["dependence"] = {**fields["dependence"], "process_id": 1000 + len(members)}
        fields.update(record_fields or {})
        record = store.append_record(run_id, fields)
        members.append(record.record_id)
        written.append(record)
    done = run.model_copy(
        update={
            "member_record_ids": members,
            "state": state,
            "ended_at": started + timedelta(seconds=30),
            **solved_rates(written),
        }
    )
    store.write_suite_run(done)
    return done


def compare_project(tmp_path: Path, extra: str = "") -> tuple[Path, Store]:
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra=extra)
    return cfg, Store(tmp_path / "rec")


def compare(cfg: Path, *args: str) -> tuple[int, Any]:
    return cli_json("compare", *args, "--config", str(cfg))


def pair_key(store: Store, baseline: str, candidate: str) -> str:
    """The arms key `compare` gives the two stored runs, for runs written by hand for them."""
    return arms_key(load_arm(store, baseline, "b"), load_arm(store, candidate, "c"))


def script_case(script: str) -> str:
    """A command case that runs one script of the repository under test and passes on exit 0."""
    return (
        f'prompt = "unused"\n[command]\nargv = ["bash", "{script}"]\n'
        '[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
    )


SELF = 'workspace = { repo = "@self", commit = "@candidate" }'


class Project:
    """A git repository holding the config, its cases and the scripts they run.

    `cases` maps (suite, case id) to the script the case runs; by default one suite `s` with
    case `guard` running `check.sh`. Every script starts as `exit 0`.
    """

    def __init__(
        self,
        tmp_path: Path,
        extra: str = "",
        cases: dict[tuple[str, str], str] | None = None,
        suite_extra: str = "",
    ) -> None:
        cases = cases or {("s", "guard"): "check.sh"}
        self.root = tmp_path / "p"
        state = tmp_path / "state"
        state.mkdir()
        extra += f'\n[runners.command]\nrw_paths = ["{state}"]\n'
        self.cfg = write_config(self.root, tmp_path / "rec", extra=extra, suite_extra=suite_extra)
        for (suite, case_id), script in cases.items():
            write_case(self.root, case_id, script_case(script), workspace=SELF, suite=suite)
        self.store = Store(tmp_path / "rec")
        self.counter = state / "count"
        self.base = make_repo(self.root, {script: "exit 0\n" for script in cases.values()})

    def commit(self, script: str, name: str = "check.sh") -> str:
        (self.root / name).write_text(script, encoding="utf-8")
        git(self.root, "commit", "-qam", "change")
        return git(self.root, "rev-parse", "HEAD")

    def fail_first_call(self) -> str:
        """A candidate that fails the first trial it ever runs and passes after."""
        return self.commit(
            f"n=$(cat {self.counter} 2>/dev/null || echo 0)\necho $((n+1)) > {self.counter}\n"
            '[ "$n" -ne 0 ]\n'
        )

    def run(self, arm: str, commit: str, trials: int = 3, suite: str = "s") -> str:
        args = ["run", "--suite", suite, "--arm", arm, "--trials", str(trials)]
        args += ["--commit", commit, "--config", str(self.cfg)]
        if arm == "candidate":
            args += ["--candidate-dimension", "harness_commit"]
        _, data = cli_json(*args)
        return data["run"]["run_id"]
