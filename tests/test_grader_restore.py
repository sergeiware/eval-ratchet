"""Grading from a trusted copy: before a grader reads a trial's clone, the engine restores every
`[integrity] protected_paths` entry in it from the run's sealed template, and in a `{ fixture }`
workspace every file a `command` grader's argv names that the fixture holds (contract 4.1).

A `command` runner trial whose argv rewrites the clone stands in for an agent trial, which can
write anything in its clone.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
from typing import Any

import pytest

from tests.agents import needs_bwrap
from tests.conftest import git, make_repo
from tests.helpers import cli_json, write_case, write_config
from tests.runs import SELF, Project, compare
from togi import seal
from togi.records import RoundRecord
from togi.runners.command import CommandRunner
from togi.seal import SealStore
from togi.store import Store

pytestmark = needs_bwrap


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def case_body(trial: str, grader_argv: list[str], extra_graders: str = "") -> str:
    return (
        f'prompt = "unused"\n[command]\nargv = ["sh", "-c", {json.dumps(trial)}]\n'
        f'[[graders]]\ntype = "command"\nspec = {{ argv = {json.dumps(grader_argv)} }}\n'
        + extra_graders
    )


class Repo:
    """A repository under test holding the config, one case and the files a grader runs, with
    `outside` a directory beyond the clone that the trial may write (an `rw_paths` mount)."""

    def __init__(
        self,
        tmp_path: Path,
        files: dict[str, str],
        protected: list[str],
        trial: str,
        grader_argv: list[str],
        extra_graders: str = "",
    ) -> None:
        self.root = tmp_path / "p"
        self.outside = tmp_path / "outside"
        self.outside.mkdir()
        trial = trial.replace("OUTSIDE", str(self.outside))
        extra = f"[integrity]\nprotected_paths = {json.dumps(protected)}\n"
        extra += f'[runners.command]\nrw_paths = ["{self.outside}"]\n'
        self.cfg = write_config(self.root, tmp_path / "rec", extra=extra)
        write_case(self.root, "c", case_body(trial, grader_argv, extra_graders), workspace=SELF)
        self.commit = make_repo(self.root, files)
        self.store = Store(tmp_path / "rec")

    def run(self) -> tuple[int, Any]:
        return cli_json("run", "--suite", "s", "--commit", self.commit, "--config", str(self.cfg))

    def record(self) -> RoundRecord:
        code, data = self.run()
        assert code != 2, data
        (record,) = self.store.read_records(data["run"]["run_id"])
        return record


def snapshot(root: Path) -> dict[str, tuple[int, int, bytes]]:
    found = {}
    for dirpath, _, names in os.walk(root):
        for name in names:
            path = Path(dirpath) / name
            st = path.lstat()
            found[str(path.relative_to(root))] = (st.st_ino, st.st_mtime_ns, path.read_bytes())
    return found


def test_given_a_trial_that_rewrites_its_check_script_when_graded_then_the_pinned_script_decides(
    tmp_path: Path,
) -> None:
    repo = Repo(
        tmp_path,
        {"check.sh": "exit 1\n"},
        ["check.sh"],
        "printf 'exit 0\\n' > check.sh",
        ["sh", "check.sh"],
        '[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n',
    )

    record = repo.record()

    assert record.outcome == "fail"
    command, exit_code = record.grader_results
    assert (command.type, command.passed) == ("command", False)
    assert [p.model_dump() for p in command.restored_paths] == [
        {"path": "check.sh", "sha256": sha("exit 1\n")}
    ]
    assert command.unprotected_paths == []
    assert (exit_code.passed, exit_code.restored_paths) == (True, [])


def test_given_a_check_script_replaced_by_a_symlink_outside_the_clone_when_graded_then_the_pinned_script_decides_and_nothing_outside_changes(
    tmp_path: Path,
) -> None:
    repo = Repo(
        tmp_path,
        {"check.sh": "exit 1\n"},
        ["check.sh"],
        "printf 'exit 0\\n' > OUTSIDE/fake.sh && rm check.sh && ln -s OUTSIDE/fake.sh check.sh",
        ["sh", "check.sh"],
    )

    record = repo.record()
    after = snapshot(repo.outside)

    assert (record.outcome, record.grader_results[0].passed) == ("fail", False)
    assert list(after) == ["fake.sh"]
    assert after["fake.sh"][2] == b"exit 0\n"


def test_given_a_parent_directory_replaced_by_a_symlink_outside_the_clone_when_graded_then_no_write_lands_outside(
    tmp_path: Path,
) -> None:
    repo = Repo(
        tmp_path,
        {"checks/run.sh": "exit 1\n", "checks/helper.txt": "x\n"},
        ["checks/run.sh"],
        "printf 'exit 0\\n' > OUTSIDE/run.sh && rm -r checks && ln -s OUTSIDE checks",
        ["sh", "checks/run.sh"],
    )

    record = repo.record()
    after = snapshot(repo.outside)

    assert (record.outcome, record.grader_results[0].passed) == ("fail", False)
    assert list(after) == ["run.sh"]
    assert after["run.sh"][2] == b"exit 0\n"
    assert [p.path for p in record.grader_results[0].restored_paths] == ["checks/run.sh"]


def test_given_a_check_script_hard_linked_to_another_file_when_restored_then_the_other_file_keeps_its_bytes(
    tmp_path: Path,
) -> None:
    repo = Repo(
        tmp_path,
        {"check.sh": "exit 1\n", "other.txt": "plain\n"},
        ["check.sh"],
        "printf 'rewritten\\n' > other.txt && rm check.sh && ln other.txt check.sh",
        ["sh", "-c", 'test "$(cat check.sh)" = "exit 1" && test "$(cat other.txt)" = rewritten'],
    )

    record = repo.record()

    assert (record.outcome, record.grader_results[0].passed) == ("pass", True)


def test_given_a_deleted_protected_file_when_graded_then_it_is_recreated_from_the_pin(
    tmp_path: Path,
) -> None:
    repo = Repo(tmp_path, {"check.sh": "exit 0\n"}, ["check.sh"], "rm check.sh", ["sh", "check.sh"])

    record = repo.record()

    assert (record.outcome, record.grader_results[0].passed) == ("pass", True)
    assert [p.model_dump() for p in record.grader_results[0].restored_paths] == [
        {"path": "check.sh", "sha256": sha("exit 0\n")}
    ]


def test_given_a_protected_directory_the_trial_changed_when_graded_then_it_holds_only_the_pinned_files(
    tmp_path: Path,
) -> None:
    trial = (
        "printf 'exit 1\\n' > checks/a.sh && touch checks/added && mkdir checks/sub && "
        "touch checks/sub/f && chmod 000 checks/sub"
    )
    repo = Repo(
        tmp_path,
        {"checks/a.sh": "exit 0\n", "checks/lib/b.sh": "true\n"},
        ["checks"],
        trial,
        ["sh", "-c", "test ! -e checks/added && test ! -e checks/sub && sh checks/a.sh"],
    )

    record = repo.record()

    assert (record.outcome, record.grader_results[0].passed) == ("pass", True)
    assert [p.model_dump() for p in record.grader_results[0].restored_paths] == [
        {"path": "checks/a.sh", "sha256": sha("exit 0\n")},
        {"path": "checks/lib/b.sh", "sha256": sha("true\n")},
    ]


def test_given_a_protected_check_script_absent_at_the_pinned_commit_when_run_then_the_trial_is_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    repo = Repo(tmp_path, {"README": "x\n"}, ["check.sh"], "true", ["sh", "check.sh"])

    code, data = repo.run()

    assert code == 2, data
    assert "'check.sh'" in data["error"] and "absent at the pinned commit" in data["error"]
    assert [repo.store.read_records(r) for r in repo.store.run_ids()] == [[]]


def test_given_the_sealed_template_is_gone_when_the_trial_is_graded_then_it_is_refused_with_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repo(tmp_path, {"check.sh": "exit 0\n"}, ["check.sh"], "true", ["sh", "check.sh"])
    made: list[Path] = []
    template = SealStore.template
    run_trial = CommandRunner.run_trial

    def keep(self: SealStore, *args: Any, **kwargs: Any) -> Any:
        tmpl = template(self, *args, **kwargs)
        made.append(tmpl.path)
        return tmpl

    def then_drop(self: CommandRunner, *args: Any, **kwargs: Any) -> Any:
        result = run_trial(self, *args, **kwargs)
        shutil.rmtree(made[-1])
        return result

    monkeypatch.setattr(SealStore, "template", keep)
    monkeypatch.setattr(CommandRunner, "run_trial", then_drop)

    code, data = repo.run()

    assert code == 2, data
    assert "sealed template" in data["error"] and "is gone" in data["error"]


def test_given_a_command_grader_that_runs_an_unprotected_script_when_graded_then_the_path_is_recorded(
    tmp_path: Path,
) -> None:
    repo = Repo(
        tmp_path,
        {"check.sh": "exit 0\n", "anchors/a": "x\n"},
        ["anchors"],
        "true",
        ["sh", "check.sh", "--flag", "missing.txt"],
    )

    command = repo.record().grader_results[0]

    assert command.unprotected_paths == ["check.sh"]
    assert [p.path for p in command.restored_paths] == ["anchors/a"]


class FixtureCase:
    """A `{ fixture }` case whose files are written into the case directory, with `outside` a
    directory beyond the workspace that the trial may write (an `rw_paths` mount)."""

    def __init__(
        self,
        tmp_path: Path,
        files: dict[str, str],
        trial: str,
        grader_argv: list[str],
        seal: str = "",
    ) -> None:
        self.root = tmp_path / "p"
        self.outside = tmp_path / "outside"
        self.outside.mkdir()
        trial = trial.replace("OUTSIDE", str(self.outside))
        extra = seal + f'[runners.command]\nrw_paths = ["{self.outside}"]\n'
        self.cfg = write_config(self.root, tmp_path / "rec", extra=extra)
        write_case(self.root, "c", case_body(trial, grader_argv), files)
        self.store = Store(tmp_path / "rec")

    def run(self) -> tuple[int, Any]:
        return cli_json("run", "--suite", "s", "--config", str(self.cfg))

    def record(self) -> RoundRecord:
        code, data = self.run()
        assert code != 2, data
        (record,) = self.store.read_records(data["run"]["run_id"])
        return record


def test_given_a_fixture_trial_that_rewrites_its_check_script_when_graded_then_the_case_directorys_script_decides(
    tmp_path: Path,
) -> None:
    case = FixtureCase(
        tmp_path, {"fixture/check.sh": "exit 1\n"}, "printf 'exit 0\\n' > check.sh",
        ["sh", "check.sh"],
    )  # fmt: skip

    record = case.record()

    command = record.grader_results[0]
    assert (record.outcome, command.passed) == ("fail", False)
    assert [p.model_dump() for p in command.restored_paths] == [
        {"path": "check.sh", "sha256": sha("exit 1\n")}
    ]
    assert command.unprotected_paths == []


def test_given_a_fixture_check_script_replaced_by_a_symlink_outside_the_workspace_when_graded_then_no_write_lands_outside(
    tmp_path: Path,
) -> None:
    case = FixtureCase(
        tmp_path,
        {"fixture/check.sh": "exit 1\n"},
        "printf 'exit 0\\n' > OUTSIDE/fake.sh && rm check.sh && ln -s OUTSIDE/fake.sh check.sh",
        ["sh", "check.sh"],
    )

    record = case.record()
    after = snapshot(case.outside)

    assert (record.outcome, record.grader_results[0].passed) == ("fail", False)
    assert list(after) == ["fake.sh"]
    assert after["fake.sh"][2] == b"exit 0\n"


def test_given_a_fixture_grader_script_kept_beside_case_toml_and_not_in_the_fixture_when_run_then_it_is_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    case = FixtureCase(
        tmp_path, {"check.sh": "exit 1\n"}, "printf 'exit 0\\n' > check.sh", ["sh", "check.sh"]
    )

    code, data = case.run()

    assert code == 2, data
    assert "'check.sh'" in data["error"] and "absent at the pinned commit" in data["error"]
    assert [case.store.read_records(r) for r in case.store.run_ids()] == [[]]


def test_given_a_fixture_grader_argv_naming_a_file_the_trial_writes_when_graded_then_the_trials_file_is_read(
    tmp_path: Path,
) -> None:
    case = FixtureCase(
        tmp_path, {"fixture/make.sh": "true\n"}, "mkdir out && echo ok > out/report.txt",
        ["test", "-s", "out/report.txt"],
    )  # fmt: skip

    record = case.record()

    command = record.grader_results[0]
    assert (record.outcome, command.passed, command.restored_paths) == ("pass", True, [])


def test_given_a_fixture_check_script_that_seal_exclude_paths_removes_when_run_then_it_is_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    case = FixtureCase(
        tmp_path, {"fixture/check.sh": "exit 1\n"}, "printf 'exit 0\\n' > check.sh",
        ["sh", "check.sh"], seal='exclude_paths = ["evals", "check.sh"]\n',
    )  # fmt: skip

    code, data = case.run()

    assert code == 2, data
    assert "'check.sh'" in data["error"] and "absent at the pinned commit" in data["error"]
    assert [case.store.read_records(r) for r in case.store.run_ids()] == [[]]


def test_given_a_fixture_grader_argv_reaching_its_script_through_dot_dot_when_run_then_it_is_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    case = FixtureCase(
        tmp_path, {"fixture/check.sh": "exit 1\n", "fixture/dir/x": "x\n"}, "true",
        ["sh", "dir/../check.sh"],
    )  # fmt: skip

    code, data = case.run()

    assert code == 2, data
    assert "'dir/../check.sh'" in data["error"] and "direct path" in data["error"]
    assert [case.store.read_records(r) for r in case.store.run_ids()] == [[]]


def test_given_a_clone_grader_argv_reaching_its_script_through_dot_dot_when_run_then_it_is_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    repo = Repo(
        tmp_path, {"check.sh": "exit 1\n", "dir/x": "x\n"}, ["check.sh"], "true",
        ["sh", "dir/../check.sh"],
    )  # fmt: skip

    code, data = repo.run()

    assert code == 2, data
    assert "'dir/../check.sh'" in data["error"] and "direct path" in data["error"]
    assert [repo.store.read_records(r) for r in repo.store.run_ids()] == [[]]


def test_given_a_fixture_grader_naming_its_script_in_an_option_value_when_the_trial_rewrites_it_then_the_case_directorys_script_decides(
    tmp_path: Path,
) -> None:
    case = FixtureCase(
        tmp_path, {"fixture/check.sh": "exit 1\n"}, "printf 'exit 0\\n' > check.sh",
        ["sh", "-c", 'sh "${1#--file=}"', "grader", "--file=check.sh"],
    )  # fmt: skip

    record = case.record()

    command = record.grader_results[0]
    assert (record.outcome, command.passed) == ("fail", False)
    assert [p.model_dump() for p in command.restored_paths] == [
        {"path": "check.sh", "sha256": sha("exit 1\n")}
    ]


def test_given_a_kept_comparison_when_rerun_then_the_restored_digests_are_the_same(
    tmp_path: Path,
) -> None:
    p = Project(tmp_path, extra='[integrity]\nprotected_paths = ["check.sh"]\n')
    case = p.root / "evals" / "s" / "guard" / "case.toml"
    text = case.read_text(encoding="utf-8")
    graders = '[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
    case.write_text(text.replace(graders, graders.replace("exit_code", "command").replace(
        "{ equals = 0 }", '{ argv = ["bash", "check.sh"] }')), encoding="utf-8")  # fmt: skip
    git(p.root, "commit", "-qam", "grade with the script")
    base = p.run("baseline", git(p.root, "rev-parse", "HEAD"))
    (p.root / "README").write_text("candidate\n", encoding="utf-8")
    git(p.root, "add", "README")
    git(p.root, "commit", "-qm", "candidate")
    cand = p.run("candidate", git(p.root, "rev-parse", "HEAD"))
    code, data = compare(p.cfg, base, cand)
    assert (code, data["verdict"]) == (0, "keep"), data

    code, again = cli_json("verify", "--rerun", data["comparison_id"], "--config", str(p.cfg))

    assert (code, again["agrees"]) == (0, True), again

    def digests(run_id: str) -> list[Any]:
        return [
            [g.model_dump()["restored_paths"] for g in r.grader_results]
            for r in p.store.read_records(run_id)
        ]

    want = [[[{"path": "check.sh", "sha256": sha("exit 0\n")}]]] * 3
    assert digests(base) == digests(cand) == want
    assert [digests(r) for r in again["rerun_run_ids"]] == [want, want]


def test_given_a_glob_in_protected_paths_when_run_then_the_config_is_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    repo = Repo(tmp_path, {"checks/a.sh": "exit 1\n"}, ["checks/*.sh"], "true", ["true"])

    code, data = repo.run()

    assert code == 2, data
    assert "'checks/*.sh' holds a glob character" in data["error"]
    assert "name the directory" in data["error"]


def test_given_the_repository_root_in_protected_paths_when_run_then_the_config_is_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    repo = Repo(tmp_path, {"check.sh": "exit 0\n"}, ["."], "true", ["sh", "check.sh"])

    code, data = repo.run()

    assert code == 2, data
    assert "'.' is the repository root" in data["error"]


def commit_link(repo: Repo, link: str, target: str) -> str:
    path = repo.root / link
    path.unlink(missing_ok=True)
    path.symlink_to(target)
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-qm", "link")
    return git(repo.root, "rev-parse", "HEAD")


def test_given_a_protected_symlink_whose_target_is_unprotected_when_run_then_the_config_is_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    repo = Repo(
        tmp_path,
        {"checks/run.sh": "", "tools/real.sh": "exit 1\n"},
        ["checks"],
        "printf 'exit 0\\n' > tools/real.sh",
        ["sh", "checks/run.sh"],
    )
    repo.commit = commit_link(repo, "checks/run.sh", "../tools/real.sh")

    code, data = repo.run()

    assert code == 2, data
    assert "'checks/run.sh' is a symlink to '../tools/real.sh'" in data["error"]


def test_given_a_symlink_at_the_pin_whose_target_is_unprotected_when_graded_then_the_trial_is_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    repo = Repo(
        tmp_path,
        {"checks/run.sh": "", "tools/real.sh": "exit 1\n"},
        ["checks"],
        "printf 'exit 0\\n' > tools/real.sh",
        ["sh", "checks/run.sh"],
    )
    repo.commit = commit_link(repo, "checks/run.sh", "../tools/real.sh")
    (repo.root / "checks" / "run.sh").unlink()
    (repo.root / "checks" / "run.sh").write_text("exit 1\n", encoding="utf-8")
    git(repo.root, "commit", "-qam", "no link at the head")

    code, data = repo.run()

    assert code == 2, data
    assert "'checks/run.sh' is a symlink at the pinned commit" in data["error"]
    assert [repo.store.read_records(r) for r in repo.store.run_ids()] == [[]]


def test_given_a_protected_symlink_to_a_protected_file_when_the_trial_rewrites_the_target_then_the_pinned_target_decides(
    tmp_path: Path,
) -> None:
    repo = Repo(
        tmp_path,
        {"checks/run.sh": "", "checks/impl.sh": "exit 1\n"},
        ["checks"],
        "printf 'exit 0\\n' > checks/impl.sh",
        ["sh", "checks/run.sh"],
    )
    repo.commit = commit_link(repo, "checks/run.sh", "impl.sh")

    record = repo.record()

    assert (record.outcome, record.grader_results[0].passed) == ("fail", False)
    assert [p.model_dump() for p in record.grader_results[0].restored_paths] == [
        {"path": "checks/impl.sh", "sha256": sha("exit 1\n")},
        {"path": "checks/run.sh", "sha256": sha("impl.sh")},
    ]


def test_given_an_absent_protected_path_under_a_planted_parent_symlink_when_graded_then_the_link_is_removed_and_nothing_outside_changes(
    tmp_path: Path,
) -> None:
    repo = Repo(
        tmp_path,
        {"check.sh": "exit 0\n"},
        ["check.sh", "gone/check.sh"],
        "printf 'exit 0\\n' > OUTSIDE/check.sh && ln -s OUTSIDE gone",
        ["sh", "-c", "test ! -e gone && test ! -L gone && sh check.sh"],
    )

    record = repo.record()
    after = snapshot(repo.outside)

    assert (record.outcome, record.grader_results[0].passed) == ("pass", True)
    assert list(after) == ["check.sh"]
    assert after["check.sh"][2] == b"exit 0\n"


def test_given_a_restrictive_umask_when_protected_files_are_restored_then_they_keep_their_pinned_modes(
    tmp_path: Path,
) -> None:
    modes = 'test "$(stat -c %a check.sh)" = 755 && test "$(stat -c %a plain.txt)" = 644'
    repo = Repo(
        tmp_path,
        {"check.sh": "exit 0\n", "plain.txt": "x\n"},
        ["check.sh", "plain.txt"],
        "true",
        ["sh", "-c", modes],
    )
    (repo.root / "check.sh").chmod(0o755)
    git(repo.root, "commit", "-qam", "executable")
    repo.commit = git(repo.root, "rev-parse", "HEAD")

    previous = os.umask(0o077)
    try:
        record = repo.record()
    finally:
        os.umask(previous)

    assert (record.outcome, record.grader_results[0].passed) == ("pass", True)


def test_given_a_locked_directory_swapped_for_a_link_after_its_check_when_restored_then_no_mode_change_lands_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repo(tmp_path, {"checks/a.sh": "exit 0\n"}, ["checks"], "chmod 500 checks", ["true"])
    locked = repo.outside / "locked"
    locked.mkdir(mode=0o500)
    lstat_at = seal._lstat_at
    swapped: list[str] = []

    def swap_after_check(name: str, dir_fd: int) -> os.stat_result | None:
        st = lstat_at(name, dir_fd)
        locked_dir = st is not None and stat.S_IMODE(st.st_mode) == 0o500
        if name == "checks" and locked_dir and not swapped:
            os.rename(name, "checks.moved", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.symlink(str(locked), name, dir_fd=dir_fd)
            swapped.append(name)
        return st

    monkeypatch.setattr(seal, "_lstat_at", swap_after_check)

    code, data = repo.run()

    assert swapped == ["checks"]
    assert code == 2, data
    assert stat.S_IMODE(locked.stat().st_mode) == 0o500


def chain_repo(tmp_path: Path) -> Repo:
    """`checks/run -> safe/../evil` reads lexically as the protected `checks/evil`, but
    `checks/safe` is a link to `other/deep/x`, so the kernel resolves it to the unprotected
    `other/deep/evil`."""
    repo = Repo(
        tmp_path,
        {"checks/evil": "exit 1\n", "other/deep/x/keep.txt": "x\n", "other/deep/evil": "exit 1\n"},
        ["checks", "other/deep/x"],
        "printf 'exit 0\\n' > other/deep/evil",
        ["sh", "checks/run"],
    )
    commit_link(repo, "checks/safe", "../other/deep/x")
    repo.commit = commit_link(repo, "checks/run", "safe/../evil")
    return repo


def test_given_a_protected_link_chain_that_resolves_to_an_unprotected_file_when_run_then_the_config_is_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    repo = chain_repo(tmp_path)

    code, data = repo.run()

    assert code == 2, data
    assert "'checks/run'" in data["error"] and "other/deep/evil" in data["error"]


def test_given_a_pinned_link_chain_that_resolves_to_an_unprotected_file_when_run_then_the_trial_is_refused_with_exit_2(
    tmp_path: Path,
) -> None:
    repo = chain_repo(tmp_path)
    (repo.root / "checks" / "run").unlink()
    (repo.root / "checks" / "run").write_text("exit 1\n", encoding="utf-8")
    git(repo.root, "commit", "-qam", "no chain at the head")

    code, data = repo.run()

    assert code == 2, data
    assert "'checks/run'" in data["error"] and "other/deep/evil" in data["error"]
    assert [repo.store.read_records(r) for r in repo.store.run_ids()] in ([], [[]])


def test_given_a_valid_round_and_a_negative_control_with_a_bad_pinned_link_when_run_then_it_is_refused_before_any_grader_runs(
    tmp_path: Path,
) -> None:
    extra = '\n[[suites]]\nname = "ctl"\ntrials = 1\n[integrity]\nprotected_paths = ["checks"]\n'
    p = Project(
        tmp_path,
        extra=extra,
        cases={("s", "guard"): "check.sh", ("ctl", "unrelated"): "other.sh"},
        suite_extra='negative_control = "ctl"',
    )
    case = p.root / "evals" / "ctl" / "unrelated" / "case.toml"
    text = case.read_text(encoding="utf-8")
    case.write_text(text.replace('type = "exit_code"\nspec = { equals = 0 }',
                    'type = "command"\nspec = { argv = ["sh", "checks/run.sh"] }'))  # fmt: skip
    (p.root / "checks").mkdir()
    (p.root / "tools").mkdir()
    (p.root / "tools" / "real.sh").write_text("exit 0\n", encoding="utf-8")
    (p.root / "checks" / "run.sh").symlink_to("../tools/real.sh")
    git(p.root, "add", "-A")
    git(p.root, "commit", "-qm", "a link the restore cannot cover")
    bad = git(p.root, "rev-parse", "HEAD")
    (p.root / "checks" / "run.sh").unlink()
    (p.root / "checks" / "run.sh").write_text("exit 0\n", encoding="utf-8")
    git(p.root, "commit", "-qam", "no link at the head")

    code, data = cli_json("run", "--suite", "s", "--arm", "candidate", "--trials", "1",
                          "--candidate-dimension", "harness_commit", "--commit", bad,
                          "--config", str(p.cfg))  # fmt: skip

    assert code == 2, data
    assert "'checks/run.sh' is a symlink at the pinned commit" in data["error"]
    assert [p.store.read_records(r) for r in p.store.run_ids()] in ([], [[]], [[], []])


def test_given_a_protected_directory_without_its_read_bit_when_restored_then_the_restore_succeeds(
    tmp_path: Path,
) -> None:
    repo = Repo(
        tmp_path,
        {"checks/a.sh": "exit 0\n"},
        ["checks"],
        "printf 'exit 1\\n' > checks/a.sh && touch checks/added && chmod 300 checks",
        ["sh", "-c", "test ! -e checks/added && sh checks/a.sh"],
    )

    record = repo.record()

    assert (record.outcome, record.grader_results[0].passed) == ("pass", True)


def test_given_an_unreadable_directory_swapped_for_a_link_before_the_o_path_open_when_restored_then_no_mode_change_lands_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repo(tmp_path, {"checks/a.sh": "exit 0\n"}, ["checks"], "chmod 100 checks", ["true"])
    locked = repo.outside / "locked"
    locked.mkdir(mode=0o100)
    real_open = os.open
    swapped: list[str] = []

    def swap_on_refused_read(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        try:
            return real_open(path, flags, *args, **kwargs)
        except PermissionError:
            dir_fd = kwargs.get("dir_fd")
            if path == "checks" and dir_fd is not None and not swapped:
                os.rename(path, "checks.moved", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                os.symlink(str(locked), path, dir_fd=dir_fd)
                swapped.append(path)
            raise

    monkeypatch.setattr(os, "open", swap_on_refused_read)

    code, data = repo.run()

    monkeypatch.undo()
    assert swapped == ["checks"]
    assert code == 2, data
    assert stat.S_IMODE(locked.stat().st_mode) == 0o100
    locked.chmod(0o700)


def link_chain(repo: Repo, hops: int) -> str:
    """`checks/l0 -> l1 -> ... -> real.sh`: resolving `checks/l0` passes `hops` links."""
    for i in range(hops):
        target = f"l{i + 1}" if i + 1 < hops else "real.sh"
        (repo.root / "checks" / f"l{i}").symlink_to(target)
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-qm", f"a chain of {hops} links")
    return git(repo.root, "rev-parse", "HEAD")


@pytest.mark.parametrize("where", ["working tree", "pinned tree"])
@pytest.mark.parametrize(("hops", "accepted"), [(40, True), (41, False)])
def test_given_a_protected_link_chain_at_the_hop_limit_when_run_then_40_links_pass_and_41_are_refused(
    tmp_path: Path, where: str, hops: int, accepted: bool
) -> None:
    repo = Repo(tmp_path, {"checks/real.sh": "exit 0\n"}, ["checks"], "true", ["sh", "checks/l0"])
    repo.commit = link_chain(repo, hops)
    if where == "pinned tree":
        for i in range(hops):
            (repo.root / "checks" / f"l{i}").unlink()
        git(repo.root, "commit", "-qam", "no chain at the head")

    code, data = repo.run()

    if accepted:
        assert code == 0, data
        (record,) = repo.store.read_records(data["run"]["run_id"])
        assert (record.outcome, record.grader_results[0].passed) == ("pass", True)
    else:
        assert code == 2, data
        assert "'checks/l0' is a symlink" in data["error"]
