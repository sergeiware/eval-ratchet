"""Advisory suites: cases with no blocking grader run and report, and decide nothing."""

from __future__ import annotations

import json
import textwrap
import tomllib
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, write_case, write_config
from tests.runs import compare, fixture_run
from togi.records import RoundRecord
from togi.store import Store

ADVISORY = "advisory = true"
GOOD = 'printf "ok\\n"\n'
# Only advisory graders: neither may block, so outside an advisory suite the case is refused.
ADVISORY_ONLY = """
prompt = "bash solve.sh"

[[graders]]
type = "exit_code"
spec = { equals = 0 }
blocking = false

[[graders]]
type = "regex"
spec = { target = "stdout", pattern = "^ok$" }
blocking = false
"""
ADVISORY_GRADERS = [
    {"type": "exit_code", "passed": True, "blocking": False, "deterministic": True},
]


def project(
    tmp_path: Path, suite_extra: str = ADVISORY, solve: str = GOOD, admitted: bool = True
) -> tuple[Path, Path]:
    root = tmp_path / "p"
    cfg = write_config(root, tmp_path / "rec", suite_extra=suite_extra)
    files = {"fixture/solve.sh": solve, "reference/solve.sh": GOOD}
    case_dir = write_case(root, "a", ADVISORY_ONLY, files, admitted=admitted)
    return cfg, case_dir


def run(cfg: Path, *args: str) -> tuple[int, dict]:
    result = cli("run", "--suite", "s", *args, "--config", str(cfg), "--json")
    return result.exit_code, json.loads(result.stdout)


def candidate(cfg: Path) -> tuple[int, dict]:
    return run(
        cfg, "--arm", "candidate", "--candidate-dimension", "artifact_digest",
        "--artifact-digest", "f" * 64,
    )  # fmt: skip


def without_advisory(cfg: Path) -> None:
    cfg.write_text(cfg.read_text().replace(ADVISORY, ""))


def test_given_a_case_with_no_blocking_grader_when_its_suite_is_not_advisory_then_validate_refuses_it(
    tmp_path: Path,
) -> None:
    cfg, _ = project(tmp_path, suite_extra="")
    result = cli("validate", "--config", str(cfg), "--json")
    assert result.exit_code == 2
    problems = json.loads(result.stdout)["problems"]
    assert any("needs at least one blocking deterministic grader" in p for p in problems)


def test_given_a_case_with_no_blocking_grader_when_its_suite_is_advisory_then_validate_passes(
    tmp_path: Path,
) -> None:
    cfg, _ = project(tmp_path)
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 0, result.stdout


@needs_bwrap
def test_given_an_advisory_case_when_admitted_then_its_advisory_graders_decide_reference_and_null(
    tmp_path: Path,
) -> None:
    cfg, case_dir = project(tmp_path, admitted=False)
    (case_dir / "null").mkdir()
    (case_dir / "null" / "solve.sh").write_text("exit 0\n")
    result = cli(
        "admit", str(case_dir), "--reviewer", "rev-1", "--reviewer-kind", "human",
        "--config", str(cfg),
    )  # fmt: skip
    assert result.exit_code == 0, result.stderr
    validation = tomllib.loads((case_dir / "case.toml").read_text())["validation"]
    assert (validation["reference_passes"], validation["null_fails"]) == (True, True)


@needs_bwrap
def test_given_an_advisory_suite_when_run_then_its_advisory_graders_are_recorded_and_reported(
    tmp_path: Path,
) -> None:
    cfg, _ = project(tmp_path, solve='printf "no\\n"\n')
    code, data = run(cfg, "--trials", "2")
    assert code == 5, data
    assert data["run"]["advisory"] is True
    assert data["totals"] == {"pass": 0, "fail": 2, "error": 0}
    records = Store(tmp_path / "rec").read_records(data["run"]["run_id"])
    assert all(r.advisory and r.outcome == "fail" for r in records)
    regex = [g for r in records for g in r.grader_results if g.type == "regex"]
    assert all(g.passed is False and g.blocking is False for g in regex)
    report = cli("report", data["run"]["run_id"], "--config", str(cfg))
    assert report.exit_code == 0
    assert "advisory" in report.stdout.splitlines()[0]
    assert "a: 0/2 passed" in report.stdout


@pytest.mark.parametrize("confirm", [False, True])
def test_given_an_advisory_suite_with_a_regressed_case_when_compared_then_the_verdict_is_advisory_exit_0_and_not_promotable(
    tmp_path: Path, confirm: bool
) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec", suite_extra=ADVISORY)
    store = Store(tmp_path / "rec")
    fixture_run(store, "base", {"a": "ppp", "b": "ppp"}, graders=ADVISORY_GRADERS)
    fixture_run(
        store, "cand", {"a": "ppf", "b": "ppp"}, arm="candidate", minute=5,
        graders=ADVISORY_GRADERS,
    )  # fmt: skip
    code, data = compare(cfg, "base", "cand", *(["--confirm"] if confirm else []))
    assert (code, data["verdict"], data["promotable"]) == (0, "advisory", False)
    assert [(c["case_id"], c["status"]) for c in data["regressions"]] == [("a", "suspected")]
    assert data["confirmation_plan"] is None and data["confirmation_run_ids"] == []
    assert data["ablation"] is None
    assert store.read_suite_run("cand").state == "complete"
    assert sorted(store.run_ids()) == ["base", "cand"]
    assert not (tmp_path / "rec" / "plans").exists()
    markdown = cli(
        "report", "--compare", "base__cand", "--format", "markdown", "--config", str(cfg)
    )
    assert "Verdict: advisory. Promotable: no." in markdown.stdout
    rounds = cli("rounds", "--config", str(cfg), "--json")
    assert json.loads(rounds.stdout)["rounds"] == 0


def test_given_advisory_runs_when_the_config_no_longer_marks_the_suite_advisory_then_compare_stays_advisory(
    tmp_path: Path,
) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    store = Store(tmp_path / "rec")
    fixture_run(store, "base", {"a": "ppp"}, graders=ADVISORY_GRADERS, advisory=True)
    fixture_run(
        store, "cand", {"a": "fff"}, arm="candidate", minute=5, graders=ADVISORY_GRADERS,
        advisory=True,
    )  # fmt: skip
    code, data = compare(cfg, "base", "cand")
    assert (code, data["verdict"], data["promotable"]) == (0, "advisory", False)
    assert store.read_suite_run("cand").state == "complete"


@needs_bwrap
def test_given_advisory_records_when_the_config_and_the_run_flag_are_both_cleared_then_compare_stays_advisory(
    tmp_path: Path,
) -> None:
    cfg, _ = project(tmp_path)
    code, base = run(cfg)
    assert code == 0, base
    code, cand = candidate(cfg)
    assert code == 0, cand
    store = Store(tmp_path / "rec")
    without_advisory(cfg)
    for data in (base, cand):
        run_id = data["run"]["run_id"]
        suite_run = store.read_suite_run(run_id)
        store.write_suite_run(suite_run.model_copy(update={"advisory": False}))
        assert all(isinstance(r, RoundRecord) and r.advisory for r in store.read_records(run_id))
    result = cli(
        "compare", base["run"]["run_id"], cand["run"]["run_id"], "--config", str(cfg), "--json"
    )
    data = json.loads(result.stdout)
    assert (result.exit_code, data["verdict"], data["promotable"]) == (0, "advisory", False)


def test_given_an_advisory_comparison_when_rerun_or_marked_useful_then_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    human = '\n[waivers]\nauthorities = [{ id = "maintainer", kind = "human" }]\n'
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra=human, suite_extra=ADVISORY)
    store = Store(tmp_path / "rec")
    fixture_run(store, "base", {"a": "ppp"}, graders=ADVISORY_GRADERS)
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5, graders=ADVISORY_GRADERS)
    assert compare(cfg, "base", "cand")[0] == 0
    rerun = cli("verify", "--rerun", "base__cand", "--config", str(cfg), "--json")
    assert rerun.exit_code == 2
    assert "advisory" in json.loads(rerun.stdout)["error"]
    mark = cli(
        "mark-useful", "base__cand", "--by", "maintainer", "--reason", "r",
        "--config", str(cfg), "--json",
    )  # fmt: skip
    assert mark.exit_code == 2
    assert "advisory suite's comparison" in json.loads(mark.stdout)["error"]


@pytest.mark.parametrize(
    ("suites", "message"),
    [
        (
            '[[suites]]\nname = "s"\nadvisory = true\nblocking = true\n',
            "an advisory suite cannot also be blocking",
        ),
        (
            '[[suites]]\nname = "s"\nadvisory = true\nnegative_control = "c"\n'
            '[[suites]]\nname = "c"\n',
            "an advisory suite decides nothing, so it has no negative control",
        ),
        (
            '[[suites]]\nname = "s"\nnegative_control = "c"\n'
            '[[suites]]\nname = "c"\nadvisory = true\n',
            "'c' is advisory, and an advisory suite cannot fold into a keep or revert",
        ),
    ],
    ids=["blocking", "has-a-control", "is-a-control"],
)
def test_given_an_advisory_suite_wired_to_a_keep_or_revert_when_the_config_loads_then_refused(
    tmp_path: Path, suites: str, message: str
) -> None:
    root = tmp_path / "p"
    root.mkdir()
    cfg = root / "togi.toml"
    cfg.write_text(
        textwrap.dedent(
            f"""
            schema_version = 1
            [project]
            name = "t"
            records_dir = "{tmp_path / "rec"}"
            """
        )
        + suites
    )
    result = cli("validate", "--config", str(cfg), "--json")
    assert result.exit_code == 2
    assert message in json.loads(result.stdout)["error"]
