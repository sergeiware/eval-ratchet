# Changelog

## Unreleased

- Changed: a trial's copy of a repository that leaves anything out (`seal.exclude_paths`, or
  with `workspace.paths` everything outside those paths and the protected paths grading restores)
  now holds one root commit of what remains and only its objects. This cuts the object store it
  writes, and `TrialWorkspace.commit` is that commit, not the pinned source commit.
- Fixed: `git status` failed in a trial's copy of a repository with `seal.exclude_paths`.
- Added: a `{ repo, commit }` workspace can list `paths`. Each trial's copy then writes only those
  files or directories to its work tree, which cuts the disk writes of a large repository.
- Fixed: the agent of a `claude-cli` or `claude-plugin` trial could not run any shell command
  on current Claude Code releases. The engine set `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`, which adds a
  sandbox that forbids the engine's shell guard inside it. The guard already hides the same names
  and files, so the engine no longer sets it.
- A `claude-cli` trial in which no shell command could start now refuses the round (exit 2). It
  used to count as a pass or a fail.
- Fixed: the message for a missing extra told you to run `uv tool install 'togi[<extra>]'`, but togi
  is not on PyPI. It now names the GitHub repository.
- Fixed: the README's steps for testing a change ended in a refused comparison when the change was
  a commit. It now uses `--candidate-dimension harness_commit`.
- `SECURITY.md` recommended the `block` sealing tier, which this version refuses. It now says what
  a trial can still reach, and the contract marks `block` as planned.
- The README lists the platform requirements and shows how to set up Claude Code trials.
- Added `scripts/check_isolation.py`, which checks the shell guard against the installed Claude Code
  with a fake local API server. It is a release step, not part of CI.

## 0.4.0 (2026-12-24)

Breaking changes, before 1.0:

- Renamed: the project is now `togi` (`sergeiware/togi`). The distribution, CLI, Python import,
  MCP server, Claude Code plugin and skill, and OTLP service name are `togi`. The config file is
  `togi.toml`, the init template's records directory is `~/.local/state/togi/<project>`, the
  entry-point groups are `togi.runners` and `togi.graders`, the base error is `TogiError`, the
  release files are `togi-<version>-py3-none-any.whl` and `togi-<version>.tar.gz`. Nothing reads
  the old names: rename a repository's `eval-ratchet.toml`, move its records directory and
  reinstall the tool. The record signature domain is unchanged, so records written by earlier
  releases still verify.

## 0.3.0 (2026-12-11)

Breaking changes, before 1.0:

- Renamed: the project is now eval-ratchet. The repository is `sergeiwallace/eval-ratchet`, the
  distribution and the CLI are `eval-ratchet`, and the import is `eval_ratchet`. The config file
  is `eval-ratchet.toml`, the init template's records directory is
  `~/.local/state/eval-ratchet/<project>`, the entry-point groups are `eval_ratchet.runners` and
  `eval_ratchet.graders`, the base error is `EvalRatchetError`, and the MCP server, the plugin
  skill and the OTLP service name are `eval-ratchet`. The release files are `eval_ratchet-<version>-py3-none-any.whl` and
  `eval_ratchet-<version>.tar.gz`. Nothing reads the old names: rename a repository's
  `evalratchet.toml`, move its records directory and reinstall the tool. The record signature
  domain is unchanged, so records written by 0.2.x still verify.

## 0.2.4 (2026-12-10)

Changes:

- Fixed: importing evalratchet on a platform without `os.O_PATH`, such as macOS, raised
  AttributeError; 0.2.2 and 0.2.3 could not start there. On such a platform the engine resolves a
  protected link chain from read-only directory descriptors, which keep the directory and
  no-follow checks, and a chain through a directory with no read bit is refused with exit 2
  naming it. Restoring a protected directory with no read bit, which needs `O_PATH` and
  `/proc/self/fd`, is refused with exit 2 naming the directory instead of crashing. Linux
  behaviour is unchanged. A new `macos` CI job installs the package, runs `--version`, `init` and
  `validate` in an empty directory and the tests that need no sandbox; the release workflow does
  not wait on it.

## 0.2.3 (2026-12-10)

Breaking changes, before 1.0:

- Fixed: a `{ fixture }` workspace was graded with no restore, so an agent trial could rewrite
  the check script a `command` grader runs and pass with it. Before any grader reads a fixture
  workspace, the engine now restores every path a `command` grader's argv names that the fixture
  holds, from the fixture as committed from the case directory, with the same no-follow restore
  clones use, and records each restored file in `restored_paths`. An argv path the case
  directory holds, beside `case.toml` or in the fixture, that the fixture's sealed template
  does not hold (`seal.exclude_paths` removed it) refuses the run with exit 2. A grader's argv
  that names a fixture file the trial is meant to change now grades the fixture's copy of it.
  For a `{ fixture }` case, each file a check script reads must be named in the grader's argv
  or kept inside the script, because a fixture file argv does not name is graded as the trial
  left it.
- Changed: a `command` grader's argv word that reaches a path through a `..` after a directory,
  such as `dir/../check.sh`, refuses the run with exit 2 before its first trial, in clone and
  fixture workspaces alike. 0.2.2 accepted it and restored `check.sh`, while the grader's shell
  resolved the word through `dir`, which the trial could replace with a link. Write the direct
  path. The text after the first `=` of an option word, such as `--file=check.sh`, now counts as
  an argv path under the same rules.

Changes:

- Added `evalratchet run --draft` (and `draft` on the MCP `run_suite` tool), which runs cases
  admission has not admitted. A draft makes the case-shape checks `admit` makes and runs under the
  same seal, sandbox, reach check and ledger as a scored run, with no negative control. Its
  SuiteRun and every RoundRecord carry `draft = true`, covered by each record's digest and
  signature. `compare` refuses a draft run in either arm with exit 2 and writes nothing, `latest`
  never selects one, `verify --rerun`, `mark-useful`, `review-revert` and `calibrate --run` refuse
  it with exit 2, and `rounds` does not count it. A run without `--draft` still refuses an
  unadmitted case.
- Added advisory suites: `advisory = true` on a `[[suites]]` entry allows cases with no blocking
  grader. A trial's outcome there counts every grader result, admission included, and its runs
  and records carry `advisory = true`. `compare` returns the new verdict `advisory` (exit 0,
  never promotable) with no confirmation, ablation, negative control or state change, also when
  the config key or a SuiteRun flag was cleared later. Config load refuses an advisory suite that
  is blocking, has a negative control or is another suite's negative control, and `verify
  --rerun` and `mark-useful` refuse an advisory comparison. Outside an advisory suite a case
  with no blocking deterministic grader is still refused.
- The contract and the template cases now say that a placeholder task-validity reviewer is a
  false admission; the template cases' reviewer is one, so re-admit them with a real reviewer.
- Fixed: a Python shim named in both a command case's argv and its `requires` was named twice in
  the refusal. Each shim now appears once, keyed on its resolved path, under the first name that
  found it.

## 0.2.2 (2026-12-09)

Breaking changes, before 1.0:

- Fixed: a `command` or `inspect` trial whose `python3` (or other executable named like a Python
  interpreter) is a shell shim, a script that picks the real interpreter at run time, ended as a
  bare failure with no reason, because the sandbox mounted only the shim's directory. Before the
  first trial of a round or an admission, an `argv[0]`, `requires` or inspect `executable` that
  resolves to such a script now refuses with exit 2, naming the resolved path, its shebang line
  and the fixes. The shim is never run or followed. With `[runners.command] ro_paths` set, a shim
  only logs a `sandbox.python_shim` warning, since those mounts can hold what it starts.
- Changed: a name counts as a Python interpreter's only when it is `python`, `python3`,
  `python3.N`, `python3.Nt`, `pypy`, `pypy3` or `pypy3.N`. The `python3*` and `pypy*` patterns
  also matched tools such as `python3-config`, which would have been refused as shims and could
  bring an interpreter prefix into a trial.
- Graders now read a trusted copy of the protected paths. After a trial's processes exit and
  before any grader that reads the clone runs, the engine restores every `[integrity]
  protected_paths` entry in a trial's clone of the config's repository from the run's sealed
  template at the pinned commit, so a trial that rewrites, deletes or links away its check script
  still gets the pinned script's verdict. The restore never follows a link the trial planted and
  never writes outside the clone. A gone template, or a script a `command` grader runs that is
  absent at the pinned commit, refuses the trial with exit 2. Each grader result records the
  restored files in `restored_paths` (`{path, sha256}`) and, for a `command` grader, the files
  its argv names that no protected path covers in `unprotected_paths`, a hint drawn from argv
  only. `protected_paths` is the author's list of everything a grader depends on, so a file a
  check script sources or imports must be listed. `exit_code` graders and `{ fixture }`
  workspaces are graded as before.
- Config load refuses (exit 2) a `protected_paths` entry holding a glob character
  (`*`, `?`, `[`), one that is the repository root, and a symlink at or under a protected path
  whose chain, resolved hop by hop, passes through or ends at a path no protected path inside the
  repository covers. Before a run's first trial the engine checks the same at every arm's pinned
  commit and refuses with exit 2.

Changes:

- Fixed: an absolute `argv[0]` outside the system directories was not mounted in a `command`
  trial, so it could not start. It is now mounted like a bare name found on `PATH`.

## 0.2.1 (2026-12-09)

Breaking changes, before 1.0:

- Model judges now set `judge_id` in the comparability key, so a round graded by a model judge
  does not compare with one recorded before 0.2.1. A JudgeCalibration requires `run_ids`, so a
  calibration stored by 0.2.0 does not load; only `calibrate --run` stores one now.
- An unknown model family counts as the case author's: in admission's task-validity reviewer
  check and in the fix gate, a reviewer or verifier of an unknown family is no longer independent.
- The reach check refuses a trial whose mounts can read a run's sealed template.
- A venv that holds evalratchet itself (or any other protected path) is no longer mounted whole
  in a trial; an interpreter from it runs from its base installation, without the venv's
  packages.

Changes:

- Fixed: a `command` trial whose executable is an interpreter installed outside the system
  directories (uv-managed, python-build-standalone, pyenv-style or a venv over one, and every
  `uvx` run) started without its standard library. For an executable named like a Python
  interpreter, the trial sandbox now mounts the installation above its `bin` directory when that
  is an interpreter prefix: `lib/python3.N/os.py` is a regular file, or a regular UTF-8
  `pyvenv.cfg` names one absolute `home`. A venv also gets the base prefix its interpreter really
  comes from. A prefix holding the user's home or any protected path is never mounted whole. Every
  other executable and `bin` directory, such as `~/.local/bin`, is still mounted alone, so no
  trial sees more of the host than that interpreter's own installation. The `inspect` runner
  follows the same rule.
- Model judges (contract section 13, additive): the `llm` grader and `[judges.models.<name>]`;
  judge ids (`judge-<16 hex>` over the prompt text, model id and grading parameters), recorded on
  every judge result and as the comparability key's `judge_id`; the blind, both-orders pairwise
  protocol with an advisory indeterminate on disagreement and no retry; `same_family` and
  `item_sha256` on GraderResult. Each judge call is reserved with `Ledger.reserve_call`, and a
  trial's own reservation now settles before its graders run.
- Calibration (additive): the JSONL label set, `evalratchet calibrate` with TPR, TNR, Gwet's AC1,
  confusion counts, the false-revert rate and proposed floors, JudgeCalibration records in
  `calibrations/`, and `evalratchet review-revert`. `[judges]` gains `confidence`, `label_set`,
  `models` and `policy`; a non-empty `policy_ref` must name a decision and come with
  `[judges.policy]`, and a judge blocks only when its calibration on the current label set meets
  that policy. New MCP tools `judge`, `calibrate` and `review_revert`; Python API `judge_id`,
  `load_label_set`, `calibrate_judge` and `review_revert`. Judge prompt files and the label set
  are protected eval assets.
- Only `calibrate --run` stores a calibration: each run is verified first, the JudgeCalibration
  gains `run_ids`, `writer_id` and `signature`, and a calibration that names no run or does not
  verify never lets a judge block. `--verdicts` prints the report and stores nothing; the payload
  gains `source`.
- A judge policy blocks only once approved: `[judges] policy_authorities`, the JudgePolicyApproval
  record in `policies/<policy_sha256>.json` bound to the exact `policy_ref`, confidence and
  floors, `evalratchet approve-judge-policy --by ID`, the MCP tool `approve_judge_policy` and the
  API `approve_policy`.
- Judge ids also cover the effective invocation: the command argv, the SHA-256 of the files it
  names, `max_input_tokens` and the `pass_env` names. A pairwise `reference` must be a regular
  file inside the case directory.
- `[families] aliases` and the shipped family table: every same-family check (model judges, agent
  task-validity reviewers, agent fix verifiers) compares canonical family ids, and an unknown
  family never counts as another (meaning change).
- A run fetches each pinned commit once into a sealed template and gives every trial its own
  verified copy of it, instead of a fresh sealed clone per trial. Each copy is checked again
  before its trial starts and deleted after it; the templates are deleted when the run ends, on
  error too, and every trial's reach check refuses a mount that exposes one. Admission's trials
  share one template the same way.
- A bubblewrap namespace probe that does not finish (a heavily loaded host) now refuses the
  round as a host refusal (exit 2) instead of failing with an internal error. The namespace probe
  and the reach probe run in their own process group, and a timeout stops the whole group, so no
  child of a hung probe outlives it; the namespace probe's bwrap also carries `--die-with-parent`.
- Fixture commits and the sealed clone's init and checkout no longer read the user's global git
  config, so the host's hooks and init template never run in or land in a trial clone.

## 0.2.0 (2026-12-09)

Breaking changes, before 1.0:

- Records written before signing no longer verify: `verify` refuses a RoundRecord with no
  signature or writer identity.
- The `command` and `inspect` runners run inside the bubblewrap trial sandbox, so every host that
  runs them needs `bwrap` able to create a user namespace.
- Comparisons written before the confirmation-plan change do not load: `arms_key`,
  `confirmation_plan`, `confirmation_attempts` and `reduction` are required.
- `requires-python` is now `>=3.11.5`, so the lock no longer resolves the vulnerable soupsieve 2.x
  through beautifulsoup4 on older 3.11 patch releases.

Compare engine:

- `compare` and `compare_runs` (previously not implemented): the comparability refusal naming each
  difference, `latest` baseline selection, hold-for-confirmation, `compare --confirm` launching
  the alternating confirmation run, Clopper-Pearson confirmation, waivers that validate only for a
  listed human, `require_promotable`, and the ComparisonRefusal record. SuiteRun gains `purpose`,
  `comparison_id`, `negative_control_run_id`, `ablation_clause` and `control_of`; Comparison gains
  `comparison_id`, `split`, `compared_at`, `refusals`, `waiver_problems`, `negative_control`,
  `ablation` and the useful-round fields; each case entry gains `status` and `confirmation`
  (additive).
- Negative-control suites (`[[suites]] negative_control`), leave-one-out ablation
  (`[ablation] clauses`), grader anchor sets (`[anchors] dir`) feeding `anchor_set_version`, and
  the `claude-plugin` runner's no-plugin arm recorded as its own run (additive).
- `report --compare ID --format markdown`, `rounds`, `mark-useful`, the MCP `rounds` tool and the
  API `useful_rounds` and `mark_useful` (additive).

Loop-4 integrity:

- Signed records: the store signs every RoundRecord with an Ed25519 key under
  `<records_dir>/keys/` and sets `writer_id`; `verify` refuses a missing or bad signature, a
  missing writer identity and an unknown writer. Records written before signing no longer verify
  (meaning change of `signature`, previously always null). New core dependency `cryptography`.
- The pre-trial reach check: every trial's sandbox is probed for write access to the protected
  paths and read access to the record store and other sealed cases, and the round aborts before
  grading on any hit. The `command` and `inspect` runners now run their process in the bubblewrap
  trial sandbox, so they need bwrap too (meaning change); `[runners.command] ro_paths` and
  `[integrity] protected_paths` are new; `TrialWorkspace` gains `protected` (additive).
- Loop-4 fix controls: `evalratchet fix brief|check|verdict|reach|gate`, the `VerifierVerdict`
  record under `verdicts/`, `DETERRENCE_SENTENCE`, and the MCP tools `fix_brief`,
  `check_fix_diff`, `record_fix_verdict`, `check_agent_reach` and `fix_gate`. `fix reach
  --agent-id` records a `ReachResult` under `reach/`, and `fix gate` holds (exit 3) until the
  author's launch, named by `fix gate --launch-sha256`, has a passing one against the current
  protected paths. A verdict counts only for the author id and family it was recorded for.
  Runner plugins must set `reach_checked = True` (meaning change: a plugin without it is
  refused). Grader and runner protection covers the plugin's whole top-level package, a fix may
  not repoint a symlinked asset, and `fix check` lists assets outside the repository in
  `outside_repo`. A command trial whose `rw_paths` hold a hard link to a protected file is refused.
- `evalratchet verify --rerun COMPARISON_ID` (`rerun_comparison`, the MCP `verify` tool's
  `rerun`): both arms of a stored comparison run again from their pinned commits and decide
  afresh; SuiteRun `purpose` gains `rerun` (additive).
- `evalratchet trace` and the MCP tool `read_trace` (extra `traces`, detect-secrets): a
  transcript as allowlisted fields and hashes, with any span a scanner flags dropped; values
  kept through `--allow` also pass fixed long-token and URL-password patterns (additive).

Stopping rule and vocabulary:

- Vocabulary blinding matches whole tokens and simple inflections instead of substrings, so
  `latest` no longer counts as `test` and `evaluation` no longer counts as `eval` (meaning
  change of `[admission].vocabulary`).
- Preregistered confirmation: Comparison gains `confirmation_plan` and `confirmation_attempts`;
  `[compare] max_confirmation_attempts` (default 1) caps `compare --confirm` attempts, every
  launched attempt counts, and an attempt past the cap exits 2. `confidence` is now the
  family-wise confidence per case over every allowed attempt, each one-sided bound tested at
  `1 - (1 - confidence) / (2m)` (meaning change: at one attempt a bound is now at 0.975 for
  `confidence = 0.95`). A case is cleared only once every allowed attempt completed.
- The confirmation plan, its attempts, the ablation runs and the reduction belong to the arms
  key (Comparison and ConfirmationPlan `arms_key`, SuiteRun `arms_key`), not to the run ids: a
  rerun of either arm on the same value meets the same plan and cap, and every planned case
  stays suspected until it settles. The plan lives in `plans/<arms_key>.json` and lists
  `regression_case_ids` and `improvement_case_ids`. `compare --confirm` past the cap exits 2
  before the negative control runs, with no file written.
- Provisional keep: verdict `keep-provisional` (exit 3, never promotable) while any ablation
  clause has no result, and for a keep whose ablation found a dead clause until `[ablation]
  reduced` keeps against the same baseline and negative control. The reduced candidate is pinned
  in `reductions/<arms_key>.json` when it first runs; a later different value, or one equal to
  the candidate, is refused. A reduced candidate that confirms a regression sets the dead
  clauses' `refuted_by`. Comparison gains `reduction`, SuiteRun gains `reduction_of`.
- Comparison `arms_key`, `confirmation_plan`, `confirmation_attempts` and `reduction` are
  required: a comparison an older evalratchet wrote is refused, not loaded (breaking, before
  1.0). AblationEntry gains the required `refuted_by`.
- A negative control's comparison is no longer ablated.

Releases:

- A tag `vX.Y.Z` runs the `ci` gate on the tagged commit, builds the sdist and wheel, smoke-tests
  the wheel and publishes a GitHub Release with both files and this file's section as its notes.
  Nothing is published to PyPI yet; install a release from its tag with uv (see the README).

## 0.1.0 (2026-12-09)

- Contract version 1: config schema, case format, runner and grader protocols, records and CLI
  exit codes ([docs/contracts.md](docs/contracts.md)).
- Vocabulary blinding at admission (`[admission].vocabulary`, case `vocabulary_exempt`) and
  neutral trial directory names (additive).
- Benchmark fields: RoundRecord `wall_seconds` and `admission`, `cost_usd` null for runners that
  do not spend; SuiteRun `solved_cases`, `cost_per_solved_case_usd`,
  `wall_seconds_per_solved_case` (additive). Reserved names for negative controls and ablation.
- Budget ledger (`evalratchet.budget`, `ledgers/<round_id>.json`): per-trial reservation of the cap
  plus one declared overshoot, settlement to actual cost, overshoot and unresolved usage fail the
  round, judge-call reservations, `[budget.pricing]`, `limit_source` must be `decision:<ref>`, and
  `[[suites]] blocking` refusing uncapped spending runners. A paid round with no hard limit or no
  decision source now refuses (meaning change of `limit_source`, previously any non-empty text).
- Runners `claude-cli` and `claude-plugin` with the score-tier agent sandbox (`evalratchet.sandbox`)
  and the case `[plugin]` table (additive). `TrialResult.cost_usd` may be null and carries
  `refusal`; `RunnerIdentity` gains `call_max_input_tokens`, `call_max_output_tokens`,
  `overshoot_calls` and `plugin_arm` (additive).
- `evalratchet mcp` (extra `mcp`, MCP Python SDK 2.x): the tools `list_suites`, `validate`,
  `run_suite`, `report`, `compare` (not implemented) and `verify`, each returning the CLI's
  `--json` payload; the CLI and the tools share `evalratchet.commands` (additive).
- OTLP/HTTP span export when `[telemetry] otlp_endpoint` is set (extra `otel`): one
  `telemetry.export_failed` warning on a failed export, and a configured endpoint without the
  extra now refuses (exit 2) instead of warning (meaning change).
- The `inspect` runner (extra `inspect`) and the case `[inspect]` table; `RunnerIdentity`
  gains `batch_trials`, `TrialSpec` gains `trials`, and the engine reserves a batch runner's whole
  launch before it starts (additive).
- A Claude Code plugin in `plugins/claude-code/` with the `evalratchet` skill, the MCP server
  registration and one plugin eval case.
