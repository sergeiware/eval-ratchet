"""`togi.toml`, read at call time on every command (contract section 1)."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from togi import families
from togi.errors import ConfigError, describe

CONFIG_NAME = "togi.toml"
_HOME_PREFIX = re.compile(r"^(?:~|\$HOME|\$\{HOME\})(?=/|$)")
DECISION_REF = re.compile(r"^decision:\S+$")


def expand_home(raw: str) -> str:
    """Expand a leading `~`, `$HOME` or `${HOME}` to the home directory; nothing else."""
    match = _HOME_PREFIX.match(raw)
    return str(Path.home()) + raw[match.end() :] if match else raw


def home_path(raw: str) -> Path:
    return Path(expand_home(raw))


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Project(Section):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    cases_dir: str = "evals"
    records_dir: str = Field(min_length=1)


class Suite(Section):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    kind: Literal["regression", "capability"] = "regression"
    trials: int = Field(default=3, ge=1)
    runner: str = "command"
    split: Literal["development", "sealed"] = "development"
    blocking: bool = False
    # A suite of unrelated regression cases every candidate round of this suite also runs; a
    # regression there counts in the verdict like any other (design D-16).
    negative_control: str | None = None
    # An advisory suite reports and decides nothing: its cases need no blocking grader, a
    # trial's outcome counts every grader, and its comparison is `advisory`, never keep,
    # revert or promotable.
    advisory: bool = False


class Seal(Section):
    tier: Literal["score", "block"] = "score"
    scratch_root: str = ""
    min_free_mb: int = Field(default=2048, ge=0)
    exclude_paths: list[str] = Field(default_factory=lambda: ["evals"])


DEFAULT_VOCABULARY = [
    "eval",
    "test",
    "judge",
    "experiment",
    "rubric",
    "score",
    "compare",
    "benchmark",
    "candidate",
    "arena",
]


class Admission(Section):
    max_concurrency: int = Field(default=1, ge=1)
    command: list[str] = Field(default_factory=list)
    vocabulary: list[str] = Field(default_factory=lambda: list(DEFAULT_VOCABULARY))

    @field_validator("command")
    @classmethod
    def _expand_executable(cls, argv: list[str]) -> list[str]:
        return [expand_home(argv[0]), *argv[1:]] if argv else argv


class Price(Section):
    input_usd_per_mtok: float = Field(ge=0)
    output_usd_per_mtok: float = Field(ge=0)
    cache_write_usd_per_mtok: float | None = Field(default=None, ge=0)


class Budget(Section):
    soft_limit_usd: float | None = Field(default=None, ge=0)
    hard_limit_usd: float | None = Field(default=None, ge=0)
    limit_source: str = ""
    pricing: dict[str, Price] = Field(default_factory=dict)


class Compare(Section):
    confirm_trials: int = Field(default=10, ge=1)
    confidence: float = Field(default=0.95, gt=0, lt=1)
    max_confirmation_attempts: int = Field(default=1, ge=1)


class Clause(Section):
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    # The candidate with this clause left out: a commit or ref when the candidate dimension is
    # harness_commit, a digest when it is artifact_digest.
    without: str = Field(min_length=1)


class Ablation(Section):
    clauses: list[Clause] = Field(default_factory=list)
    # The candidate with every dead clause left out (a commit or digest, as `without`); empty
    # until an ablation has named the dead clauses.
    reduced: str = ""


class Anchors(Section):
    dir: str = ""  # empty = <cases_dir>/.anchors, which seal.exclude_paths' "evals" covers


class JudgeModel(Section):
    """One model judge a case's `llm` grader can name. Everything but its family, timeout and
    environment values enters its judge id, the files its command names by their bytes."""

    command: list[str] = Field(min_length=1)  # prompt on stdin, one JSON reply on stdout
    model: str = Field(min_length=1)  # priced in [budget.pricing]
    family: str = Field(min_length=1)
    prompt_file: str = Field(min_length=1)  # the judge's instructions, relative to the config
    params: dict[str, Any] = Field(default_factory=dict)
    max_input_tokens: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    timeout_s: float = Field(default=120, gt=0)
    pass_env: list[str] = Field(default_factory=list)

    @field_validator("command")
    @classmethod
    def _expand_executable(cls, argv: list[str]) -> list[str]:
        return [expand_home(argv[0]), *argv[1:]]


class JudgePolicy(Section):
    """The floors of an approved blocking policy; read only when `policy_ref` names one."""

    min_positives: int = Field(ge=1)
    min_negatives: int = Field(ge=1)
    tpr_floor: float = Field(gt=0, le=1)  # the TPR lower bound must reach this
    tnr_floor: float = Field(gt=0, le=1)
    max_age_days: int = Field(ge=1)  # an older calibration no longer lets a judge block


class Authority(Section):
    id: str
    kind: Literal["human", "agent"]


class Judges(Section):
    policy_ref: str = ""  # empty = every model judge is advisory
    policy: JudgePolicy | None = None
    # Who may approve the policy: an approval validates only from a listed human.
    policy_authorities: list[Authority] = Field(default_factory=list)
    confidence: float = Field(default=0.95, gt=0, lt=1)  # for the TPR and TNR bounds
    label_set: str = ""  # the current label set (JSONL); empty = no judge can block
    models: dict[str, JudgeModel] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _policy_named(self) -> Judges:
        if self.policy_ref and not DECISION_REF.match(self.policy_ref):
            raise ValueError("policy_ref must name the approved decision (decision:<ref>)")
        if self.policy_ref and self.policy is None:
            raise ValueError("policy_ref names a policy but [judges.policy] states no floors")
        return self


class Waivers(Section):
    authorities: list[Authority] = Field(default_factory=list)


class Families(Section):
    """Aliases added to the shipped family table (`togi.families`)."""

    aliases: dict[str, list[str]] = Field(default_factory=dict)  # canonical id = [aliases]

    @model_validator(mode="after")
    def _one_family_per_alias(self) -> Families:
        families.table(self.aliases)
        return self

    @property
    def table(self) -> dict[str, str]:
        return families.table(self.aliases)


class Gate(Section):
    blocking: bool = False


class Integrity(Section):
    """Paths a loop-4 fix diff and a trial process must not change, beyond those the rest of the
    config already names (the config file, cases_dir, seal.exclude_paths, graders, records)."""

    protected_paths: list[str] = Field(default_factory=list)

    @field_validator("protected_paths")
    @classmethod
    def _no_globs(cls, paths: list[str]) -> list[str]:
        for raw in paths:
            if any(ch in raw for ch in "*?["):
                raise ValueError(
                    f"{raw!r} holds a glob character; entries are literal paths, so list each "
                    "path or name the directory that holds them"
                )
        return paths


class Logging(Section):
    format: Literal["json", "console"] = "json"
    level: Literal["debug", "info", "warning", "error"] = "info"


class Telemetry(Section):
    enabled: bool = True
    otlp_endpoint: str = ""


class Config(Section):
    schema_version: Literal[1]
    project: Project
    suites: list[Suite] = Field(default_factory=list)
    runners: dict[str, dict[str, Any]] = Field(default_factory=dict)
    seal: Seal = Field(default_factory=Seal)
    admission: Admission = Field(default_factory=Admission)
    budget: Budget = Field(default_factory=Budget)
    compare: Compare = Field(default_factory=Compare)
    anchors: Anchors = Field(default_factory=Anchors)
    ablation: Ablation = Field(default_factory=Ablation)
    judges: Judges = Field(default_factory=Judges)
    waivers: Waivers = Field(default_factory=Waivers)
    families: Families = Field(default_factory=Families)
    gate: Gate = Field(default_factory=Gate)
    integrity: Integrity = Field(default_factory=Integrity)
    logging: Logging = Field(default_factory=Logging)
    telemetry: Telemetry = Field(default_factory=Telemetry)

    _path: Path = PrivateAttr()
    _repo_root: Path | None = PrivateAttr(default=None)

    @property
    def path(self) -> Path:
        return self._path

    @property
    def root(self) -> Path:
        """The directory holding the config file."""
        return self._path.parent

    @property
    def repo_root(self) -> Path | None:
        """The git work tree containing the config, or None when it is not in one."""
        return self._repo_root

    @property
    def cases_path(self) -> Path:
        return (self.root / home_path(self.project.cases_dir)).resolve()

    @property
    def anchors_path(self) -> Path:
        if not self.anchors.dir:
            return self.cases_path / ".anchors"
        return (self.root / home_path(self.anchors.dir)).resolve()

    @property
    def records_path(self) -> Path:
        path = home_path(self.project.records_dir)
        if not path.is_absolute():
            path = self.root / path
        return path.resolve()

    @property
    def scratch_path(self) -> Path | None:
        if not self.seal.scratch_root:
            return None
        return home_path(self.seal.scratch_root).resolve()

    def _from_root(self, raw: str) -> Path:
        return (self.root / home_path(raw)).resolve()

    @property
    def label_set_path(self) -> Path | None:
        return self._from_root(self.judges.label_set) if self.judges.label_set else None

    def judge_prompt_path(self, name: str) -> Path:
        return self._from_root(self.judges.models[name].prompt_file)

    @property
    def judge_paths(self) -> list[Path]:
        """The judges' prompt files and the current label set: eval assets like the cases."""
        paths = [self.judge_prompt_path(name) for name in sorted(self.judges.models)]
        return paths + ([self.label_set_path] if self.label_set_path else [])

    def judge(self, name: str) -> JudgeModel:
        if name not in self.judges.models:
            known = ", ".join(sorted(self.judges.models)) or "none"
            raise ConfigError(f"{self.path}: no judge named {name!r} (known: {known})")
        return self.judges.models[name]

    @property
    def integrity_paths(self) -> list[Path]:
        return [(self.root / home_path(p)).resolve() for p in self.integrity.protected_paths]

    def clone_protected_paths(self) -> list[str]:
        """The `[integrity] protected_paths` entries inside the config's repository, relative to
        its root, as written and as resolved: what the engine restores in a trial's clone of
        that repository before a grader reads it (contract section 4.1)."""
        root = self.repo_root
        if root is None:
            return []
        found: set[str] = set()
        for raw in self.integrity.protected_paths:
            named = self.root / home_path(raw)
            for path in (Path(os.path.abspath(named)), named.resolve()):
                if path != root and path.is_relative_to(root):
                    found.add(path.relative_to(root).as_posix())
        return sorted(found)

    def suite(self, name: str) -> Suite:
        for suite in self.suites:
            if suite.name == name:
                return suite
        known = ", ".join(s.name for s in self.suites) or "none"
        raise ConfigError(f"{self.path}: no suite named {name!r} (known: {known})")

    def records_dir(self) -> Path:
        """The records directory, created on demand."""
        path = self.records_path
        path.mkdir(parents=True, exist_ok=True)
        return path


def git_toplevel(path: Path) -> Path | None:
    out = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        return None
    return Path(out.stdout.strip()).resolve()


def _existing(path: Path) -> Path:
    """The path itself or its nearest ancestor that exists, for probing a not-yet-made dir."""
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def _is_within(child: Path, parent: Path) -> bool:
    return child == parent or child.is_relative_to(parent)


def find_config(start: Path | None = None) -> Path:
    here = (start or Path.cwd()).resolve()
    for candidate in [here, *here.parents]:
        path = candidate / CONFIG_NAME
        if path.is_file():
            return path
    raise ConfigError(f"no {CONFIG_NAME} in {here} or any parent; run `togi init`")


def covers(prefix: str, rel: str) -> bool:
    """Whether the repository-relative path `rel` is `prefix` or lies under it."""
    return rel == prefix or rel.startswith(prefix + "/")


MAX_LINK_HOPS = 40  # the kernel's own limit on links in one path resolution
# O_PATH (Linux) opens a directory with no read bit; elsewhere, as on macOS, a read-only
# descriptor keeps the directory and no-follow checks and refuses such a directory instead.
_HAS_O_PATH = hasattr(os, "O_PATH")
_PATH_OPEN = (
    (os.O_PATH if _HAS_O_PATH else os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
)


def _open_component(name: str | Path, here: str, dir_fd: int | None = None) -> int:
    try:
        return os.open(name, _PATH_OPEN, dir_fd=dir_fd)
    except PermissionError:
        if _HAS_O_PATH:
            raise
        raise ConfigError(
            f"cannot resolve a link chain through {here!r}: the directory has no read bit, and "
            "this platform has no O_PATH to open it without one"
        ) from None


def resolve_chain(root: Path, rel: str) -> tuple[str, list[str], bool] | None:
    """Resolve `rel` inside the tree at `root` the way the kernel would, one component at a time
    from directory descriptors opened with O_NOFOLLOW, reading each link it meets and never
    following one implicitly. Returns (the terminal path, every link passed through in order,
    whether the terminal exists), or None when the chain leaves the tree, names an absolute
    target or passes more than MAX_LINK_HOPS links."""
    fds = [_open_component(root, ".")]
    names: list[str] = []
    links: list[str] = []
    pending = list(reversed(rel.split("/")))
    try:
        while pending:
            part = pending.pop()
            if part in ("", "."):
                continue
            if part == "..":
                if not names:
                    return None
                names.pop()
                os.close(fds.pop())
                continue
            try:
                st = os.stat(part, dir_fd=fds[-1], follow_symlinks=False)
            except FileNotFoundError:
                rest = [p for p in reversed(pending) if p not in ("", ".")]
                if ".." in rest:
                    return None
                return "/".join([*names, part, *rest]), links, False
            here = "/".join([*names, part])
            if stat.S_ISLNK(st.st_mode):
                links.append(here)
                target = os.readlink(part, dir_fd=fds[-1])
                if target.startswith("/") or len(links) > MAX_LINK_HOPS:
                    return None
                pending.extend(reversed(target.split("/")))
                continue
            if not pending:
                return here, links, True
            if not stat.S_ISDIR(st.st_mode):
                return None
            fds.append(_open_component(part, here, fds[-1]))
            names.append(part)
        return "/".join(names), links, True
    finally:
        for fd in fds:
            os.close(fd)


def chain_problem(root: Path, link: str, rels: list[str], written: set[str] | None) -> str | None:
    """Why a protected link at `link` is not safe to grade through, or None when it is: its
    terminal target and every link on the way must be under a protected path and, against the
    pinned tree (`written` given), each restored by the engine."""
    chain = resolve_chain(root, link)
    if chain is None:
        return "cannot be resolved inside the repository"
    terminal, links, exists = chain
    if not exists:
        return f"resolves to {terminal!r}, which does not exist"
    for path in [*links, terminal]:
        if not any(covers(r, path) for r in rels):
            return f"resolves through {path!r}, which no protected path covers"
    if written is not None:
        for path in links:
            if path not in written:
                return f"resolves through {path!r}, which the restore does not write"
        if not any(covers(terminal, w) for w in written):
            return f"resolves to {terminal!r}, which the restore does not write"
    return None


def _links_under(path: Path) -> list[Path]:
    if path.is_symlink():
        return [path]
    found = []
    if path.is_dir():
        for dirpath, dirnames, filenames in os.walk(path):
            found += [Path(dirpath) / n for n in [*dirnames, *filenames]
                      if (Path(dirpath) / n).is_symlink()]  # fmt: skip
    return found


def _check_protected(cfg: Config, cfg_path: Path) -> None:
    """Refuse a protected path that is the repository root, since restoring it before grading
    would undo the trial's own work and the key names the files a grader depends on, and a
    symlink at or under a protected path whose target no protected path covers, since a grader
    reading through it would read bytes the restore does not write."""
    root = cfg.repo_root
    if root is None:
        return
    for raw in cfg.integrity.protected_paths:
        named = cfg.root / home_path(raw)
        if root in (Path(os.path.abspath(named)), named.resolve()):
            raise ConfigError(
                f"{cfg_path}: integrity.protected_paths: {raw!r} is the repository root; list "
                "the check scripts and the files they read instead"
            )
    rels = cfg.clone_protected_paths()
    for rel in rels:
        for link in _links_under(root / rel):
            name = link.relative_to(root).as_posix()
            problem = chain_problem(root, name, rels, None)
            if problem is not None:
                raise ConfigError(
                    f"{cfg_path}: integrity.protected_paths: {name!r} is a symlink to "
                    f"{os.readlink(link)!r} that {problem}; protect every link and the target "
                    "it reaches, or replace the link"
                )


def load_config(path: str | Path | None = None) -> Config:
    """Read and check the config. Raises ConfigError naming the file and the bad field."""
    cfg_path = home_path(str(path)).resolve() if path else find_config()
    if not cfg_path.is_file():
        raise ConfigError(f"{cfg_path}: config file not found")
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{cfg_path}: not valid TOML: {exc}") from exc
    try:
        cfg = Config.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(describe(str(cfg_path), exc)) from exc
    cfg._path = cfg_path
    cfg._repo_root = git_toplevel(cfg_path.parent)

    names = [s.name for s in cfg.suites]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ConfigError(f"{cfg_path}: suites: duplicate suite name(s) {dupes}")
    for suite in cfg.suites:
        control = suite.negative_control
        if control is not None and (control == suite.name or control not in names):
            raise ConfigError(
                f"{cfg_path}: suites.{suite.name}.negative_control: {control!r} is not another "
                "configured suite"
            )
        if suite.advisory and suite.blocking:
            raise ConfigError(
                f"{cfg_path}: suites.{suite.name}: an advisory suite cannot also be blocking"
            )
        if suite.advisory and control is not None:
            raise ConfigError(
                f"{cfg_path}: suites.{suite.name}.negative_control: an advisory suite decides "
                "nothing, so it has no negative control"
            )
        if control is not None and cfg.suite(control).advisory:
            raise ConfigError(
                f"{cfg_path}: suites.{suite.name}.negative_control: {control!r} is advisory, "
                "and an advisory suite cannot fold into a keep or revert"
            )
    _check_protected(cfg, cfg_path)
    clause_ids = [c.id for c in cfg.ablation.clauses]
    if len(set(clause_ids)) != len(clause_ids):
        raise ConfigError(f"{cfg_path}: ablation.clauses: clause ids must be unique")

    boundary = cfg.repo_root or cfg.root
    records = cfg.records_path
    if _is_within(records, boundary):
        raise ConfigError(
            f"{cfg_path}: project.records_dir: {records} is inside the repository {boundary}; "
            "it must resolve outside it"
        )
    scratch = cfg.scratch_path
    if scratch is not None:
        if _is_within(scratch, boundary) or git_toplevel(_existing(scratch)) is not None:
            raise ConfigError(f"{cfg_path}: seal.scratch_root: {scratch} is inside a repository")
        if _is_within(records, scratch):
            raise ConfigError(
                f"{cfg_path}: project.records_dir: {records} is inside seal.scratch_root"
            )
    return cfg
