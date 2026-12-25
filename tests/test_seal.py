from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.conftest import git, make_repo
from tests.helpers import cli, write_case, write_config
from togi.errors import SealRefused
from togi.seal import sealed_clone, verify_isolation
from togi.store import Store

EXIT0 = """
[[graders]]
type = "exit_code"
spec = { equals = 0 }
"""


def two_commit_repo(path: Path) -> tuple[str, str]:
    first = make_repo(
        path,
        {
            "app.txt": "v1\n",
            "shared.txt": "same\n",
            "evals/s/c/case.toml": "secret case\n",
            "evals/s/c/same.txt": "same\n",
        },
    )
    (path / "app.txt").write_text("v2 answer\n")
    git(path, "commit", "-qam", "second")
    git(path, "branch", "answers")
    git(path, "tag", "v2")
    second = git(path, "rev-parse", "HEAD")
    return first, second


def probe(clone: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=clone, capture_output=True, text=True)


def test_given_a_pinned_commit_when_sealed_then_the_clone_holds_only_that_commit(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    first, second = two_commit_repo(src)
    with sealed_clone(str(src), first, ["evals"], tmp_path / "scratch", 0) as clone:
        assert probe(clone.path, "rev-parse", "HEAD").stdout.strip() == clone.sealed_commit
        assert probe(clone.path, "for-each-ref").stdout == ""
        assert probe(clone.path, "cat-file", "-e", f"{second}^{{commit}}").returncode != 0
        assert probe(clone.path, "rev-parse", "--verify", "answers").returncode != 0
        assert probe(clone.path, "rev-parse", "--verify", "v2").returncode != 0
        assert probe(clone.path, "log", "--all", "--format=%H").stdout.split() == [
            clone.sealed_commit
        ]
        assert (clone.path / "app.txt").read_text() == "v1\n"


def test_given_exclude_paths_when_sealed_then_the_evals_tree_is_unreadable_but_shared_blobs_stay(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    first, _ = two_commit_repo(src)
    with sealed_clone(str(src), first, ["evals"], tmp_path / "scratch", 0) as clone:
        assert not (clone.path / "evals").exists()
        assert probe(clone.path, "cat-file", "-e", "HEAD:evals/s/c/case.toml").returncode != 0
        assert probe(clone.path, "show", "HEAD:evals/s/c/case.toml").returncode != 0
        assert (clone.path / "shared.txt").read_text() == "same\n"
        assert probe(clone.path, "cat-file", "-p", "HEAD:shared.txt").stdout == "same\n"


def test_given_a_large_commit_when_sealed_then_its_objects_stay_packed_and_excluded_ones_are_gone(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    files = {f"src/f{i}.txt": f"file {i}\n" for i in range(300)}
    files.update({f"evals/s/c{i}/case.toml": f"secret {i}\n" for i in range(20)})
    commit = make_repo(src, files)
    with sealed_clone(str(src), commit, ["evals"], tmp_path / "scratch", 0) as clone:
        objects = clone.path / ".git" / "objects"
        assert list(objects.glob("[0-9a-f][0-9a-f]/*")) == []
        assert len(list((objects / "pack").glob("pack-*.pack"))) == 1
        assert probe(clone.path, "cat-file", "-e", f"{commit}:evals/s/c3/case.toml").returncode
        assert probe(clone.path, "cat-file", "-p", "HEAD:src/f7.txt").stdout == "file 7\n"
        assert (clone.path / "src" / "f299.txt").read_text() == "file 299\n"
        assert not (clone.path / "evals").exists()


def test_given_a_purged_object_still_readable_when_isolation_is_checked_then_the_trial_is_aborted(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    first, _ = two_commit_repo(src)
    with sealed_clone(str(src), first, ["evals"], tmp_path / "scratch", 0) as clone:
        kept = probe(clone.path, "rev-parse", "HEAD:shared.txt").stdout.strip()
        gone = git(src, "rev-parse", f"{first}:evals/s/c/case.toml")
        verify_isolation(clone.path, clone.sealed_commit, [gone])
        with pytest.raises(SealRefused, match=f"excluded object {kept[:12]} is still readable"):
            verify_isolation(clone.path, clone.sealed_commit, [gone, kept])


def test_given_a_trial_when_its_context_ends_then_the_clone_is_removed(tmp_path: Path) -> None:
    src = tmp_path / "src"
    first, _ = two_commit_repo(src)
    with sealed_clone(str(src), first, [], tmp_path / "scratch", 0) as clone:
        base = clone.base
        assert base.is_dir()
    assert not base.exists()


def test_given_another_ref_in_the_clone_when_isolation_is_checked_then_the_trial_is_aborted(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    first, _ = two_commit_repo(src)
    with sealed_clone(str(src), first, [], tmp_path / "scratch", 0) as clone:
        git(clone.path, "update-ref", "refs/heads/leak", first)
        with pytest.raises(SealRefused, match="resolves other refs"):
            verify_isolation(clone.path, first, [])


def test_given_a_second_commit_object_in_the_clone_when_checked_then_the_trial_is_aborted(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    first, second = two_commit_repo(src)
    with sealed_clone(str(src), first, [], tmp_path / "scratch", 0) as clone:
        git(clone.path, "fetch", "-q", "--no-write-fetch-head", str(src), second)
        with pytest.raises(SealRefused, match="2 commits"):
            verify_isolation(clone.path, first, [])


def test_given_free_space_below_the_floor_when_sealing_then_refused_before_cloning(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    first, _ = two_commit_repo(src)
    scratch = tmp_path / "scratch"
    with (
        pytest.raises(SealRefused, match="below the"),
        sealed_clone(str(src), first, [], scratch, 10**12),
    ):
        pass
    assert list(scratch.iterdir()) == []


def test_given_an_abbreviated_commit_when_sealing_then_refused(tmp_path: Path) -> None:
    src = tmp_path / "src"
    first, _ = two_commit_repo(src)
    with (
        pytest.raises(SealRefused, match="not a full commit id"),
        sealed_clone(str(src), first[:8], [], tmp_path, 0),
    ):
        pass


# Through the CLI ------------------------------------------------------------------------------


def test_given_a_floor_above_free_space_when_run_then_each_trial_is_refused_and_recorded_as_error(
    tmp_path: Path,
) -> None:
    root = tmp_path / "p"
    cfg = write_config(root, tmp_path / "rec")
    cfg.write_text(cfg.read_text().replace("min_free_mb = 0", "min_free_mb = 999999999999"))
    write_case(root, "c1", 'prompt = "true"\n' + EXIT0)
    result = cli("run", "--suite", "s", "--trials", "2", "--config", str(cfg))
    assert result.exit_code == 5
    store = Store(tmp_path / "rec")
    records = store.read_records(result.stdout.strip())
    assert [r.outcome for r in records] == ["error", "error"]


@needs_bwrap
@pytest.mark.parametrize(("code", "outcome"), [(0, "pass"), (2, "pass"), (3, "error")])
def test_given_an_admission_command_when_run_then_its_exit_code_admits_holds_or_refuses(
    tmp_path: Path, code: int, outcome: str
) -> None:
    root = tmp_path / "p"
    marker = tmp_path / "calls.txt"
    cfg = write_config(
        root,
        tmp_path / "rec",
        extra=f'\n[admission]\ncommand = ["bash", "-c", "echo x >> {marker}; exit {code}"]\n',
    )
    write_case(root, "c1", 'prompt = "true"\n' + EXIT0)
    result = cli("run", "--suite", "s", "--trials", "2", "--config", str(cfg))
    records = Store(tmp_path / "rec").read_records(result.stdout.strip())
    assert [r.outcome for r in records] == [outcome, outcome]
    assert marker.read_text().count("x") == 2
    assert result.exit_code == (0 if outcome == "pass" else 5)


ENV_CASE = """
prompt = "true"

[command]
argv = ["bash", "-c", "env | cut -d= -f1 | sort; echo ---; printf '%s\\n' \\"$HOME\\" \\"$PWD\\""]
env = ["TOGI_ALLOWED", "OUT"]

[[graders]]
type = "exit_code"
spec = { equals = 0 }
"""


@needs_bwrap
def test_given_a_trial_when_it_runs_then_only_enumerated_environment_names_reach_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setenv("TOGI_ALLOWED", "1")
    monkeypatch.setenv("TOGI_FAKE_PROVIDER_KEY", "not-a-real-value")
    monkeypatch.setenv("OUT", str(out))
    root = tmp_path / "p"
    cfg = write_config(root, tmp_path / "rec")
    write_case(root, "c1", ENV_CASE)
    result = cli("run", "--suite", "s", "--config", str(cfg))
    assert result.exit_code == 0, result.stderr
    art = tmp_path / "rec" / "runs" / result.stdout.strip() / "artifacts" / "c1" / "1"
    listing, _, places = (art / "stdout.txt").read_text().partition("---\n")
    names = set(listing.split())
    assert "TOGI_ALLOWED" in names
    assert "TOGI_FAKE_PROVIDER_KEY" not in names
    assert names <= {
        "TOGI_ALLOWED",
        "OUT",
        "PATH",
        "LANG",
        "HOME",
        "PWD",
        "SHLVL",
        "_",
        "OLDPWD",
    }
    home, pwd = (Path(p) for p in places.split())
    assert home != Path.home() and home.parent == pwd.parent
    assert not pwd.exists(), "the clone must be removed after grading"
    assert not pwd.is_relative_to(root) and not pwd.is_relative_to(tmp_path / "rec")


SELF_CASE = """
prompt = "true"

[command]
argv = ["bash", "-c", "test ! -e evals && cat app.txt"]

[[graders]]
type = "exit_code"
spec = { equals = 0 }

[[graders]]
type = "regex"
spec = { target = "stdout", pattern = "^v2$" }
"""


def self_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "harness"
    cfg = write_config(repo, tmp_path / "rec")
    write_case(
        repo, "c1", SELF_CASE, workspace='workspace = { repo = "@self", commit = "@candidate" }'
    )
    (repo / "app.txt").write_text("v1\n")
    first = make_repo(repo, {})
    (repo / "app.txt").write_text("v2\n")
    git(repo, "commit", "-qam", "v2")
    second = git(repo, "rev-parse", "HEAD")
    return cfg, first, second


@needs_bwrap
def test_given_a_self_workspace_when_run_at_a_commit_then_that_commit_is_sealed_and_keyed(
    tmp_path: Path,
) -> None:
    cfg, first, second = self_repo(tmp_path)
    head = cli("run", "--suite", "s", "--config", str(cfg))
    assert head.exit_code == 0, head.stderr
    rec = Store(tmp_path / "rec").read_records(head.stdout.strip())[0]
    assert rec.comparability_key.harness_commit == second

    old = cli("run", "--suite", "s", "--commit", first, "--config", str(cfg))
    assert old.exit_code == 5
    rec = Store(tmp_path / "rec").read_records(old.stdout.strip())[0]
    assert rec.comparability_key.harness_commit == first
    assert [g.passed for g in rec.grader_results] == [True, False]


def test_given_a_commit_that_does_not_resolve_when_run_then_exit_2(tmp_path: Path) -> None:
    cfg, _, _ = self_repo(tmp_path)
    result = cli("run", "--suite", "s", "--commit", "deadbeef" * 5, "--config", str(cfg))
    assert result.exit_code == 2
    assert "does not resolve" in result.stderr


def test_given_a_self_workspace_outside_any_repository_when_validated_then_refused(
    tmp_path: Path,
) -> None:
    root = tmp_path / "plain"
    cfg = write_config(root, tmp_path / "rec")
    write_case(
        root, "c1", SELF_CASE, workspace='workspace = { repo = "@self", commit = "@candidate" }'
    )
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 2
    assert "needs the config inside a git repository" in result.stderr


@needs_bwrap
def test_given_a_trial_when_it_reads_records_dir_paths_then_none_are_in_its_workspace(
    tmp_path: Path,
) -> None:
    root = tmp_path / "p"
    cfg = write_config(root, tmp_path / "rec")
    write_case(root, "c1", 'prompt = "ls -a"\n' + EXIT0)
    result = cli("run", "--suite", "s", "--config", str(cfg), "--json")
    data = json.loads(result.stdout)
    run_id = data["run"]["run_id"]
    listing = (
        tmp_path / "rec" / "runs" / run_id / "artifacts" / "c1" / "1" / "stdout.txt"
    ).read_text()
    assert "records.jsonl" not in listing and "suite_run.json" not in listing
