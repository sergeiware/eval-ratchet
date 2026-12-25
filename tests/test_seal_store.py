"""A run fetches each pinned commit once and gives every trial its own sealed copy."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.conftest import git, make_repo
from tests.helpers import cli, write_case, write_config
from togi import engine, seal
from togi.config import load_config
from togi.errors import SealRefused
from togi.store import Store

# Reports what the trial sees, then changes everything a later trial could notice: the work
# tree, an excluded path, a new commit and a new ref.
SNOOP = """
prompt = "true"

[command]
argv = ["bash", "-c", 'echo "n=$(git rev-list --all | wc -l) r=$(git for-each-ref | wc -l) app=$(cat app.txt) marker=$(test -e marker && echo yes || echo no) evals=$(test -e evals && echo yes || echo no) blob=$(git cat-file -e $0 2>/dev/null && echo yes || echo no)"; echo "$PWD" >&2; echo changed >> app.txt; touch marker; mkdir -p evals; echo leak > evals/leak; git -c user.name=a -c user.email=a@b.invalid commit -qam t; git update-ref refs/heads/leak HEAD', "BLOB"]
requires = ["git"]

[[graders]]
type = "regex"
spec = { target = "stdout", pattern = "^n=1 r=0 app=v2 marker=no evals=no blob=no$" }
"""

PASSING = 'prompt = "true"\n[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\n'
SELF = 'workspace = { repo = "@self", commit = "@candidate" }'
SECRET = b"the answer\n"
SECRET_BLOB = hashlib.sha1(b"blob %d\0" % len(SECRET) + SECRET).hexdigest()


def self_project(tmp_path: Path, body: str = SNOOP, exclude: str = '["evals"]') -> Path:
    """A config inside a two-commit repository whose second commit is under test."""
    repo = tmp_path / "harness"
    cfg = write_config(repo, tmp_path / "rec")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    cfg.write_text(
        cfg.read_text().replace(
            "min_free_mb = 0",
            f'min_free_mb = 0\nscratch_root = "{scratch}"\nexclude_paths = {exclude}',
        )
    )
    write_case(repo, "c1", body.replace("BLOB", SECRET_BLOB), workspace=SELF)
    (repo / "evals" / "secret.txt").write_bytes(SECRET)
    (repo / "app.txt").write_text("v1\n")
    make_repo(repo, {})
    (repo / "app.txt").write_text("v2\n")
    git(repo, "commit", "-qam", "v2")
    return cfg


def run(cfg: Path, trials: int) -> tuple[int, str]:
    result = cli("run", "--suite", "s", "--trials", str(trials), "--config", str(cfg))
    return result.exit_code, result.stdout.strip()


@needs_bwrap
def test_given_a_trial_that_changes_its_copy_when_later_trials_start_then_each_sees_only_the_pin(
    tmp_path: Path,
) -> None:
    cfg = self_project(tmp_path)
    code, run_id = run(cfg, 3)
    records = Store(tmp_path / "rec").read_records(run_id)
    assert code == 0, [r.grader_results for r in records]
    assert [r.outcome for r in records] == ["pass"] * 3
    art = tmp_path / "rec" / "runs" / run_id / "artifacts" / "c1"
    dirs = [Path((art / str(t) / "stderr.txt").read_text().strip()) for t in (1, 2, 3)]
    assert len(set(dirs)) == 3, "every trial gets its own copy"
    assert not any(d.exists() for d in dirs), "every copy is deleted after its trial"


@needs_bwrap
def test_given_excluded_paths_when_each_trial_copy_is_made_then_none_holds_them(
    tmp_path: Path,
) -> None:
    cfg = self_project(tmp_path)
    code, run_id = run(cfg, 2)
    out = tmp_path / "rec" / "runs" / run_id / "artifacts" / "c1"
    for t in (1, 2):
        assert "evals=no blob=no" in (out / str(t) / "stdout.txt").read_text()
    assert code == 0


@needs_bwrap
def test_given_several_trials_and_cases_when_run_then_each_commit_is_fetched_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = self_project(tmp_path)
    write_case(tmp_path / "harness", "c2", PASSING, workspace=SELF)
    write_case(tmp_path / "harness", "f1", PASSING)
    git(tmp_path / "harness", "add", "-A")
    git(tmp_path / "harness", "commit", "-qm", "more cases")
    fetched: list[str] = []
    real = seal.git

    def counting(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
        if args[:1] == ("fetch",):
            fetched.append(args[-2])
        return real(cwd, *args, env=env)

    monkeypatch.setattr(seal, "git", counting)
    code, run_id = run(cfg, 3)
    assert code == 0, Store(tmp_path / "rec").read_records(run_id)
    assert len(Store(tmp_path / "rec").read_records(run_id)) == 9
    assert len(fetched) == 2, fetched  # the harness commit once, the fixture once
    assert list((tmp_path / "scratch").iterdir()) == []


@needs_bwrap
def test_given_a_round_that_fails_mid_run_when_it_ends_then_the_template_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = self_project(tmp_path, body=PASSING)
    scratch = tmp_path / "scratch"
    seen: list[int] = []

    def crash(*_: object) -> None:
        seen.append(len(list(scratch.iterdir())))
        raise RuntimeError("grader host died")

    monkeypatch.setattr(engine, "_grade", crash)
    result = cli("run", "--suite", "s", "--trials", "2", "--config", str(cfg), "--json")
    assert result.exit_code == 1
    assert "grader host died" in json.loads(result.stdout)["error"]
    assert seen == [2], "the template and the trial's copy existed while the trial ran"
    assert list(scratch.iterdir()) == []
    (run_dir,) = (tmp_path / "rec" / "runs").iterdir()
    assert Store(tmp_path / "rec").read_suite_run(run_dir.name).state == "invalid"


def test_given_a_template_that_cannot_be_prepared_when_run_then_every_trial_is_refused(
    tmp_path: Path,
) -> None:
    cfg = self_project(tmp_path, body=PASSING, exclude='["../outside"]')
    code, run_id = run(cfg, 2)
    assert code == 5
    records = Store(tmp_path / "rec").read_records(run_id)
    assert [r.outcome for r in records] == ["error", "error"]
    assert list((tmp_path / "scratch").iterdir()) == []


@needs_bwrap
def test_given_a_mount_that_exposes_the_template_when_a_trial_starts_then_it_is_refused(
    tmp_path: Path,
) -> None:
    cfg = self_project(tmp_path, body=PASSING)
    scratch = tmp_path / "scratch"
    cfg.write_text(cfg.read_text() + f'\n[runners.command]\nro_paths = ["{scratch}"]\n')
    git(tmp_path / "harness", "commit", "-qam", "mount the scratch root")
    result = cli("run", "--suite", "s", "--config", str(cfg), "--json")
    assert result.exit_code == 2
    error = json.loads(result.stdout)["error"]
    assert "could reach protected paths" in error
    assert f"readable {scratch}/w-" in error
    assert list(scratch.iterdir()) == []


# The copy guard, on the store directly -------------------------------------------------------


def template_repo(tmp_path: Path) -> tuple[seal.SealStore, seal.SealTemplate, str]:
    src = tmp_path / "src"
    commit = make_repo(src, {"app.txt": "v1\n", "evals/s/c/case.toml": "secret\n"})
    store = seal.SealStore()
    return store, store.template(str(src), commit, ["evals"], tmp_path / "scratch", 0), commit


def index_an_excluded_file(clone: Path) -> None:
    """Put an excluded path back into the template's index, which each copy is written from."""
    (clone / "evals").mkdir()
    (clone / "evals" / "leak.txt").write_text("leak\n")
    git(clone, "add", "-f", "evals/leak.txt")


@pytest.mark.parametrize(
    ("tamper", "reason"),
    [
        (lambda p: git(p, "update-ref", "refs/heads/leak", "HEAD"), "resolves other refs"),
        (index_an_excluded_file, "still holds the excluded path 'evals'"),
        (lambda p: (p / ".git" / "hooks" / "x").symlink_to("/etc/hostname"), "holds a symlink"),
        (lambda p: (p / ".git" / "commondir").write_text("/elsewhere\n"), "holds commondir"),
        (lambda p: (p / ".git" / "gitdir").write_text("/elsewhere\n"), "holds gitdir"),
        (
            lambda p: (p / ".git" / "objects" / "info" / "alternates").write_text("/x\n"),
            "holds objects/info/alternates",
        ),
    ],
)
def test_given_a_copy_that_fails_its_check_when_a_trial_would_start_then_it_never_starts(
    tmp_path: Path, tamper: object, reason: str
) -> None:
    store, tmpl, commit = template_repo(tmp_path)
    try:
        tamper(tmpl.path)  # type: ignore[operator]
        started = []
        with (
            pytest.raises(SealRefused, match=reason),
            store.trial(str(tmp_path / "src"), commit, ["evals"], tmp_path / "scratch", 0),
        ):
            started.append(True)
        assert started == []
        assert list((tmp_path / "scratch").iterdir()) == [tmpl.base]
    finally:
        store.close()
    assert list((tmp_path / "scratch").iterdir()) == []


HOOKED = """
prompt = "true"

[command]
argv = ["bash", "-c", "test ! -e hooked && test ! -e .git/hooks/commit-msg"]
requires = ["git"]

[[graders]]
type = "exit_code"
spec = { equals = 0 }
"""


@needs_bwrap
def test_given_host_git_hooks_when_fixtures_and_templates_are_made_then_none_runs(
    tmp_path: Path, isolated_home: Path
) -> None:
    cfg = self_project(tmp_path, body=HOOKED)
    write_case(tmp_path / "harness", "f1", HOOKED)
    git(tmp_path / "harness", "add", "-A")
    git(tmp_path / "harness", "commit", "-qm", "f1")
    hooks = tmp_path / "host-hooks"
    hooks.mkdir()
    for name, body in (("commit-msg", "exit 1"), ("post-checkout", "touch hooked")):
        (hooks / name).write_text(f"#!/bin/sh\n{body}\n")
        (hooks / name).chmod(0o755)
    template = tmp_path / "host-template"
    shutil.copytree(hooks, template / "hooks")
    (isolated_home / ".gitconfig").write_text(
        f"[core]\n\thooksPath = {hooks}\n[init]\n\ttemplateDir = {template}\n"
    )
    code, run_id = run(cfg, 1)
    records = Store(tmp_path / "rec").read_records(run_id)
    assert sorted((r.case_id, r.outcome) for r in records) == [("c1", "pass"), ("f1", "pass")]
    assert code == 0


def test_given_a_template_whose_git_dir_points_outside_when_prepared_then_it_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = seal._purge_excluded

    def purge_and_link(clone: Path, exclude: list[str]) -> list[str]:
        purged = real(clone, exclude)
        (clone / ".git" / "commondir").write_text("/elsewhere\n")
        return purged

    monkeypatch.setattr(seal, "_purge_excluded", purge_and_link)
    src = tmp_path / "src"
    commit = make_repo(src, {"app.txt": "v1\n"})
    store = seal.SealStore()
    with pytest.raises(SealRefused, match="holds commondir"):
        store.template(str(src), commit, ["evals"], tmp_path / "scratch", 0)
    assert store.paths == ()
    assert list((tmp_path / "scratch").iterdir()) == []


def test_given_a_copy_that_hard_links_the_template_when_made_then_no_trial_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _, commit = template_repo(tmp_path)
    real = shutil.copytree
    monkeypatch.setattr(
        shutil, "copytree", lambda s, d, *_, **__: real(s, d, copy_function=os.link)
    )
    try:
        with (
            pytest.raises(SealRefused, match="shares a file with its template"),
            store.trial(str(tmp_path / "src"), commit, ["evals"], tmp_path / "scratch", 0),
        ):
            pytest.fail("the trial started")
    finally:
        store.close()


LOCKING = """
prompt = "mkdir -p d/e && touch d/e/f && chmod 000 d/e && chmod 500 d"
[[graders]]
type = "exit_code"
spec = { equals = 0 }
"""


@needs_bwrap
def test_given_a_trial_that_locks_a_directory_in_its_copy_when_it_ends_then_the_copy_is_gone(
    tmp_path: Path,
) -> None:
    cfg = self_project(tmp_path, body=LOCKING)
    code, run_id = run(cfg, 2)
    assert code == 0, Store(tmp_path / "rec").read_records(run_id)
    assert list((tmp_path / "scratch").iterdir()) == []


def test_given_a_copy_that_cannot_be_deleted_when_the_trial_ends_then_the_round_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = self_project(tmp_path, body=PASSING)
    scratch = tmp_path / "scratch"
    real = shutil.rmtree

    def stuck(path: object, *args: object, **kwargs: object) -> None:
        if not Path(str(path)).is_relative_to(scratch):
            real(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(shutil, "rmtree", stuck)
    result = cli("run", "--suite", "s", "--config", str(cfg), "--json")
    assert result.exit_code == 2
    error = json.loads(result.stdout)["error"]
    assert f"could not delete {scratch}/w-" in error


@needs_bwrap
def test_given_two_runs_at_one_commit_when_executed_together_then_each_seals_its_own_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = self_project(tmp_path, body=PASSING)
    write_case(tmp_path / "harness", "f1", PASSING)
    git(tmp_path / "harness", "add", "-A")
    git(tmp_path / "harness", "commit", "-qm", "f1")
    fetched: list[str] = []
    real = seal.git

    def counting(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
        if args[:1] == ("fetch",):
            fetched.append(args[-2])
        return real(cwd, *args, env=env)

    monkeypatch.setattr(seal, "git", counting)
    cfg = load_config(cfg_path)
    baseline = engine.prepare_run(cfg, "s", trials=2)
    candidate = engine.prepare_run(
        cfg, "s", arm="candidate", candidate_dimension="artifact_digest", trials=2
    )
    runs = engine.execute_runs([baseline, candidate])
    assert [r.state for r in runs] == ["complete", "complete"]
    # Two runs, each with the self commit and the fixture: four fetches, two per run.
    assert len(fetched) == 4, fetched
    assert fetched.count(str(cfg.repo_root)) == 2, "no two runs share a template"
    assert len(set(fetched)) == 3, "no two runs share a fixture repository"
    assert list((tmp_path / "scratch").iterdir()) == []


def test_given_workspace_paths_when_a_trial_copy_is_made_then_only_those_files_are_written(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    commit = make_repo(repo, {"hooks/h.sh": "h\n", "big.txt": "big\n"})
    store = seal.SealStore()
    try:
        with store.trial(str(repo), commit, [], tmp_path, 1, paths=("hooks",)) as clone:
            assert (clone.path / "hooks" / "h.sh").read_text() == "h\n"
            assert not (clone.path / "big.txt").exists()
            assert git(clone.path, "status", "--porcelain").strip() == ""
    finally:
        store.close()


def test_given_a_workspace_path_the_commit_lacks_when_a_copy_is_made_then_no_trial_starts(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    commit = make_repo(repo, {"a.txt": "a\n"})
    store = seal.SealStore()
    try:
        with (
            pytest.raises(SealRefused, match="not in the pinned commit"),
            store.trial(str(repo), commit, [], tmp_path, 1, paths=("absent",)),
        ):
            pass
    finally:
        store.close()


def test_given_workspace_paths_when_a_trial_copy_is_made_then_other_contents_cannot_be_read(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    commit = make_repo(repo, {"hooks/h.sh": "h\n", "graders/g.sh": "g\n", "deep/big.txt": "big\n"})
    big = git(repo, "rev-parse", f"{commit}:deep/big.txt").strip()
    kept = git(repo, "rev-parse", f"{commit}:graders/g.sh").strip()
    store = seal.SealStore()
    try:
        with store.trial(
            str(repo), commit, [], tmp_path, 1, paths=("hooks",), keep=("graders",)
        ) as clone:
            have = git(
                clone.path, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
            ).split()
            assert big not in have
            assert kept in have, "what the engine restores before grading stays readable"
            assert not (clone.path / "graders").exists()
            assert git(clone.path, "status", "--porcelain").strip() == ""
            (clone.path / "hooks" / "h.sh").write_text("changed\n")
            assert git(clone.path, "diff", "HEAD", "--name-only").split() == ["hooks/h.sh"]
    finally:
        store.close()


def test_given_excluded_and_workspace_paths_when_a_copy_is_made_then_neither_content_is_held(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    commit = make_repo(repo, {"hooks/h.sh": "h\n", "evals/a.txt": "a\n", "big.txt": "big\n"})
    hidden = [
        git(repo, "rev-parse", f"{commit}:{path}").strip() for path in ("evals/a.txt", "big.txt")
    ]
    store = seal.SealStore()
    try:
        with store.trial(str(repo), commit, ["evals"], tmp_path, 1, paths=("hooks",)) as clone:
            have = git(
                clone.path, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
            ).split()
            assert not set(hidden) & set(have)
            assert set(hidden) <= set(clone.purged)
    finally:
        store.close()


@pytest.mark.parametrize("paths", [(), ("hooks",)])
def test_given_left_out_paths_when_a_copy_is_made_then_git_is_clean_and_names_are_gone(
    tmp_path: Path, paths: tuple[str, ...]
) -> None:
    repo = tmp_path / "repo"
    commit = make_repo(
        repo, {"hooks/h.sh": "h\n", "evals/secret-name.txt": "a\n", "more.txt": "m\n"}
    )
    source_tree = git(repo, "rev-parse", f"{commit}^{{tree}}").strip()
    store = seal.SealStore()
    try:
        with store.trial(str(repo), commit, ["evals"], tmp_path, 1, paths=paths) as clone:
            head = git(clone.path, "rev-parse", "HEAD").strip()
            assert head == clone.sealed_commit != clone.commit == commit
            assert git(clone.path, "status", "--porcelain").strip() == ""
            assert git(clone.path, "diff", "HEAD").strip() == ""
            assert git(clone.path, "fsck", "--full", "--no-progress").strip() == ""
            assert git(clone.path, "rev-list", "--all", "HEAD").split() == [head]
            assert "secret-name" not in git(clone.path, "ls-tree", "-r", "-t", "HEAD")
            assert {commit, source_tree} <= set(clone.purged)
            (clone.path / "hooks" / "h.sh").write_text("changed\n")
            assert git(clone.path, "status", "--porcelain").split() == ["M", "hooks/h.sh"]
        with store.trial(str(repo), commit, ["evals"], tmp_path, 1, paths=paths) as again:
            assert again.sealed_commit == head
    finally:
        store.close()


def test_given_nothing_left_out_when_a_copy_is_made_then_head_is_the_pinned_commit(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    commit = make_repo(repo, {"app.txt": "v1\n"})
    store = seal.SealStore()
    try:
        with store.trial(str(repo), commit, ["evals"], tmp_path, 1) as clone:
            assert clone.sealed_commit == commit
    finally:
        store.close()
