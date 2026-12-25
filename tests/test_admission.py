from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, write_case, write_config

GOOD = 'printf "ok\\n"\n'
CASE = """
prompt = "bash solve.sh"

[[graders]]
type = "exit_code"
spec = { equals = 0 }

[[graders]]
type = "regex"
spec = { target = "stdout", pattern = "^ok$" }
"""


def make_case(
    tmp_path: Path, files: dict[str, str], author: str | None = None
) -> tuple[Path, Path]:
    root = tmp_path / "p"
    cfg = write_config(root, tmp_path / "rec")
    base = {"fixture/solve.sh": GOOD, "reference/solve.sh": GOOD}
    base.update(files)
    kwargs = {"author": author} if author else {}
    case_dir = write_case(root, "c1", CASE, base, admitted=False, **kwargs)
    return cfg, case_dir


def admit(cfg: Path, case_dir: Path, *extra: str):
    return cli("admit", str(case_dir), "--config", str(cfg), *extra)


HUMAN = ("--reviewer", "rev-1", "--reviewer-kind", "human")
NULL_EXIT_0 = {"null/solve.sh": "exit 0\n", "null/expected.toml": 'expected_failure = "regex"\n'}
ADV_EXIT_1 = {
    "adversarial/exit-1/solve.sh": 'printf "ok\\n"; exit 1\n',
    "adversarial/exit-1/expected.toml": 'expected_failure = "exit_code"\n',
}


def validation_of(case_dir: Path) -> dict:
    return tomllib.loads((case_dir / "case.toml").read_text())["validation"]


@needs_bwrap
def test_given_a_valid_case_when_admitted_then_every_check_and_the_review_are_recorded(
    tmp_path: Path,
) -> None:
    cfg, case_dir = make_case(tmp_path, {**NULL_EXIT_0, **ADV_EXIT_1})
    result = admit(cfg, case_dir, *HUMAN)
    assert result.exit_code == 0, result.stderr
    v = validation_of(case_dir)
    assert v["reference_passes"] is True
    assert v["null_fails"] is True
    assert v["adversarial_solutions"] == [
        {"id": "exit-1", "expected_failure": "exit_code", "observed_failure": "exit_code"}
    ]
    review = v["task_validity_review"]
    assert (review["reviewer"], review["reviewer_kind"]) == ("rev-1", "human")
    assert review["no_unstated_requirements"] is True
    assert cli("validate", "--config", str(cfg)).exit_code == 0


@needs_bwrap
def test_given_a_null_solution_that_passes_when_admitted_then_refused_and_case_unchanged(
    tmp_path: Path,
) -> None:
    cfg, case_dir = make_case(tmp_path, {"null/solve.sh": GOOD})
    before = (case_dir / "case.toml").read_text()
    result = admit(cfg, case_dir, *HUMAN)
    assert result.exit_code == 2
    assert "null solution did not fail" in result.stderr
    assert (case_dir / "case.toml").read_text() == before


@needs_bwrap
def test_given_a_null_solution_failing_for_another_reason_when_admitted_then_refused(
    tmp_path: Path,
) -> None:
    cfg, case_dir = make_case(
        tmp_path,
        {
            "null/solve.sh": 'printf "ok\\n"; exit 1\n',
            "null/expected.toml": 'expected_failure = "regex"\n',
        },
    )
    result = admit(cfg, case_dir, *HUMAN)
    assert result.exit_code == 2
    assert "null solution did not fail as intended" in result.stderr


@needs_bwrap
def test_given_an_adversarial_solution_that_passes_when_admitted_then_refused(
    tmp_path: Path,
) -> None:
    cfg, case_dir = make_case(
        tmp_path,
        {
            **NULL_EXIT_0,
            "adversarial/sneaky/solve.sh": GOOD,
            "adversarial/sneaky/expected.toml": 'expected_failure = "regex"\n',
        },
    )
    result = admit(cfg, case_dir, *HUMAN)
    assert result.exit_code == 2
    assert "adversarial 'sneaky' did not fail" in result.stderr


@needs_bwrap
def test_given_an_adversarial_solution_failing_for_another_reason_when_admitted_then_refused(
    tmp_path: Path,
) -> None:
    cfg, case_dir = make_case(
        tmp_path,
        {
            **NULL_EXIT_0,
            "adversarial/exit-1/solve.sh": 'printf "ok\\n"; exit 1\n',
            "adversarial/exit-1/expected.toml": 'expected_failure = "regex"\n',
        },
    )
    result = admit(cfg, case_dir, *HUMAN)
    assert result.exit_code == 2
    assert "failed for ['exit_code'], not 'regex'" in result.stderr


@needs_bwrap
def test_given_a_reference_that_fails_when_admitted_then_refused(tmp_path: Path) -> None:
    cfg, case_dir = make_case(tmp_path, {**NULL_EXIT_0, "reference/solve.sh": "exit 0\n"})
    result = admit(cfg, case_dir, *HUMAN)
    assert result.exit_code == 2
    assert "reference solution did not pass" in result.stderr


@needs_bwrap
def test_given_a_solution_holding_an_excluded_path_when_admitted_then_its_trial_never_runs(
    tmp_path: Path,
) -> None:
    leak = {"reference/evals/answers.txt": "the answer\n"}
    cfg, case_dir = make_case(tmp_path, {**NULL_EXIT_0, **leak})
    result = admit(cfg, case_dir, *HUMAN)
    assert result.exit_code == 2
    assert "reference solution did not pass (error" in result.stderr
    assert "writes 'evals', which is excluded" in result.stderr


@needs_bwrap
def test_given_no_review_when_admitted_then_refused(tmp_path: Path) -> None:
    cfg, case_dir = make_case(tmp_path, NULL_EXIT_0)
    result = admit(cfg, case_dir)
    assert result.exit_code == 2
    assert "task-validity review is absent" in result.stderr


@needs_bwrap
def test_given_a_negative_review_when_admitted_then_refused(tmp_path: Path) -> None:
    cfg, case_dir = make_case(tmp_path, NULL_EXIT_0)
    result = admit(cfg, case_dir, *HUMAN, "--found-unstated-requirement")
    assert result.exit_code == 2
    assert "found an unstated requirement" in result.stderr


@needs_bwrap
@pytest.mark.parametrize("family", ["claude", "opus", "acme"], ids=["same", "alias", "unknown"])
def test_given_an_agent_reviewer_of_the_authors_family_when_admitted_then_refused(
    tmp_path: Path, family: str
) -> None:
    cfg, case_dir = make_case(tmp_path, NULL_EXIT_0)
    result = admit(
        cfg, case_dir, "--reviewer", "r", "--reviewer-kind", "agent", "--reviewer-family", family
    )
    assert result.exit_code == 2
    assert f"reviewer family {family!r} is the case author's family" in result.stderr


@pytest.mark.parametrize(
    ("args", "kind", "family"),
    [
        (
            ("--reviewer", "r", "--reviewer-kind", "agent", "--reviewer-family", "codex"),
            "agent",
            "codex",
        ),
        (HUMAN, "human", None),
    ],
    ids=["other-family-agent", "human"],
)
@needs_bwrap
def test_given_a_human_or_other_family_reviewer_when_admitted_then_reviewer_identity_is_recorded(
    tmp_path: Path, args: tuple[str, ...], kind: str, family: str | None
) -> None:
    cfg, case_dir = make_case(tmp_path, NULL_EXIT_0)
    result = admit(cfg, case_dir, *args)
    assert result.exit_code == 0, result.stderr
    review = validation_of(case_dir)["task_validity_review"]
    assert review["reviewer_kind"] == kind
    assert review.get("reviewer_family") == family


def test_given_an_unadmitted_case_when_run_then_refused_with_exit_2(tmp_path: Path) -> None:
    cfg, _ = make_case(tmp_path, NULL_EXIT_0)
    result = cli("run", "--suite", "s", "--config", str(cfg))
    assert result.exit_code == 2
    assert "not admitted" in result.stderr


def test_given_a_case_with_no_reference_when_admitted_then_refused(tmp_path: Path) -> None:
    root = tmp_path / "p"
    cfg = write_config(root, tmp_path / "rec")
    case_dir = write_case(root, "c1", CASE, {"fixture/solve.sh": GOOD}, admitted=False)
    result = admit(cfg, case_dir, *HUMAN)
    assert result.exit_code == 2
    assert "no reference/ solution" in result.stderr


@needs_bwrap
def test_given_the_shipped_example_suite_when_readmitted_then_every_case_still_validates(
    tmp_path: Path, isolated_home: Path
) -> None:
    project = tmp_path / "proj"
    assert cli("init", str(project)).exit_code == 0
    cfg = project / "togi.toml"
    for case_dir in sorted((project / "evals" / "example").iterdir()):
        result = admit(cfg, case_dir)
        assert result.exit_code == 0, (case_dir.name, result.stderr)


@needs_bwrap
def test_given_a_refused_case_when_admitted_then_every_trial_result_is_kept_in_the_output(
    tmp_path: Path,
) -> None:
    broken = {"reference/solve.sh": 'printf "nope\\n"; echo REF-ERR >&2; exit 3\n'}
    cfg, case_dir = make_case(tmp_path, {**broken, **NULL_EXIT_0, **ADV_EXIT_1})
    result = admit(cfg, case_dir, *HUMAN, "--json")
    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    assert "reference solution did not pass" in payload["error"]
    trials = {t["label"]: t for t in payload["trials"]}
    assert set(trials) == {"reference", "null", "adversarial-exit-1"}
    ref = trials["reference"]
    assert (ref["outcome"], ref["exit_state"], ref["exit_code"]) == ("fail", "completed", 3)
    assert {g["type"]: g["passed"] for g in ref["graders"]} == {"exit_code": False, "regex": False}
    assert Path(ref["stderr_path"]).read_text() == "REF-ERR\n"
    assert Path(ref["stdout_path"]).read_text() == "nope\n"
    assert trials["null"]["exit_code"] == 0
    assert "reference: fail" in result.stderr and ref["stderr_path"] in result.stderr
