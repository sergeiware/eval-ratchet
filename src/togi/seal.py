"""Sealed trial workspaces at the `score` tier (contract section 6).

A trial gets a fresh clone of one pinned commit in a new directory outside every repository. The
clone has no refs but a detached HEAD, holds no other commit, and has `seal.exclude_paths` removed
from the work tree, the index and the object store, so `git show HEAD:evals/...` cannot read a
case. A run fetches each pinned commit once into a sealed template (`SealStore`) and gives each
trial its own copy of it, checked again before the trial starts. The `block` tier's process
sandbox is not built here.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from togi.config import chain_problem, covers, git_toplevel
from togi.errors import EnvironmentRefused, IntegrityRefused, SealRefused

_FULL_SHA = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
# Trial-visible names stay neutral (vocabulary blinding): no engine name, no measuring words.
TRIAL_DIR_PATTERN = "w-xxxxxxxx"
CLONE_DIR = "repo"
HOME_DIR = "home"
PARALLEL_CHECKOUT = "checkout.workers=0"  # one worker per core: halves writing a large tree
FIXTURE_IDENTITY = {
    "GIT_AUTHOR_NAME": "w",
    "GIT_AUTHOR_EMAIL": "w@example.invalid",
    "GIT_COMMITTER_NAME": "w",
    "GIT_COMMITTER_EMAIL": "w@example.invalid",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
}


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    if extra:
        env.update(extra)
    return env


def _local_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for git work on a repository the engine made: no global config either, so
    the host's hooks, templates and filters never run in or change a fixture or a trial clone."""
    return _git_env({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **(extra or {})})


def git(cwd: Path, *args: str, env: dict[str, str] | None = None, stdin: str | None = None) -> str:
    out = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env or _git_env(),
        capture_output=True,
        text=True,
        input=stdin,
    )
    if out.returncode != 0:
        raise SealRefused(f"git {' '.join(args[:2])} failed: {out.stderr.strip()[:300]}")
    return out.stdout


def resolve_commit(repo: Path, rev: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}").strip()


def check_free_space(where: Path, min_free_mb: int) -> None:
    free_mb = shutil.disk_usage(where).free // (1024 * 1024)
    if free_mb < min_free_mb:
        raise SealRefused(f"free space {free_mb} MB at {where} is below the {min_free_mb} MB floor")


def neutral_dir(parent: Path) -> Path:
    """Create `<parent>/w-<8 hex>`; the name never carries a measuring word."""
    for _ in range(100):
        path = parent / f"w-{secrets.token_hex(4)}"
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return path.resolve()
    raise SealRefused(f"could not create a trial directory under {parent}")


def scratch_base(scratch_root: Path | None) -> Path:
    base = scratch_root or Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    return base


def fixture_commit(fixture: Path, dest: Path) -> str:
    """Copy a fixture tree into a new repository at dest; return its deterministic commit."""
    shutil.copytree(fixture, dest)
    env = _local_env(FIXTURE_IDENTITY)
    git(dest, "init", "-q", env=env)
    git(dest, "add", "-A", env=env)
    git(dest, "commit", "-q", "--allow-empty", "-m", "fixture", env=env)
    return resolve_commit(dest, "HEAD")


@dataclass(frozen=True)
class SealedClone:
    base: Path
    path: Path
    home: Path
    commit: str
    sealed_commit: str
    exclude_paths: tuple[str, ...] = ()
    purged: tuple[str, ...] = ()
    template: Path | None = None  # the run's sealed checkout this copy was made from


def _repack(clone: Path, keep: list[str]) -> None:
    """Rewrite the object store as one pack of `keep` and nothing else.

    Writing one new pack from the kept ids and deleting the old packs and loose objects removes
    every other object without unpacking tens of thousands of files first.
    """
    objects = clone / ".git" / "objects"
    old_packs = sorted((objects / "pack").glob("pack-*"))
    out = subprocess.run(
        ["git", "pack-objects", "-q", str(objects / "pack" / "pack")],
        cwd=clone,
        env=_git_env(),
        input="\n".join(keep) + "\n",
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        raise SealRefused(f"git pack-objects failed: {out.stderr.strip()[:300]}")
    new_pack = {f"pack-{out.stdout.strip()}.{ext}" for ext in ("pack", "idx", "rev")}
    for path in old_packs:
        if path.name not in new_pack:
            path.unlink()
    for loose_dir in objects.glob("[0-9a-f][0-9a-f]"):
        shutil.rmtree(loose_dir)


def _purge_excluded(clone: Path, exclude_paths: list[str]) -> None:
    """Remove excluded paths from the index and the work tree."""
    root = clone.resolve()
    present = []
    for rel in exclude_paths:
        target = (root / rel).resolve()
        if not target.is_relative_to(root) or target == root:
            raise SealRefused(f"seal.exclude_paths entry {rel!r} escapes the clone")
        present.append(rel)
    if not present:
        return
    git(clone, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *present)
    for rel in present:
        target = root / rel
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        elif target.exists() or target.is_symlink():
            target.unlink()


def _purge_outside(clone: Path, scope: tuple[str, ...]) -> None:
    """Remove from the index every entry no `scope` entry covers."""
    names = git(clone, "ls-files", "-z").split("\0")[:-1]
    outside = [name for name in names if not any(covers(x, name) for x in scope)]
    if outside:
        git(clone, "update-index", "--force-remove", "-z", "--stdin",
            stdin="".join(f"{name}\0" for name in outside))  # fmt: skip


def _seal_commit(clone: Path, commit: str) -> tuple[str, list[str]]:
    """(the commit the clone's HEAD is at, the ids removed from its object store).

    When the index still holds the whole of `commit`, that commit stays. Otherwise HEAD moves to a
    root commit of the index, the same one for the same tree, and the object store keeps only what
    it reaches, so `git status`, `git diff` and `git fsck` are clean in the clone and neither the
    contents nor the names of what was removed can be read there.
    """
    env = _local_env(FIXTURE_IDENTITY)
    tree = git(clone, "write-tree", env=env).strip()
    if tree == git(clone, "rev-parse", f"{commit}^{{tree}}").strip():
        return commit, []
    sealed = git(clone, "commit-tree", tree, "-m", "snapshot", env=env).strip()
    git(clone, "update-ref", "--no-deref", "HEAD", sealed, env=env)
    held = git(clone, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").split()
    keep = git(clone, "rev-list", "--objects", "--no-object-names", sealed).split()
    _repack(clone, keep)
    (clone / ".git" / "shallow").unlink(missing_ok=True)
    shutil.rmtree(clone / ".git" / "logs", ignore_errors=True)
    return sealed, sorted(set(held) - set(keep))


def verify_isolation(clone: Path, commit: str, purged: list[str]) -> None:
    """Refuse unless only the pinned commit resolves and no excluded object is readable."""
    git_dir = clone / ".git"
    refs = git(clone, "for-each-ref", "--format=%(refname)").split()
    if refs:
        raise SealRefused(f"trial clone resolves other refs: {refs[:5]}")
    for name in ("packed-refs", "FETCH_HEAD", "ORIG_HEAD", "objects/info/alternates"):
        if (git_dir / name).exists():
            raise SealRefused(f"trial clone has {name}")
    head = git(clone, "rev-parse", "HEAD").strip()
    if head != commit:
        raise SealRefused(f"trial clone HEAD {head} is not the pinned commit {commit}")
    batch = git(
        clone, "cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)"
    )
    commits = {line.split()[1] for line in batch.splitlines() if line.startswith("commit ")}
    if commits != {commit}:
        raise SealRefused(f"trial clone holds {len(commits)} commits, not only the pinned one")
    if purged:
        probe = subprocess.run(
            ["git", "cat-file", "--batch-check=%(objectname)"],
            cwd=clone,
            env=_git_env(),
            input="\n".join(purged) + "\n",
            capture_output=True,
            text=True,
        )
        readable = [line for line in probe.stdout.splitlines() if not line.endswith(" missing")]
        if probe.returncode != 0 or readable:
            first = readable[0][:12] if readable else "?"
            raise SealRefused(f"excluded object {first} is still readable")


def _unlock(path: Path) -> None:
    """Give back the owner's read, write and search bits a trial may have taken off a directory."""
    if path.is_symlink() or not path.is_dir():
        return
    try:
        path.chmod(stat.S_IRWXU)
        entries = list(path.iterdir())
    except OSError:
        return
    for entry in entries:
        _unlock(entry)


def remove_tree(path: Path) -> None:
    """Delete path, restoring directory permissions between attempts; refuse when it stays.

    A trial can chmod a directory in its copy, and an I/O error can stop a delete part way, so a
    path still on disk after three attempts raises EnvironmentRefused naming it.
    """
    for _ in range(3):
        if not path.exists() and not path.is_symlink():
            return
        shutil.rmtree(path, ignore_errors=True)
        _unlock(path)
    if path.exists() or path.is_symlink():
        raise EnvironmentRefused(f"could not delete {path}: it is still on disk")


def _new_base(scratch_root: Path | None, min_free_mb: int) -> Path:
    parent = scratch_base(scratch_root)
    check_free_space(parent, min_free_mb)
    base = neutral_dir(parent)
    if git_toplevel(base) is not None:
        remove_tree(base)
        raise SealRefused(f"trial directory {base} is inside a repository")
    return base


def check_copy(clone: SealedClone) -> None:
    """Refuse a trial copy unless it still holds only the pinned commit and no excluded path.

    Run before the trial sees the copy, and again after anything (an overlay) writes into it.
    """
    _check_excluded_absent(clone.path, clone.exclude_paths)
    check_git_dir(clone.path)
    verify_isolation(clone.path, clone.sealed_commit, list(clone.purged))


def _check_excluded_absent(clone: Path, exclude_paths: tuple[str, ...]) -> None:
    for rel in exclude_paths:
        target = clone / rel
        if target.exists() or target.is_symlink():
            raise SealRefused(f"trial copy still holds the excluded path {rel!r}")


def _inodes(root: Path) -> set[tuple[int, int]]:
    found = set()
    for dirpath, _, names in os.walk(root):
        for name in names:
            st = (Path(dirpath) / name).lstat()
            found.add((st.st_dev, st.st_ino))
    return found


def check_git_dir(clone: Path, template: Path | None = None) -> None:
    """Refuse a clone whose git directory could reach anything outside itself.

    It must be a real directory holding no symlink, no `objects/info/alternates`, no `commondir`
    or `gitdir` file and, for a copy, no file that shares an inode with its template's.
    """
    git_dir = clone / ".git"
    if git_dir.is_symlink() or not git_dir.is_dir():
        raise SealRefused(f"{git_dir} is not a plain git directory")
    for rel in ("objects/info/alternates", "commondir", "gitdir"):
        if (git_dir / rel).exists() or (git_dir / rel).is_symlink():
            raise SealRefused(f"{git_dir} holds {rel}, which points outside the clone")
    shared = _inodes(template / ".git") if template is not None else set()
    for dirpath, dirnames, names in os.walk(git_dir):
        for name in [*dirnames, *names]:
            path = Path(dirpath) / name
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise SealRefused(f"{git_dir} holds a symlink: {path.relative_to(git_dir)}")
            if not stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) in shared:
                raise SealRefused(
                    f"{git_dir} shares a file with its template: {path.relative_to(git_dir)}"
                )


def _copy_template(src: Path, dest: Path, paths: tuple[str, ...] = ()) -> None:
    """Give dest its own copy of a sealed template: its `.git`, then the work tree written from it.

    Only the template's git directory is copied (a few files, one pack), never a hard link or an
    alternate, so nothing the trial writes reaches the template. Git then writes the work tree
    from the copied index, which holds the pinned commit less the purged paths. Measured on a
    34,000-file checkout this takes seconds where copying the work tree file by file took minutes.
    """
    check_git_dir(src)
    dest.mkdir()
    try:
        shutil.copytree(src / ".git", dest / ".git", symlinks=False)
    except (OSError, shutil.Error) as exc:
        raise SealRefused(f"copying the sealed template failed: {exc}") from exc
    check_git_dir(dest, template=src)
    if paths:
        _checkout_paths(dest, paths)
        return
    git(dest, "-c", PARALLEL_CHECKOUT, "checkout-index", "--all", "--index", "--quiet",
        env=_local_env())  # fmt: skip


def _checkout_paths(dest: Path, paths: tuple[str, ...]) -> None:
    """Write only `paths` from dest's index and mark every other entry skip-worktree."""
    every = git(dest, "ls-files", "-z", env=_local_env()).split("\0")[:-1]
    wanted: set[str] = set()
    for rel in paths:
        found = git(dest, "--literal-pathspecs", "ls-files", "-z", "--", rel, env=_local_env())
        if not found:
            raise SealRefused(f"workspace.paths entry {rel!r} is not in the pinned commit")
        wanted.update(found.split("\0")[:-1])
    skipped = [name for name in every if name not in wanted]
    if skipped:
        git(dest, "update-index", "--skip-worktree", "-z", "--stdin", env=_local_env(),
            stdin="".join(f"{name}\0" for name in skipped))  # fmt: skip
    git(dest, "-c", PARALLEL_CHECKOUT, "checkout-index", "--index", "--quiet", "-z", "--stdin",
        env=_local_env(), stdin="".join(f"{name}\0" for name in sorted(wanted)))  # fmt: skip


@dataclass(frozen=True)
class SealTemplate:
    """One sealed checkout of source@commit, prepared once per run and copied for each trial."""

    base: Path
    path: Path
    commit: str
    sealed_commit: str
    exclude_paths: tuple[str, ...]
    purged: tuple[str, ...]


class SealStore:
    """A run's sealed templates, one per (source, commit, exclude_paths, scope), and its fixture
    repos.

    Each template is fetched, checked out, purged and verified once; every trial then gets its own
    copy (`trial`), verified again before the trial sees it and deleted after. The templates stay
    readable by the engine until `close`, which deletes them; they live in their own neutral
    directories beside the trial directories, never inside a trial's mounts.
    """

    def __init__(self) -> None:
        self._templates: dict[tuple[str, str, tuple[str, ...], tuple[str, ...]], SealTemplate] = {}
        self._fixtures: dict[Path, tuple[str, str]] = {}
        self._dirs: list[Path] = []

    @property
    def paths(self) -> tuple[Path, ...]:
        """Every directory the store holds: its templates and fixture repositories."""
        return tuple(self._dirs)

    def fixture(self, fixture: Path, scratch_root: Path | None) -> tuple[str, str]:
        """(source, commit) of a fixture tree, committed once per run."""
        key = fixture.resolve()
        if key not in self._fixtures:
            base = neutral_dir(scratch_base(scratch_root))
            self._dirs.append(base)
            src = base / "src"
            self._fixtures[key] = (str(src), fixture_commit(fixture, src))
        return self._fixtures[key]

    def template(
        self,
        source: str,
        commit: str,
        exclude_paths: list[str],
        scratch_root: Path | None,
        min_free_mb: int,
        scope: tuple[str, ...] = (),
    ) -> SealTemplate:
        """The sealed checkout of source@commit. A non-empty `scope` keeps only the file
        contents its entries cover; an empty one keeps the whole tree."""
        if not _FULL_SHA.match(commit):
            raise SealRefused(f"pinned commit {commit!r} is not a full commit id")
        scope = tuple(sorted(set(scope)))
        key = (source, commit, tuple(exclude_paths), scope)
        if key in self._templates:
            return self._templates[key]
        base = _new_base(scratch_root, min_free_mb)
        try:
            clone = base / CLONE_DIR
            clone.mkdir()
            git(clone, "init", "-q", env=_local_env())
            git(clone, "fetch", "-q", "--depth", "1", "--no-tags", "--no-write-fetch-head",
                source, commit)  # fmt: skip
            git(clone, "update-ref", "--no-deref", "HEAD", commit, env=_local_env())
            git(clone, "read-tree", "HEAD", env=_local_env())
            _purge_excluded(clone, exclude_paths)
            if scope:
                _purge_outside(clone, scope)
            check_git_dir(clone)
            sealed, purged = _seal_commit(clone, commit)
            check_git_dir(clone)
            git(clone, "-c", PARALLEL_CHECKOUT, "checkout-index", "--all", "--index", "--quiet",
                env=_local_env())  # fmt: skip
            verify_isolation(clone, sealed, purged)
        except BaseException:
            remove_tree(base)
            raise
        self._dirs.append(base)
        made = SealTemplate(base, clone, commit, sealed, key[2], tuple(purged))
        self._templates[key] = made
        return made

    @contextmanager
    def trial(
        self,
        source: str,
        commit: str,
        exclude_paths: list[str],
        scratch_root: Path | None,
        min_free_mb: int,
        paths: tuple[str, ...] = (),
        keep: tuple[str, ...] = (),
    ) -> Iterator[SealedClone]:
        """Yield the trial's own verified copy of the template; delete it on exit.

        With `paths`, only those are written, and only their contents and those of `keep` (what
        the engine restores before grading) are in the copy's object store.
        """
        scope = (*paths, *keep) if paths else ()
        tmpl = self.template(source, commit, exclude_paths, scratch_root, min_free_mb, scope)
        base = _new_base(scratch_root, min_free_mb)
        try:
            clone = base / CLONE_DIR
            home = base / HOME_DIR
            _copy_template(tmpl.path, clone, paths)
            home.mkdir()
            made = SealedClone(
                base,
                clone,
                home,
                commit,
                tmpl.sealed_commit,
                tmpl.exclude_paths,
                tmpl.purged,
                tmpl.path,
            )
            check_copy(made)
            yield made
        finally:
            remove_tree(base)

    def close(self) -> None:
        """Delete every template and fixture repository; refuse naming any that stays."""
        left = []
        while self._dirs:
            path = self._dirs.pop()
            try:
                remove_tree(path)
            except EnvironmentRefused:
                left.append(str(path))
        self._templates.clear()
        self._fixtures.clear()
        if left:
            raise EnvironmentRefused(f"could not delete the run's sealed templates: {left}")


@contextmanager
def seal_store() -> Iterator[SealStore]:
    """A run-scoped SealStore whose templates are deleted when the block exits, error or not."""
    store = SealStore()
    try:
        yield store
    finally:
        store.close()


@contextmanager
def sealed_clone(
    source: str,
    commit: str,
    exclude_paths: list[str],
    scratch_root: Path | None,
    min_free_mb: int,
) -> Iterator[SealedClone]:
    """Yield one sealed single-commit clone of source@commit; delete it on exit."""
    with (
        seal_store() as store,
        store.trial(source, commit, exclude_paths, scratch_root, min_free_mb) as clone,
    ):
        yield clone


# Restoring protected paths before grading ----------------------------------------------------

_DIR_OPEN = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_MODES = {"100644": 0o644, "100755": 0o755}
_LINK_MODE = "120000"


def _lstat_at(name: str, dir_fd: int) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _open_dir_at(name: str, dir_fd: int) -> int:
    """Open the directory entry `name` with O_NOFOLLOW, verify it with fstat and only then give
    the owner back its read, write and search bits on that descriptor, so a mode change lands
    on the inode that was opened and never on whatever a link at the name points to."""
    try:
        fd = os.open(name, _DIR_OPEN, dir_fd=dir_fd)
    except PermissionError:
        fd = None
    if fd is not None:
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise NotADirectoryError(name)
            if st.st_mode & stat.S_IRWXU != stat.S_IRWXU:
                os.fchmod(fd, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
        except BaseException:
            os.close(fd)
            raise
        return fd
    # No read bit: an O_PATH descriptor needs none, and its /proc link names the opened inode.
    if not hasattr(os, "O_PATH") or not os.path.isdir("/proc/self/fd"):
        raise EnvironmentRefused(
            f"cannot restore the directory {name!r}: it has no read bit, and giving one back "
            "without following a link needs O_PATH and /proc/self/fd, which this platform lacks"
        )
    path_fd = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                      dir_fd=dir_fd)  # fmt: skip
    try:
        st = os.fstat(path_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(name)
        os.chmod(f"/proc/self/fd/{path_fd}", stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
        return os.open(".", _DIR_OPEN, dir_fd=path_fd)
    finally:
        os.close(path_fd)


def _remove_at(name: str, dir_fd: int) -> None:
    """Delete one entry and, for a directory, everything under it, never following a link."""
    st = _lstat_at(name, dir_fd)
    if st is None:
        return
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=dir_fd)
        return
    fd = _open_dir_at(name, dir_fd)
    try:
        for entry in list(os.scandir(fd)):
            _remove_at(entry.name, fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=dir_fd)


def _walk_to_parent(root_fd: int, parts: list[str]) -> int:
    """A descriptor of the directory holding `parts[-1]`, reached one real directory at a time
    from the clone root: a missing component is made, and one that is not a directory (a link,
    a file) is removed and made."""
    fd = os.dup(root_fd)
    try:
        for name in parts[:-1]:
            st = _lstat_at(name, fd)
            if st is not None and not stat.S_ISDIR(st.st_mode):
                os.unlink(name, dir_fd=fd)
                st = None
            if st is None:
                os.mkdir(name, 0o755, dir_fd=fd)
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            child = _open_dir_at(name, fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _clear_absent(root_fd: int, parts: list[str], template: Path) -> list[tuple[str, str]]:
    """Remove whatever the trial left at a protected path the pinned commit does not hold,
    reached one real directory at a time from the clone root. A parent that is not a directory
    (a planted link, say) is replaced with what the pinned commit holds there: a directory, and
    the walk goes on; a file or link, written from the pin, and the walk stops, as it does at a
    parent neither holds. Returns (path, sha256) of a parent written from the pin."""
    fd = os.dup(root_fd)
    try:
        for i, name in enumerate(parts[:-1]):
            st = _lstat_at(name, fd)
            if st is None:
                return []
            if not stat.S_ISDIR(st.st_mode):
                _remove_at(name, fd)
                prefix = "/".join(parts[: i + 1])
                pinned = template / prefix
                if not pinned.exists() and not pinned.is_symlink():
                    return []
                if pinned.is_symlink() or not pinned.is_dir():
                    return _rewrite_pinned(name, fd, template, prefix)
                os.mkdir(name, 0o755, dir_fd=fd)
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            child = _open_dir_at(name, fd)
            os.close(fd)
            fd = child
        _remove_at(parts[-1], fd)
    finally:
        os.close(fd)
    return []


def _rewrite_pinned(name: str, dir_fd: int, template: Path, path: str) -> list[tuple[str, str]]:
    found = [e for e in _pinned_entries(template, [path]) if e[2] == path]
    if not found or (found[0][0] not in _FILE_MODES and found[0][0] != _LINK_MODE):
        return []
    mode, oid, _ = found[0]
    data = _read_blobs(template, [oid])[oid]
    digest = _write_at(name, dir_fd, data, mode)
    if digest != hashlib.sha256(data).hexdigest():
        raise OSError("the restored bytes do not match the pinned commit's")
    return [(path, digest)]


def _write_at(name: str, dir_fd: int, data: bytes, mode: str) -> str:
    """Write one entry fresh, never into what is there (which may be a hard link), and return
    the sha256 of what reads back from the new entry."""
    _remove_at(name, dir_fd)
    if mode == _LINK_MODE:
        os.symlink(os.fsdecode(data), name, dir_fd=dir_fd)
        return hashlib.sha256(os.fsencode(os.readlink(name, dir_fd=dir_fd))).hexdigest()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(name, flags, _FILE_MODES[mode], dir_fd=dir_fd), "wb") as out:
        os.fchmod(out.fileno(), _FILE_MODES[mode])  # the pinned mode, not the umask's
        out.write(data)
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd),
                   "rb") as back:  # fmt: skip
        st = os.fstat(back.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise OSError(f"{name} did not read back as a file of its own")
        return hashlib.sha256(back.read()).hexdigest()


def _object_id(data: bytes, oid: str) -> str:
    algo = hashlib.sha1 if len(oid) == 40 else hashlib.sha256
    return algo(f"blob {len(data)}\0".encode() + data).hexdigest()


def _pinned_entries(template: Path, rels: list[str]) -> list[tuple[str, str, str]]:
    """(mode, object id, path) of every file at or under rels in the template's pinned tree."""
    out = git(template, "--literal-pathspecs", "ls-tree", "-r", "-z", "--full-tree", "HEAD",
              "--", *rels, env=_local_env())  # fmt: skip
    entries = []
    for line in out.split("\0"):
        if line:
            meta, _, path = line.partition("\t")
            mode, _, oid = meta.split()
            entries.append((mode, oid, path))
    return entries


def _read_blobs(template: Path, oids: list[str]) -> dict[str, bytes]:
    """Each blob's bytes from the template's object store, checked against its object id."""
    out = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=template,
        env=_local_env(),
        input="".join(f"{oid}\n" for oid in oids).encode(),
        capture_output=True,
    )
    if out.returncode != 0:
        raise SealRefused(f"git cat-file failed: {out.stderr.decode(errors='replace')[:300]}")
    blobs: dict[str, bytes] = {}
    buf, pos = out.stdout, 0
    for oid in oids:
        end = buf.index(b"\n", pos)
        header = buf[pos:end].decode().split()
        if len(header) != 3 or header[1] != "blob":
            raise SealRefused(f"object {oid[:12]} is not a readable blob in the sealed template")
        size = int(header[2])
        data = buf[end + 1 : end + 1 + size]
        pos = end + 2 + size
        if _object_id(data, oid) != oid:
            raise SealRefused(f"object {oid[:12]} in the sealed template does not match its id")
        blobs[oid] = data
    return blobs


def pinned_paths(clone: SealedClone, rels: list[str]) -> set[str]:
    """Which of rels name a file, or a directory holding one, at the pinned commit."""
    if not rels or clone.template is None:
        return set()
    try:
        found = [path for _, _, path in _pinned_entries(clone.template, rels)]
    except SealRefused:
        return set()
    return {r for r in rels if any(covers(r, path) for path in found)}


def pinned_plan(
    template: Path | None,
    commit: str,
    sealed_commit: str,
    exclude_paths: tuple[str, ...],
    rels: list[str],
    required: list[str],
) -> tuple[list[tuple[str, str, str]], dict[str, bytes]]:
    """What the restore of `rels` writes from the sealed template at `commit`: the pinned
    entries and their checked bytes. Raises IntegrityRefused (exit 2) naming the reason when the
    template is gone, a path in `required` is absent at the commit, an entry is neither a file
    nor a link, or a link's chain reaches a path the restore does not write. The engine runs it
    for every arm's commit before a run's first trial, and again before each restore."""
    try:
        if template is None or not template.is_dir():
            raise SealRefused(f"the sealed template for {commit[:12]} is gone")
        check_git_dir(template)
        head = git(template, "rev-parse", "HEAD", env=_local_env()).strip()
        if head != sealed_commit:
            raise SealRefused(f"the sealed template is at {head[:12]}, not {sealed_commit[:12]}")
        kept = [r for r in rels if not any(covers(x, r) for x in exclude_paths)]
        entries = [
            e
            for e in (_pinned_entries(template, kept) if kept else [])
            if not any(covers(x, e[2]) for x in exclude_paths)
        ]
        for rel in required:
            if not any(covers(rel, path) for _, _, path in entries):
                raise SealRefused(
                    f"{rel!r} is run by a grader and absent at the pinned commit {commit[:12]}"
                )
        for mode, _, path in entries:
            if mode not in _FILE_MODES and mode != _LINK_MODE:
                raise SealRefused(f"{path!r} has mode {mode}, which is not a file or a link")
        blobs = _read_blobs(template, sorted({oid for _, oid, _ in entries}))
        written = {path for _, _, path in entries}
        for mode, oid, path in entries:
            if mode != _LINK_MODE:
                continue
            problem = chain_problem(template, path, rels, written)
            if problem is not None:
                raise SealRefused(
                    f"{path!r} is a symlink at the pinned commit to "
                    f"{os.fsdecode(blobs[oid])!r} that {problem}"
                )
    except SealRefused as exc:
        raise IntegrityRefused(f"cannot restore protected paths before grading: {exc}") from exc
    return entries, blobs


def restore_protected(
    clone: SealedClone, rels: list[str], required: list[str]
) -> list[tuple[str, str]]:
    """Make each protected path in the trial's copy hold exactly what the pinned commit holds
    there, read from the run's sealed template; return (path, sha256) of every file written.

    Run after the trial and every process it started have exited. Whatever the trial left at a
    protected path or any parent of it (a link, an entry of another type, a hard link, files
    added under a protected directory) is removed without being followed and written fresh. A
    path absent at the pinned commit, or under `seal.exclude_paths`, is left absent, reached
    through real directories too. Each file is read back and its digest checked against the
    pinned bytes. Raises IntegrityRefused naming the path when `pinned_plan` refuses or a write
    cannot be done.
    """
    if not rels:
        return []
    template = clone.template
    entries, blobs = pinned_plan(
        template, clone.commit, clone.sealed_commit, clone.exclude_paths, rels, required
    )
    tops = [r for r in rels if not any(o != r and covers(o, r) for o in rels)]
    restored: list[tuple[str, str]] = []
    current = ""
    try:
        root_fd = os.open(clone.path, _DIR_OPEN)
        try:
            for rel in tops:
                current = rel
                parts = rel.split("/")
                if not any(covers(rel, path) for _, _, path in entries):
                    restored += _clear_absent(root_fd, parts, template)
                    continue
                fd = _walk_to_parent(root_fd, parts)
                try:
                    _remove_at(parts[-1], fd)
                finally:
                    os.close(fd)
            for mode, oid, path in entries:
                current = path
                parts = path.split("/")
                fd = _walk_to_parent(root_fd, parts)
                try:
                    digest = _write_at(parts[-1], fd, blobs[oid], mode)
                finally:
                    os.close(fd)
                if digest != hashlib.sha256(blobs[oid]).hexdigest():
                    raise OSError("the restored bytes do not match the pinned commit's")
                restored.append((path, digest))
        finally:
            os.close(root_fd)
    except (OSError, RecursionError, SealRefused) as exc:
        raise IntegrityRefused(f"cannot restore {current!r} before grading: {exc}") from exc
    return restored
