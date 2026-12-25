# togi contracts

This file specifies the four interfaces other code builds against: the config schema, the case
format, the runner and grader protocols, the result records and the CLI. Each carries a
`schema_version`. A change that removes or renames a field, or changes a meaning, bumps it and is
listed in `CHANGELOG.md`. Adding an optional field does not.

Contract version: `1`.

## 1. Config: `togi.toml`

One TOML file at the consuming repository's root (or passed with `--config`). It is read at call
time on every command, never cached across commands. Unknown keys are an error. Every path
setting (`records_dir`, `cases_dir`, `seal.scratch_root`, the first word of `admission.command`,
the runners' `executable`, `credential_paths`, `ro_paths` and `model_cost_config`, and
`judges.label_set` with each judge's `prompt_file` and first `command` word) expands a leading
`~`, `$HOME` or `${HOME}`; no other variable is expanded.

```toml
schema_version = 1

[project]
name = "example"                       # required; used in run ids and telemetry
cases_dir = "evals"                    # suites live in <cases_dir>/<suite>/<case>/case.toml
records_dir = "~/.local/state/togi/example"
                                       # runner-owned store; must resolve OUTSIDE the repository
                                       # and outside every trial workspace

[[suites]]
name = "example"
kind = "regression"                    # regression | capability
trials = 3                             # k per case for a development round
runner = "command"                     # default runner for cases that name none
split = "development"                  # development | sealed
blocking = false                       # a blocking suite refuses any spending runner that
                                       # has no per-trial cost cap
advisory = false                       # true: the suite reports and decides nothing; its cases
                                       # need no blocking grader (section 2.2)
# negative_control = "<suite>"         # optional: another configured suite that runs beside
                                       # every candidate round on the same candidate value
                                       # (section 5.1)

[runners.command]                      # per-runner settings; keys are runner-defined
timeout_s = 120
ro_paths = []                          # extra read-only mounts in the trial sandbox (11.2)
rw_paths = []                          # extra read-write mounts; may not cover a protected path

[runners.claude-cli]                   # section 3.1; claude-plugin takes the same keys
model = "claude-sonnet-x"              # recorded in the comparability key; priced below
effort = "medium"                      # optional; passed as --effort
max_turns = 20
per_trial_cap_usd = 0.50
max_input_tokens_per_call = 30000      # declared per-call maxima: the worst case the ledger
max_output_tokens_per_call = 4000      # reserves beyond the cap

[seal]
tier = "score"                         # the only tier available now (see section 6)
scratch_root = ""                      # empty = the system temp dir; never inside a repository
min_free_mb = 2048
exclude_paths = ["evals"]              # removed from every trial clone

[admission]
max_concurrency = 1
command = []                           # optional argv run before each trial launch:
                                       # exit 0 = admit, exit 2 = hold (run one at a time and
                                       # re-check), anything else = refuse the trial
vocabulary = ["eval", "test", "judge", "experiment", "rubric", "score", "compare", "benchmark",
              "candidate", "arena"]       # words admission refuses in trial-visible case material

[budget]
soft_limit_usd = 5.0
hard_limit_usd = 10.0
limit_source = "decision:docs/plans/example.md#D-8"
                                       # required when any runner can spend: hard_limit_usd and
                                       # a decision:<ref> source, or the round is refused

[budget.pricing."claude-sonnet-x"]     # one table per model a spending runner names; a model
input_usd_per_mtok = 3.0               # with no price is refused before any launch
output_usd_per_mtok = 15.0
cache_write_usd_per_mtok = 3.75        # optional; the worst-case input rate is the higher one

[compare]
confirm_trials = 10                    # trials per arm in each confirmation attempt
confidence = 0.95                      # family-wise, per case, over every allowed attempt
max_confirmation_attempts = 1          # `compare --confirm` attempts a held comparison may use

[anchors]
dir = ""                               # empty = <cases_dir>/.anchors; <dir>/<grader type>/<id>.toml

[ablation]
clauses = []                           # [{id = "...", without = "<commit or digest>"}]: the
                                       # candidate with that clause left out; two or more turn on
                                       # the leave-one-out ablation after a keep
reduced = ""                           # the candidate with every dead clause left out (a commit
                                       # or digest), pinned when its run first starts; empty =
                                       # none yet, so a keep with a dead clause stays
                                       # keep-provisional

[judges]
policy_ref = ""                        # empty = every model judge is advisory; otherwise
                                       # "decision:<ref>" naming the approved blocking policy,
                                       # which [judges.policy] states (section 13.4)
policy_authorities = []                # [{id = "...", kind = "human"}]: who may approve it;
                                       # empty = no approval validates, so no judge blocks
confidence = 0.95                      # the one-sided TPR and TNR bounds calibration reports
label_set = ""                         # the current label set (section 13.1); empty = none,
                                       # so no judge can block

[judges.models.reviewer]               # one table per judge an `llm` grader names (13.2)
command = ["judge-wrapper", "--model", "claude-sonnet-x"]
                                       # prompt on stdin, one JSON reply on stdout; the
                                       # argv and the bytes of the files it names enter the id
model = "claude-sonnet-x"              # priced in [budget.pricing]; enters the judge id
family = "claude"                      # compared with the case author's family
prompt_file = "evals/judges/reviewer.md"  # the instructions; enters the judge id
params = { temperature = 0 }           # grading parameters; enter the judge id
max_input_tokens = 8000                # a longer prompt (in bytes) is not sent; enters the id
max_output_tokens = 300                # enters the judge id
timeout_s = 120
pass_env = []                          # environment names the judge command receives; the
                                       # names enter the id, the values never

# [judges.policy]                      # required once policy_ref is set; every key required
# min_positives = 30                   # human-failed units scored
# min_negatives = 30                   # human-passed units scored
# tpr_floor = 0.8                      # the TPR lower bound must reach this
# tnr_floor = 0.8
# max_age_days = 90                    # an older calibration is revoked

[waivers]
authorities = []                       # [{id = "...", kind = "human"}]; empty = no waiver validates
                                       # and no round can be marked useful

[families]
aliases = {}                           # { <canonical id> = ["<alias>", ...] }, added to the
                                       # shipped table; an alias naming two families is refused

[gate]
blocking = false                       # the consumer's context-file gate; advisory while false

[integrity]
protected_paths = []                   # extra paths no fix diff or trial may change (11.1)

[logging]
format = "json"                        # json | console
level = "info"

[telemetry]
enabled = true                         # spans are created; they go nowhere without an exporter
otlp_endpoint = ""                     # empty = no export; set to send OTLP over HTTP (extra
                                       # otel); a base URL gets the /v1/traces path
```

## 2. Case: `case.toml`

A case is a directory `<cases_dir>/<suite>/<case_id>/` holding `case.toml` and any fixture files.

```toml
schema_version = 1
case_id = "hook-refuses-hidden-missing-haystack"
summary = "The probe guard refuses ls of a missing path with stderr discarded"
kind = "regression"                    # capability | regression; defaults to the suite's
runner = "command"                     # optional; defaults to the suite's runner
origin = { type = "lesson", ref = "probe-haystack-guard, 2026-10-05" }
                                       # type: bug | lesson | held | escape
author = { id = "someone", kind = "agent", family = "claude" }

prompt = "..."                         # or prompt_file = "prompt.md"
workspace = { fixture = "fixture" }    # a directory beside case.toml, copied into a git repo
                                       # or: workspace = { repo = "<url or path>", commit = "<sha>" }
                                       # repo form only: paths = ["scripts"] writes just these, and the
                                       # copy holds no other file content but what grading restores
grants = ["bash"]                      # tool grants for agent runners; recorded in the key
vocabulary_exempt = []                 # optional; [admission].vocabulary words allowed here

[[graders]]
type = "exit_code"                     # exit_code | command | file_exists | regex | llm, or
                                       # the name of an installed grader plugin
spec = { equals = 2 }
blocking = true

[[graders]]
type = "regex"
spec = { target = "stderr", pattern = "BLOCKED" }
blocking = true

[validation]                           # written by `togi admit`, never by hand; a
                                       # placeholder reviewer is a false admission (2.1)
reference_passes = true
null_fails = true
adversarial_solutions = [{ id = "always-exit-0", expected_failure = "exit_code", observed_failure = "exit_code" }]
task_validity_review = { reviewer = "r", reviewer_kind = "agent", reviewer_family = "codex", rubric_version = "1", no_unstated_requirements = true, reviewed_at = "2026-12-09T00:00:00Z" }
validated_at = "2026-12-09T00:00:00Z"
```

A case directory may also hold `reference/` (the reference solution), `null/` and
`adversarial/<id>/`, which admission applies to the workspace in turn.

### 2.1 Admission and draft runs

`run` refuses (exit 2, `not admitted`) a case whose `[validation]` table is missing or records a
failed check. The table is evidence only when `admit` wrote it after a real review: a reviewer
recorded to get past the refusal, such as a placeholder id no one answers for, is a false
admission. Every scored round of the case then rests on a task-validity review that never
happened, and nothing in the engine can tell. The template cases `init` writes carry such a
placeholder, marked in a comment above their table; re-admit them with a real reviewer before
trusting a round on them.

To try a case before it is reviewed, run it as a draft: `togi run --suite NAME --draft`.
A draft run skips the admission check, the solutions and the review. It still makes the
case-shape checks `admit` makes (a known runner and graders, valid grader specs, the workspace
form, and a blocking deterministic grader outside an advisory suite), so a case `admit` would
refuse for its shape is refused as a draft too (exit 2); the vocabulary check is left to
`admit`. Everything else is a scored run's: the seal, the sandbox, the reach check, the
budget ledger, the trusted-copy restore and the records. A draft candidate runs no negative
control. Its SuiteRun and every RoundRecord carry `draft = true`, inside each record's
`record_sha256` and signature, so clearing the flag breaks `verify`. The run prints that it is a
draft (`run --json` adds `draft_notice`, and `report` marks it).

Nothing a draft writes is compared, promoted or accepted:

- `compare` refuses a draft run in either arm (exit 2, `is a draft run`) and writes nothing, no
  ComparisonRefusal included; `latest` never selects a draft baseline.
- `verify --rerun` refuses a comparison that names a draft run (exit 2) before any trial.
- `mark-useful` and `review-revert` refuse it (exit 2, `is not a round: it names draft run(s)`).
- `rounds` skips it: such a comparison is not a round and is not counted.
- `calibrate --run` refuses a draft run (exit 2) before it scores anything.
- The fix gate reads verdicts on a fix diff and reach results, never a run or a comparison, so a
  draft cannot reach it; `require_promotable` only sees comparisons, which a draft never gets.

A run is draft when its SuiteRun or any of its records says so, read from the raw files, so a
SuiteRun with the flag removed still refuses through its records. `verify RUN_ID` checks a
draft's chain like any other.

### 2.2 Advisory suites

A suite with `advisory = true` reports and decides nothing. Its cases may have no blocking
grader, which `validate` and `admit` refuse in any other suite (`needs at least one blocking
deterministic grader`): a scored suite with no blocking grader cannot decide anything, so the
default stays a blocking-grader suite. In an advisory suite a trial's outcome counts every
grader result, blocking or not, except a pairwise judge's ordered observations (section 13.2):
`pass` when every one passed, `fail` when any failed or was indeterminate. Admission uses the
same rule, so the reference must pass every grader and the null must fail one. Its SuiteRuns
and RoundRecords carry `advisory = true`, signed like `draft`.

`compare` on an advisory pair returns verdict `advisory`, exit 0, `promotable = false`, with the
four case lists as they stand (a regression stays `suspected`). It writes no confirmation plan,
launches nothing under `--confirm`, runs no ablation and leaves the candidate `complete`, so it is
never a kept baseline. A pair is advisory when the config marks the candidate's suite advisory,
or either SuiteRun, or any record of either run: clearing the config key or a SuiteRun flag
does not turn an advisory round into a keep or a revert. `verify --rerun` refuses an advisory
comparison (exit 2), `rounds` does not count it, and `mark-useful` refuses it. Config load
refuses (exit 2) an advisory suite that is also `blocking`, one with a `negative_control`, and a
suite whose `negative_control` names an advisory suite; a control run that compares as advisory
at compare time refuses the round.

Each `adversarial/<id>/` holds an `expected.toml` with one key, `expected_failure`, naming the
grader type that must fail. `null/` may hold one too; without it any blocking failure counts. A
null case with no `null/` directory runs the unmodified workspace. `expected.toml` is never copied
into the trial clone.

Vocabulary blinding: `togi admit` refuses (exit 2, naming the word and where it was found)
when a word from `[admission].vocabulary` not listed in `vocabulary_exempt` appears,
case-insensitively and as a whole token, in material a trial can see: the prompt or `prompt_file`
text, the `[command]` argv and `stdin_file` content, the fixture's file paths and contents, the
trial's branch name, its working-directory path and its environment variable names. Text is
NFKC normalized, then splits into tokens at every character that is not a Unicode letter or digit
(so at spaces, punctuation, `_`, `-`, `.` and `/`), at a lower-to-upper case change
(`TestRunner`), before the last capital of a capital run followed by a lower-case letter
(`HTTPTest`), and between letters and digits; `testé` is one token. A token matches a word when it
equals the word or a regular inflection of it: `s` (`es` after `s`, `x`, `z`, `ch` or `sh`), `ed`,
`ing`, `er` and `ers`; after a final `e`, `d`, `r`, `rs` and `ing` with the `e` dropped
(`scoring`); and a doubled final consonant after a single vowel before `ed`, `ing` and `er`
(`stopped`). So `test` matches `tests`, `tested`, `run_tests`, `TestRunner`, `testing` and
`my-test.py`, and not `latest`, `contest`, `attestation`, `testé`, `testd` or `testr`; `eval`
matches `evals` but not `evaluation`, which a vocabulary lists itself if it
should count. A word of several tokens (`red-team`) matches those tokens in a row. The contents
of a `{repo, commit}` or `@self` clone are the system under test and are not checked. The engine
names trial directories `<scratch_root>/w-<8 hex>` and leaves the clone on a detached HEAD, so its
own name never reaches a trial.

A case may carry an optional `[command]` table, read by the `command` runner:

```toml
[command]
argv = ["bash", ".claude/hooks/some-guard.sh"]   # required when the table is present
stdin_file = "payload.json"            # optional; relative to the case directory, fed to stdin
cwd = "."                              # optional; relative to the clone root (the default)
env = ["SOME_NAME"]                    # optional; environment variable NAMES passed through
requires = ["jq"]                      # optional; executables the trial's PATH must hold
```

Before a trial starts the runner resolves each `requires` name on the trial's `PATH`. A missing
one is a host refusal (`TrialResult.refusal` set, the round refused with exit 2), never a failing
trial: a guard that fails open without its tool would otherwise read as a regression on a host
that only lacks the tool.

Every other environment variable is withheld except `PATH`, `LANG` and `HOME`, which is set to a
fresh temporary directory. Without the table the runner runs `prompt` with `bash -c`. The process
runs in the trial sandbox (section 11.2), so it sees only the clone, its `HOME`, the system
directories, the directories holding `argv[0]` (a bare name resolved on `PATH`, or an absolute
path) and the `requires` executables (and the interpreter installations they belong to, section
11.2), `[runners.command] ro_paths` read-only and `rw_paths` read-write. A case that runs Python
through a shell (`bash -c "python3 ..."`) lists `python3` in `requires`: only `argv[0]` and
`requires` are resolved, so that brings the interpreter under the shim check and the
interpreter-prefix mount of section 11.2.

A case for the `claude-plugin` runner carries a `[plugin]` table (section 3.1):

```toml
[plugin]
path = "."                             # the plugin root inside the clone (default ".")
graders = [{ name = "token", type = "regex", pattern = "TOKEN-1" }]
                                       # vendor graders, written verbatim into its case file;
                                       # llm and baseline graders are refused
```

A case for the `inspect` runner carries an `[inspect]` table (section 3.3):

```toml
[inspect]
task = "task.py@echo"                  # "<file>.py[@task]" beside case.toml, or a registry name
                                       # such as "inspect_evals/gsm8k"
task_args = { target = "..." }         # optional; passed with --task-config
sample_id = "s1"                       # optional; the task must resolve to exactly one sample
```

The task file stays in the case directory and is never copied into the trial clone. The case's
`prompt` is not used by this runner; the task's dataset holds the input.

`workspace` may also be `{ repo = "@self", commit = "@candidate" }`. `@self` is the repository
containing `togi.toml`; `@candidate` is the commit passed with `togi run --commit
<sha>` (default: `HEAD` of that repository). The resolved SHA is recorded in the comparability key
as `harness_commit`, so `--commit` is the natural `candidate_dimension` for comparing two commits
of the same repository. The trial still gets a fresh single-commit clone of that SHA with
`seal.exclude_paths` removed.

## 3. Runner protocol

A runner executes one trial of one case inside a sealed workspace the engine prepared. It is a
class registered under the entry-point group `togi.runners`:

```toml
[project.entry-points."togi.runners"]
command = "togi.runners.command:CommandRunner"
```

```python
class Runner(Protocol):
    name: str  # the config key and entry-point name
    reach_checked: bool  # True: every trial goes through sandbox.wrap

    def __init__(self, settings: dict) -> None: ...  # its [runners.<name>] table

    def identity(self) -> RunnerIdentity:
        """Side-effect free. Returns the fields that enter the comparability key:
        agent_model, effort, runner_version, resource_limits, and whether it can spend money
        (spends: bool) plus its per-trial cap in USD when it can."""

    def run_trial(self, case: EvalCase, workspace: TrialWorkspace, trial: TrialSpec) -> TrialResult:
        """Run one trial. Must not write outside workspace.path and workspace.artifacts_dir.
        Must not read records_dir, the sealed store, or any path not in workspace."""
```

`TrialWorkspace`: `path` (the sealed clone), `artifacts_dir` (runner-owned, outside the clone, for
transcripts and output), `env` (the enumerated environment names allowed into the trial),
`commit` (the commit the clone's `HEAD` is at, section 6), `home` (a fresh directory beside the clone that the runner uses as
the trial's `HOME`), `case_dir` (the case directory, for runner-side reads such as
`command.stdin_file`; the trial process never receives this path).

The runner's name and `runner_version` enter the comparability key as
`resource_limits.runner = "<name>@<version>"`, next to the runner's own limits.

`TrialSpec`: `run_id`, `case_id`, `trial` (1-based), `seed`, `order_index`, `trials` (the run's
trial count for this case).

A runner that runs every trial of a case in one launch sets `RunnerIdentity.batch_trials` and
implements `holds_result(trial) -> bool`, true when an earlier launch already produced that
trial's result. The engine still calls `run_trial` once per trial, in its shuffled order. For a
spending batch runner it reserves every trial of the case before a launch (any trial whose result
the runner does not hold), and each later trial settles the reservation made then.

`TrialResult`: `exit_state` (`completed | timeout | error`), `exit_code` (int or null),
`stdout_path`, `stderr_path`, `transcript_path` (null for runners without one), `tool_calls`
(ordered list of tool names, empty when unknown), `cost_usd` (float, 0 for runners that do not
spend, null when a spending runner could not read what it spent), `usage` (dict,
runner-defined), `refusal` (null, or a short reason when the host rather than the case stopped
the trial, such as an expired credential), `started_at`, `ended_at`. Paths point into
`artifacts_dir`; content is never inlined.

A spending runner's `RunnerIdentity` also declares `call_max_input_tokens`,
`call_max_output_tokens` and `overshoot_calls`: the number of model calls that can run past its
cap, each at most those token counts. `plugin_arm` (`with | without | null`) is copied into every
RoundRecord and, when every runner in the suite agrees, the SuiteRun.

### 3.1 The Claude Code runners

`claude-cli` runs one headless `claude -p` session per trial: `--output-format stream-json
--verbose`, `--model`, `--max-turns`, the trial cap as `--max-budget-usd`, the case `grants` as
`--tools` and `--allowedTools`, `--effort` when set, and the prompt on stdin. The stream is the
transcript (`transcript.jsonl`); the final `result` event's text is `stdout.txt`, its
`total_cost_usd` the trial cost. `overshoot_calls` is 1, because Claude Code stops after the call
that crosses its cap.

`claude-plugin` runs `claude plugin eval` once per trial on the plugin at the case's `[plugin]`
`path`, from a one-case suite the runner writes beside it: the case prompt, the runner's
`max_turns` and `timeout_s`, the grants as `allowed_tools`, and `[plugin].graders` verbatim. It
passes `--runs 1`, the runner's `ablation` (`with-without` by default, or `none`), the trial cap
as `--max-cost-usd`, `--model`, `--trust-plugin`, `--allow-tools <grants>` and always
`--no-publish`, and reads the vendor's `--json` file. The graded arm is `with`: `exit_code` is 0
when its run passed and 1 when it failed (the vendor's exit status is `usage.process_exit_code`),
and `stdout.txt` summarises both arms. Cost is the result's top-level `costUsd`. The vendor checks
its ceiling before each run launches, so `overshoot_calls` is `max_turns` (one run in flight).
Paid vendor graders (`llm`, `baseline`) are refused at case load because the ledger does not
budget them.

Both take these `[runners.<name>]` keys: `executable` (default `claude`), `model`, `effort`,
`max_turns`, `per_trial_cap_usd`, `max_input_tokens_per_call`, `max_output_tokens_per_call`
(also set as `CLAUDE_CODE_MAX_OUTPUT_TOKENS`), `timeout_s` (default 600), `pass_env` (names copied
from the engine's environment), `set_env` (literal, non-secret values), `credential_env` (names
the agent process gets and its shell never sees), `credential_paths` (files or directories
mounted read-only for the agent process, under the trial `HOME` when they sit under the engine's
`HOME`, and hidden from its shell), `ro_paths` (extra read-only mounts), `settings` (merged into
the trial's user `settings.json`) and `credential_error_patterns` (text that marks a run error as
a credential failure; a match refuses the round with exit 2 instead of failing the trial).

### 3.2 Budget ledger

Every trial of a spending runner reserves `per_trial_cap_usd + overshoot_calls x` the worst-case
price of one call (`max_input_tokens_per_call` at the higher of the input and cache-write rates
plus `max_output_tokens_per_call` at the output rate, from `[budget.pricing]`) before it launches.
The ledger is `ledgers/<round_id>.json`, a BudgetLedger changed only under an exclusive file lock.
The committed spend is every settled entry's actual cost plus every unresolved reservation. A
reservation that would take it past `hard_limit_usd`, or a model with no price, is recorded as
`refused` and refuses the round (exit 2). When usage arrives the reservation becomes the actual
cost; a charge above the reservation is recorded as `overshoot`, disables every later reservation
and fails the round (exit 2, SuiteRun `invalid`), and a cost the runner could not read leaves the
reservation counted and fails the round too. A call the engine makes itself (a judge) reserves
its worst-case price through `Ledger.reserve_call`, which also refuses while any earlier usage is
unresolved. Crossing `soft_limit_usd` logs a `budget.soft_limit` warning. Admission trials use
their own ledger, `admit-<case_id>-<UTC stamp>-<8 hex>`.

### 3.3 The Inspect AI runner

`inspect` (extra `inspect`) runs the case's `[inspect].task` with `inspect eval`, `--epochs` equal
to the run's trials, `--log-format json` into the launching trial's artifacts, `--display none`
and `--no-fail-on-error`, in that trial's sealed clone with `HOME` set to its trial home. It is a
batch runner: the first trial of a case to run launches, and each sample epoch `e` becomes the
TrialResult of trial `e`, read from the log with `inspect_ai.log.read_eval_log`. A trial's
`exit_code` is 0 when every score of its sample epoch converts to 1.0 with Inspect's
`value_to_float` (`C`, `True`, `1`) and 1 otherwise; the case's graders then judge it like any
other (an `exit_code` grader with `equals = 0` is the usual one). A sample error or a launch that
writes no log is `exit_state = error`. `stdout.txt` holds the epoch's scores, `sample.json` (the
transcript) the sample as Inspect logged it. Every epoch shares the launch's `process_id`, so the
report labels the case correlated.

Settings (`[runners.inspect]`): `model` (required, an Inspect model name such as
`mockllm/model`), `executable` (default: this Python with `-m inspect_ai`), `timeout_s` (default
1800, for the whole launch), `per_trial_cap_usd` (passed as `--cost-limit`, which Inspect applies
per sample epoch), `max_input_tokens_per_call`, `max_output_tokens_per_call` (also passed as
`--max-tokens`), `model_cost_config` (passed as `--model-cost-config`), `pass_env` and `set_env`.
Any model outside `mockllm/` is treated as spending, so it needs `[budget]` pricing and limits;
a sample whose cost Inspect could not compute leaves its reservation unresolved and fails the
round. The Inspect process runs in the trial sandbox (section 11.2): the clone, the trial `HOME`
and an output directory beside them read-write (the log is copied into the artifacts after the
launch), and the Python installation, the executable's directory, the task file and
`model_cost_config` read-only. The task's own Inspect sandbox isolates its tools inside that.

## 4. Grader protocol

Registered under `togi.graders`:

```python
class Grader(Protocol):
    type: str
    deterministic: bool  # False for model judges

    def grade(
        self, case: EvalCase, spec: dict, result: TrialResult, workspace: TrialWorkspace
    ) -> GraderResult: ...
```

`GraderResult`: `type`, `passed` (bool, or null for indeterminate), `blocking` (the case's flag
AND the grader's authority: a non-deterministic grader is never blocking until a calibration under
`judges.policy_ref` allows it, section 13.4), `deterministic` (the grader's kind, stamped by the
engine; false for a model judge even when it blocks; this, not `blocking`, decides AD-5
promotability), `detail` (short string, no transcript content), and for judges `judge_id`,
`judge_family`, `pair_id`, `presentation_order` (1 or 2 on an ordered observation, null on the
result that counts), `same_family` (true when the judge's family is the case author's by the
family table of section 11, or either is unknown) and
`item_sha256` (the digest a label names the judged item by), and `restored_paths` and
`unprotected_paths` (section 4.1). `schema_version` stays 1: both lists default to empty, so a
record written before them still loads and verifies.

The `llm` grader is the engine's model judge (section 13.2). Its plugin entry point validates the
spec; called outside the engine, which budgets its calls, it returns an advisory indeterminate.

A trial's outcome is `pass` when every blocking grader passed, `fail` when any blocking grader
failed, and `error` when the runner did not complete. In an advisory suite every grader result
but a pairwise judge's ordered observations counts in place of the blocking ones (section 2.2).

### 4.1 Where a check script lives

The `command` grader, `spec = { argv = [...], expect_exit = 0, timeout_s = 60 }`, runs `argv`
after the trial with the trial's clone as its working directory, so a relative path in `argv`
resolves inside the arm's own commit. The case set is not in that clone (it lies outside the
repository or `seal.exclude_paths` removes it), and `argv` has no form that names the case
directory, so a script kept beside `case.toml` cannot be the grader for a `{ repo, commit }` or
`@self` workspace. A `{ fixture }` workspace is copied from the case directory, so a script
inside the fixture is already the same for both arms; keep it there, not beside `case.toml`.

For a `@self` workspace the check script must be the same file at both arms' commits. Land it on
the baseline before the first round, as a bootstrap commit of its own, and list it in
`[integrity] protected_paths` so a fix diff cannot change it. A baseline that predates the
script grades 0 of N, and its first comparison then measures adding the script rather than the
change under test.

The trial can write its clone, so the engine grades from a trusted copy. After the trial and
every process it started have exited (each runner launches the trial through the sandbox, whose
PID namespace ends with it), and before any grader that reads the clone runs, the engine
restores every `[integrity] protected_paths` entry inside the config's repository (as written
and as resolved) in that clone from the run's sealed template at the arm's pinned commit, never
from the trial's own `.git`.

`protected_paths` is the author's declared dependency closure for every grader that reads the
clone: list each check script and every file it sources, imports or reads, or name the
directory that holds them. The engine restores only what is listed. Entries are literal paths:
one holding `*`, `?` or `[` refuses the config (exit 2), and so does one that is the repository
root, whose restore would undo the trial's own work. A symlink at or under a protected path is
resolved hop by hop the way the kernel would, from directory descriptors opened without
following links, so `checks/run -> safe/../evil` goes wherever `checks/safe` really points.
Its terminal target and every link on the way must be under a protected path, and at the
pinned commit each must also be one the restore writes and digests. Config load checks the
working tree and refuses (exit 2) naming the link and the hop. Before a run's first trial the
engine checks the pinned protected tree of every arm's commit, a round's negative control
included, and refuses the same way, so no grader of any arm has read a clone first; the
restore checks it again before each grading.

- Each path is reached one real directory at a time from the clone root, never through a link.
  Each directory is opened with O_NOFOLLOW and checked with fstat before anything else, and a
  mode the trial took off it is given back on that descriptor, never by name.
  A protected path, or a parent directory of it, that the trial replaced with a symlink, an
  entry of another type or a hard link is removed without being followed and written fresh, so
  no write lands outside the clone or in a file linked to it.
- A deleted protected file is recreated. A protected directory ends with exactly the pinned
  commit's files: rewritten ones are restored and added ones removed. Each file gets its pinned
  mode (0644 or 0755) whatever the engine's umask.
- A path absent at the pinned commit, or under `seal.exclude_paths`, is left absent. It is
  reached through real directories too: a parent that is not a directory is replaced with what
  the pinned commit holds there, or removed, and whatever is at the path is removed.
- Every written file is read back and its sha256 checked against the pinned blob, whose git
  object id is checked too.

Each result of a grader that reads the clone lists what was restored in `restored_paths`
(`{path, sha256}`; for a link, the sha256 of its link text), so `verify --rerun` re-derives the
same digests from the same commit. A grader declares `reads_clone = False` when it does not read
the clone (`exit_code` does); a plugin that does not say is taken to read it. A case whose
graders do not read the clone is graded with no restore.

An argv path word is a relative word that is not an option, or the text after the first `=` of
an option word (`--file=check.sh` names `check.sh`), and that does not start by climbing out with
`..`. A word that reaches its path through a `..` after a directory, such as `dir/../check.sh`,
refuses the run (exit 2) before its first trial, for every workspace kind: the grader's shell
resolves it through `dir`, which the trial can replace with a link. Write the direct path.

A gone template, a path absent at the commit that a `command` grader's argv names under a
protected path, a pinned symlink whose target the restore does not write, a pinned entry that is
neither a file nor a link (a submodule), or a write that cannot be done safely refuses the trial
(exit 2, the reason naming the path, no RoundRecord written), and no grader runs.

`unprotected_paths` is a best-effort hint drawn from argv only. A `command` grader's argv word
that names a file at the pinned commit not under any protected path is recorded there and does
not refuse the trial:
argv words cannot be told from paths reliably, and a suite may grade with repository code the
change under test is meant to edit. A file the script sources or imports, or a path inside a
shell string, never appears there; the engine does not infer a script's dependencies, so the
author lists them in `protected_paths`. Read a pass with an entry there as one the trial could
have reached.

A `{ fixture }` workspace is covered too, with no `protected_paths` entry. Its trusted source is
the case directory: the engine commits the fixture tree into a sealed template once a run, and
the case set lies outside every trial mount (the reach check refuses a trial that can read it).
Before any grader reads the workspace, the engine restores, with the same restore and the same
rules as above, every path a `command` grader's argv names (the same argv words) that the
fixture holds, a directory with all its files, and lists each restored file in
`restored_paths`. A file the trial rewrote, deleted or replaced with a link is put back, and no
write follows a link the trial planted. An argv word naming a path the case directory holds,
in the fixture or beside `case.toml`, that the fixture's template does not hold refuses the run
(exit 2) before its first trial, and the restore refuses the trial the same way, because the
grader would read whatever the trial left at that path. That covers a script kept beside
`case.toml` and a fixture file `seal.exclude_paths` removes. An argv word the case directory
does not hold at all, a command name or a file the trial writes such as `out/report.txt`, is
left as the trial left it. So a grader's argv must not name a fixture file the trial is meant to
change: the restore would grade the fixture's copy. Name a check script instead, and have it
run the trial's files. For a `{ fixture }` case, each file a check script reads must be named in
the grader's argv or kept inside the script, because a fixture file argv does not name is
graded as the trial left it. `unprotected_paths` stays empty for a fixture.

## 5. Records

Every record is a pydantic model with a committed JSON Schema at
`src/togi/schemas/<record>.json`. Field lists follow the eval-driven loop design's Data
Model section exactly; the engine adds `schema_version` to each.

- `EvalCase`: section 2.
- `SuiteRun`: `run_id`, `suite`, `arm` (`baseline | candidate`), `plugin_arm` (`with | without |
  null`), `split`, `candidate_dimension`, `case_set_sha256`, `trial_count`, `case_ids[]` (the
  cases the run was launched over, fixed at run start), `member_record_ids[]`,
  `normalized_key_sha256`, `state` (`running | complete | kept | reverted | invalid`),
  `started_at`, `ended_at`, `solved_cases` (cases whose every trial passed),
  `cost_per_solved_case_usd` and `wall_seconds_per_solved_case` (both null when `solved_cases` is
  0 or a cost is unknown), `purpose` (`round | confirmation | ablation | rerun`), `comparison_id`
  (the comparison a confirmation, ablation or re-run serves, or the one that kept or reverted a round),
  `negative_control_run_id` (the control suite's run beside a candidate round), `ablation_clause`,
  `confirmation_attempt` (shared by both arms of one `--confirm` launch; only a pair from one
  attempt confirms), `control_of` (on a no-plugin arm: the `with` run it was launched beside),
  `arms_key` (on a confirmation or ablation run: the arms key it serves), `reduction_of` (on a
  reduced candidate: the arms key whose dead clauses it leaves out), `draft` (section 2.1) and
  `advisory` (section 2.2), both false by default.
- `RoundRecord` (one per case trial): `record_id`, `run_id`, `arm`, `plugin_arm`, `case_id`,
  `trial`, `invocation_id`, `writer_id`, `author_family`, `seal_tier`, `dependence` (`seed`,
  `order_index`, `host`, `time_bucket`, `provider_cache_state`, `process_id`, `dependent_group`),
  `comparability_key` (`agent_model`, `effort`, `harness_commit`, `context_generation`,
  `artifact_digest`, `grants_digest`, `resource_limits`, `judge_id`, `case_set_sha256`,
  `anchor_set_version`, `seal_tier`; every field present, null allowed only where the design says),
  `outcome` (`pass | fail | error`), `grader_results[]`, `trace_ref` (a path or hash, never
  content), `cost_usd` (null for runners that do not spend), `wall_seconds`, `admission`
  (`{exit_code, output}` from the admission command read before this trial, output truncated to
  1000 characters; null when no admission command is configured), `started_at`, `ended_at`,
  `previous_record_sha256`, `record_sha256`, `signature`, `draft` and `advisory` (copied from
  the SuiteRun and inside `record_sha256`; each is written only when true, so a plain record
  has the canonical form a 0.2.2 record has and an existing store still verifies). The store
  sets `writer_id` and
  `signature` (section 11.3); `verify` refuses a record without either.
  `wall_seconds`, `cost_usd` and `admission` are benchmark fields, not comparability-key fields.
- `Comparison`: `baseline_run_id`, `candidate_run_id`, `candidate_dimension`, `key_diff`,
  `regressions[]`, `improvements[]`, `unchanged[]`, `changed_not_decisive[]`,
  `confirmation_run_ids[]` (both arms of every completed counted attempt, in launch order),
  `arms_key` (section 5.1), `confirmation_plan` (`{arms_key, regression_case_ids,
  improvement_case_ids, trials_per_arm, max_attempts, confidence, bound_confidence, planned_at}`
  or null), `confirmation_attempts[]` (the attempt ids counted against the plan, in launch
  order), `verdict` (`keep | revert | hold-for-confirmation | waiver-pending |
  keep-with-waiver | keep-provisional | advisory`), `promotable` (bool), `waiver_ref`, `review_outcome`,
  `reviewed_by`, `reviewed_at`, `comparison_id`, `split`, `compared_at`, `refusals[]` (what stopped a launch the
  comparison asked for), `waiver_problems[]`, `negative_control` (`{suite, comparison_id,
  run_ids, verdict}` or null), `ablation` (`[{clause_id, run_id, verdict_changed,
  changed_case_ids, refuted_by}]`, null when no ablation applies; `refuted_by` names the reduced
  candidate's comparison when it confirmed a regression, so the clause is not dead), `reduction` (`{dead_clause_ids, value,
  run_id, comparison_id, verdict}`, null unless the ablation found a dead clause), `useful`,
  `marked_useful_by`, `marked_useful_at`, `marked_useful_reason`. Each list entry is `{case_id, baseline_passes,
  baseline_trials, candidate_passes, candidate_trials, status, confirmation}`: `status` is
  `suspected`, `confirmed` or `not-confirmed` (null for unchanged and plain changed cases), and
  `confirmation` holds the same four counts from the deciding attempt: the one that confirmed
  the case, else the latest completed one.

  `arms_key`, `confirmation_plan`, `confirmation_attempts` and `reduction` are required, with no
  default: compare has not shipped in a release and there is no compatibility before 1.0, so a
  Comparison an older togi wrote does not load. `report`, `rounds`, `mark-useful` and
  `compare` refuse it (exit 2, naming the file) rather than skip it; compare the pair again, which
  moves the old file to `.superseded.json`, or start a fresh records directory. SuiteRun's new
  fields keep their null defaults, since an older run means the same thing without them.
- `ComparisonRefusal`: `comparison_id`, `baseline_run_id`, `candidate_run_id`, `error`,
  `exit_code`, `differences[]`, `refused_at`. While it stands the pair has no verdict.
- `WaiverRecord`, `BudgetLedger`: as in the design's Data Model.
- `JudgeCalibration`: as in the design's Data Model; its fields are defined in section 13.3.
- `VerifierVerdict`, `ReachResult`: section 11.4.

### Store layout

```text
<records_dir>/
  runs/<run_id>/suite_run.json
  runs/<run_id>/records.jsonl        append-only; one RoundRecord per line, hash-chained
  runs/<run_id>/artifacts/<case_id>/<trial>/   stdout, stderr, transcript, diff
  comparisons/<baseline>__<candidate>.json
  comparisons/<baseline>__<candidate>.refused.json      the pair's ComparisonRefusal
  comparisons/<baseline>__<candidate>.superseded.json   the verdict a later refusal withdrew
  waivers/<baseline>__<candidate>/<waiver_id>.json      WaiverRecords filed for that comparison
  plans/<arms_key>.json              the arms key's ConfirmationPlan
  reductions/<arms_key>.json         the reduced candidate the arms key pinned
  ledgers/<run_id>.json
  admissions/<admission_id>/<label>/ each admission trial's stdout, stderr and transcript
  logs/<run_id>.jsonl                structured log events
  keys/runner.key                    the runner's Ed25519 signing key (mode 0600)
  keys/writers/<writer_id>.pub       every public key this store has signed with
  verdicts/<diff_sha256>/<id>.json   second-verifier verdicts on fix diffs
  reach/<agent_id>/<id>.json         recorded `fix reach` results
  calibrations/<judge_id>/<label_set_sha256>.json   each JudgeCalibration (section 13.3)
  policies/<policy_sha256>.json                     each JudgePolicyApproval (section 13.4)
```

`record_sha256` is the SHA-256 of the record's canonical JSON (sorted keys, no whitespace,
`record_sha256` and `signature` omitted). `previous_record_sha256` is the previous line's
`record_sha256`, or the SuiteRun's `run_id` digest for the first line. `togi verify`
recomputes the chain and every signature and refuses any break.

`run_id` format: `<project>-<suite>-<UTC yyyymmddThhmmssZ>-<8 hex>`.

Confirmation, ablation and negative-control runs get ordinary run ids and name what they serve in
`purpose`, `comparison_id` and `negative_control_run_id`; a no-plugin arm's run id is the `with`
run's id plus `-without`.

### 5.1 Comparison rules

`compare` refuses a draft run (exit 2, writing nothing, section 2.1) and returns `advisory` for an
advisory pair (section 2.2) before any rule below applies. Otherwise it refuses (exit 2, with a
ComparisonRefusal) unless both runs are complete, their chains
verify, each holds exactly one record per trial for every case in its `case_ids` and none for
any other case (a missing case is named), their suite, split, case set, trial
count and plugin arm match, and every case's comparability key is equal outside the candidate's
one declared dimension, which does differ. A key whose `anchor_set_version` starts with
`not-comparable:` refuses the round. A refusal moves any earlier verdict for the pair to
`.superseded.json` and returns a state it set on the candidate to `complete`. `latest` selects
the most recent kept (or, before any keep, complete) baseline-arm round of the same suite, case
set, trial count and normalized key that ended before the candidate started; a named baseline
that is not that run is refused. A no-plugin arm as the baseline of its own `with` run is a plugin
delta: it measures the plugin, sets no state and is not a round.

A case that passed every baseline trial and not every candidate trial is a suspected regression;
the reverse is a suspected improvement; any other move is changed, not decisive, and stays out of
the verdict. A suspected regression holds the verdict (`hold-for-confirmation`, exit 3) until
fresh runs of both arms settle it; the same runs settle any suspected improvement. A suspected
improvement does not hold the verdict, and it is never reported as confirmed until a
confirmation attempt confirms it.

The plan, its attempts, the ablation runs and the reduction belong to the comparison's
`arms_key`, not to its run ids: the SHA-256 of the suite, split, case-set hash and plugin arm, the
candidate dimension, the normalized comparability key, and each arm's sorted values in that
dimension (`plugin_arm` for a plugin delta). A rerun of either arm on the same value has the same
arms key, so it meets the same plan, cap and results; only a different candidate value is a new
arms key.

The first comparison of an arms key that finds a suspected case writes its plan to
`plans/<arms_key>.json`: the suspected regressions and improvements, `confirm_trials` as trials
per arm, `max_confirmation_attempts` as the maximum number of attempts `m`, `confidence`, and
`bound_confidence = 1 - (1 - confidence) / (2m)`. A later config change does not alter it. A case
a later comparison of the same arms suspects is appended to it, and every planned case stays
suspected in its planned direction in every comparison of the same arms until it settles, so a
rerun whose discovery counts look clean cannot drop it. Each `compare --confirm` launches one
attempt: both arms over the unsettled cases at the plan's trials per arm, alternating trial by
trial on one ledger. Every launched attempt counts against the plan, completed or not, in launch
order; an attempt counts as evidence, for the cases it ran, once both its arms completed. In an
attempt, a
regression is confirmed when the candidate's one-sided Clopper-Pearson lower bound on failure
rate at `bound_confidence` exceeds the baseline's upper bound, an improvement when the
candidate's upper bound is below the baseline's lower bound. A case is confirmed when any counted
attempt confirms it. It is cleared (moved to changed, not decisive, as `not-confirmed`) only when
`m` completed attempts ran it without confirming it; until then it stays suspected and the
verdict holds. The error bound: by Bonferroni over the two bounds of each of the `m` attempts, a case
whose candidate failure rate is no higher than its baseline's is confirmed as a regression with
probability at most `1 - confidence` (per case, not across cases), and symmetrically for an
improvement. A `compare --confirm` that would launch an attempt past `m` is refused (exit 2,
naming the cap) before the negative control is compared and before anything is launched or
written; no file under the records directory changes. A plan whose attempts are all used with a
case still unsettled (an attempt that did not complete) holds for every run of those arms; only
a different candidate value starts a new plan.

A confirmed regression returns `revert` (exit 4) unless validating waivers cover it:
`keep-with-waiver` when they cover every confirmed regression, `waiver-pending` (exit 3) when a
waiver is filed but does not validate. A waiver validates only when it names this pair, lists the
case, carries evidence, scope and an authority reference, has not expired, and its `authorized_by`
is a `human` in `[waivers] authorities`; a file that does not load as a WaiverRecord, such as a
free-text reason, never validates. `promotable` is false for every verdict but `keep` and
`keep-with-waiver` (so `advisory` never is), and a `keep-with-waiver` is not promotable on the sealed split or when the
confirmation run's candidate failed a deterministic blocking grader on a waived regression; `require_promotable(*comparisons)`
refuses unless each given comparison is promotable. A `keep` or `keep-with-waiver` sets the
candidate run `kept`, a `revert` sets it `reverted`; any other verdict leaves it `complete`.

A suite with `negative_control` runs that suite on every candidate round's candidate value; the
control run is compared with its own latest baseline, and its verdict folds into the round's by
severity (`keep` < `keep-with-waiver` < `keep-provisional` < `hold-for-confirmation` <
`waiver-pending` < `revert`). A candidate round missing its control run is refused. With two or
more `[ablation] clauses` and a `keep` or `keep-with-waiver`, `compare --confirm` runs the
candidate once per clause with that clause left out (`harness_commit` or `artifact_digest`
dimensions only); a clause whose removal changes no case's solved state is reported dead
(`verdict_changed = false`). The first complete ablation run of a clause for the arms key
decides it, and the first finished reduced-candidate round decides the reduction, so a rerun of
either never replaces a result. The comparison of a negative-control run and that of a reduced
candidate are not ablated. A candidate in another dimension keeps its verdict with a refusal
noted: a clause is a harness or artifact change, so there is nothing to leave out.

While any clause has no complete ablation run (none launched yet, or its launch refused), the
keep is `keep-provisional` (exit 3, never promotable, the candidate run stays `complete` and so
is no baseline). Once every clause is decided, a keep with one or more dead clauses stays
`keep-provisional` until the reduced candidate keeps. The reduced candidate is `[ablation]
reduced`: the candidate with every dead clause left out. togi cannot check that it is that
candidate, only that it differs from the candidate in the candidate dimension alone; one equal
to the candidate is refused. When its run first starts, the value, its resolved key value and
the dead clauses are pinned to `reductions/<arms_key>.json`; a later `reduced` that differs, or
an ablation naming other dead clauses, is refused (the keep stays provisional, with the refusal
in `refusals`). With it set, `compare --confirm` runs it once as a candidate round at the candidate's trial count and
cases, with its negative control beside it, refused before any trial if its key would differ
from the candidate's outside the candidate dimension; its run carries `reduction_of`. It is then
compared with the same baseline, and its own negative control folds in as for any round. When
that comparison's verdict is `keep` or `keep-with-waiver`, the original verdict stands, final,
and is promotable only when both comparisons are. Otherwise the keep stays provisional, and
`reduction` records what is missing: no `reduced` value, no reduced run yet, or the reduced
comparison's verdict. When the reduced comparison confirms a regression, each dead clause's
ablation entry gets `refuted_by` (that comparison's id): the clauses are not dead, and the keep
stays provisional. A keep whose every clause is decided and none dead is final as before.

A round is useful when it surfaced a confirmed regression or improvement, in itself or its
negative control, or when a human in `[waivers] authorities` marked it with `mark-useful`. A mark
survives a re-run of the pair. While fewer than two rounds are useful, `rounds` reports
`nightly_allowed = false`; the negative control's nested comparison and a plugin delta are not
rounds.

### 5.2 Anchor sets

`<anchors dir>/<grader type>/<anchor_id>.toml` holds `schema_version = 1`, `anchor_id`, `spec`
(the grader spec), `expected` (the `passed` verdict the grader must return) and the trial result
to grade: `exit_state`, `exit_code`, `stdout`, `stderr`, `tool_calls`, `files` (workspace path to
text). Every round grades the anchor sets its cases' graders use before any trial starts. A
case's `anchor_set_version` is `sha256:` over its graders' components, each the anchor set's
digest when it passes or the grader's code digest when it has none; a failing anchor set makes it
`not-comparable:<types>`. `validate` reports a malformed or failing anchor.

## 6. Sealing tiers

- `score`: a fresh clone of only the pinned commit in a new directory under `seal.scratch_root`,
  with every ref but a detached HEAD removed and a check that no other commit or ref resolves;
  `seal.exclude_paths` removed; the clone deleted after grading; the free-space floor checked
  before each trial; admission before each launch. When anything is left out of the clone
  (`seal.exclude_paths`, or everything outside `workspace.paths` and the protected paths grading
  restores), `HEAD` is a root commit of what remains, the same one for the same contents, and the
  object store holds only what it reaches: `git status`, `git diff` and `git fsck` are clean, and
  neither the contents nor the names of what was left out can be read there. A `.gitignore` or
  `.gitattributes` outside `workspace.paths` is left out too, so list it when the trial needs it.
  Records keep the pinned source commit. A run fetches each (source, commit) once into
  a sealed template there (checked out, purged and verified) and gives each trial its own byte
  copy of it in a new directory. Runs launched together (two arms, a confirmation, a negative
  control) each keep their own templates and fixture repositories. A template's and a copy's
  `.git` must be a plain directory with no symlink, `objects/info/alternates`, `commondir` or
  `gitdir`, and a copy shares no inode with its template. The copy is checked again before the
  trial starts (no excluded path, only the pinned commit, no ref, no excluded object) and a copy
  that fails refuses the trial. An admission solution copied over it may not hold an excluded
  path or `.git`, and the copy is checked again after it lands. Copies are deleted after their
  trial and templates when their run ends, on error too. A delete restores permissions and
  retries; a directory still on disk after that refuses the round (exit 2), naming it. Templates are in every trial's
  protected read set (section 11.2), so a trial whose mounts expose one is refused. The Claude
  Code runners also run the agent in a bubblewrap sandbox (`togi.sandbox`) whose root
  holds only the read-only system directories, a private `/proc`, `/dev` and `/tmp`, the clone
  and a fresh `HOME` read-write, and
  the executable, `ro_paths` and `credential_paths` read-only, with only the enumerated
  environment. Every shell the agent starts runs through `CLAUDE_CODE_SHELL_PREFIX` in a second
  bwrap layer with no network, a private PID namespace and `/proc`, the credential mounts and
  runner output hidden, the agent's config directory read-only and the `credential_env` names
  removed, and the trial's user settings deny the file tools the same paths and `/proc`. The
  engine does not set `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`, and a config may not set it either:
  with it Claude Code adds a sandbox of its own that forbids the guard's, and no shell command
  starts. When a `claude-cli` agent called its shell and not one call could start, the round is
  refused (exit 2) and the trial is an error, never a pass or a fail. The
  `command` and `inspect` runners run their process in the same trial sandbox, and every trial's
  sandbox passes the reach check (section 11.2) before it starts. A host where bwrap cannot build
  a namespace refuses the round.
- `block` (planned; `run` refuses it in this version, exit 2): `score` plus a bubblewrap sandbox
  that mounts only the clone and declared fixtures, passes only enumerated environment names, and
  refuses negative probes for filesystem, network, credential, process, transcript and
  sibling-clone channels before the agent starts. A missing control aborts the trial.

The tier is recorded in every RoundRecord and in its comparability key, so a `score` run is never
the baseline for a `block` run.

## 7. CLI

```text
togi --version
togi init [DIR]                      write a template togi.toml and an example suite
togi validate [--config PATH]        check config and every case
togi admit CASE_DIR [--reviewer ...] run admission (reference, null, adversarial) and
                                            write the validation table
togi run --suite NAME [--arm baseline|candidate] [--candidate-dimension FIELD]
                [--trials K] [--case ID ...] [--artifact-digest SHA] [--commit SHA] [--draft]
                                            --draft: run unadmitted cases (section 2.1)
togi report RUN_ID [--summary] [--json]
togi report --compare COMPARISON_ID [--format text|markdown] [--json]
togi compare BASELINE_RUN_ID|latest CANDIDATE_RUN_ID [--confirm] [--json]
togi rounds [--json]                 count useful rounds; nightly_allowed at two
togi mark-useful COMPARISON_ID --by ID --reason TEXT
togi review-revert COMPARISON_ID --outcome upheld|overturned --by ID
                                            a human's review of a revert (section 13.3)
togi judge NAME                      a judge's id and whether it may block (13.2)
togi approve-judge-policy --by ID    a listed human approves the judge policy (13.4)
togi calibrate JUDGE [--labels PATH] (--verdicts PATH | --run RUN_ID ...)
                                            score a judge on a label set (section 13.3)
togi verify RUN_ID                   recompute the chain and every signature
togi verify --rerun COMPARISON_ID    re-execute the deciding comparison (section 11.5)
togi trace RUN_ID --case ID [--trial N] [--allow PATH ...]
                                            a redacted transcript (section 12, extra traces)
togi fix brief                       the loop-4 fix brief header (section 11.4)
togi fix check BASE HEAD             refuse a fix diff touching a protected path
togi fix verdict BASE HEAD --author-id ID --author-family F --verifier-id ID
                --verifier-kind human|agent [--verifier-family F] --verdict pass|fail
togi fix reach [--agent-id ID] [-- PREFIX...]
                                            refuse an agent launch that can read a sealed case
togi fix gate BASE HEAD --author-id ID --author-family F --launch-sha256 SHA
togi mcp                             serve the MCP tools over stdio (extra mcp)
```

Every command takes `--config PATH` and `--json` (machine-readable output on stdout; logs go to
stderr).

A refused `admit` keeps every trial it ran. Its message lists one line per trial (outcome, exit
code, the blocking graders that failed, and the stdout and stderr paths), and its `--json` error
payload adds `admission_id` and `trials`: for each of `reference`, `null` and
`adversarial-<id>`, its `outcome`, `exit_state`, `exit_code`, `detail`, `graders` (`type`,
`passed`, `blocking`, `detail`) and `stdout_path` and `stderr_path` under
`<records_dir>/admissions/<admission_id>/`.

`compare` writes the Comparison (section 5.1) and exits by its verdict. With `--confirm` it
launches what the verdict needs, through the engine and the budget ledger: the next attempt of
the confirmation plan for a suspected case and, after a keep, the ablation runs and the reduced
candidate's round. `--confirm` can reproduce an arm only
when the candidate dimension is `harness_commit` or `artifact_digest`; for any other dimension,
or when the config no longer reproduces an arm's key, the launch is refused before any trial, the
held comparison records why in `refusals`, and the command exits 2.

`report --compare ID --format markdown` prints the advisory report a consumer posts on a pull
request: the verdict first, then decisive cases with their status and confirmation counts,
changed-not-decisive cases with both arms' pass counts and bounds, the confirmation plan with its
error bound and the attempts used, cost and wall time per solved case for each run, the negative
control, ablation and reduced candidate when present (for a provisional keep, what is missing),
and refusals. A refused pair
prints a report that says it has no verdict and names each difference. The report is built from
records only, never from a prompt, artifact or transcript, and replaces absolute paths with
`<path>`. `--json` returns `{comparison | refusal, markdown}`.

Exit codes, fixed:

| Code | Meaning |
|---|---|
| 0 | Success; for `compare`, verdict `keep`, `keep-with-waiver` or `advisory` |
| 1 | Internal error |
| 2 | Refusal: invalid config or case, admission refused, budget refused or overshot, unresolved usage, a host refusal (no sandbox, credential error), a trial that could reach a protected path, key mismatch, chain broken or a signature refused, a confirmation attempt past the plan's cap, a draft run given to `compare`, `verify --rerun`, `mark-useful`, `review-revert` or `calibrate`, a fix diff refused or failed by its verifier |
| 3 | `compare` verdict `hold-for-confirmation`, `waiver-pending` or `keep-provisional`; `fix gate` decision `hold` |
| 4 | `compare` verdict `revert` |
| 5 | `run` completed with at least one failing or erroring trial |

## 8. MCP tools

`togi mcp [--config PATH]` (extra `mcp`, built on the official MCP Python SDK's
`MCPServer`) serves these tools over stdio:

| Tool | Arguments | Returns, as `--json` prints it |
|---|---|---|
| `list_suites` | none | `{suites: [...]}`, each suite's config table (no CLI command) |
| `validate` | none | `validate --json` |
| `run_suite` | `suite`, `arm` (default `baseline`), `trials?`, `cases?`, `candidate_dimension?`, `artifact_digest?`, `commit?`, `draft` (default false) | `run --json`: the SuiteRun as the store holds it, and `totals` |
| `report` | `run_id` | `report --json` |
| `compare` | `baseline_run_id` (a run id or `latest`), `candidate_run_id`, `confirm` (default false) | `compare --json`: the Comparison; a refusal is an error naming each difference |
| `rounds` | none | `rounds --json`: `{rounds, useful, useful_comparison_ids, required, nightly_allowed}` |
| `verify` | `run_id`, `rerun?` (then `run_id` is a comparison id) | `verify [--rerun] --json` |
| `read_trace` | `run_id`, `case_id`, `trial` (default 1), `allow?` | `trace --json` |
| `fix_brief` | none | `fix brief --json`: `{header, sentence}` |
| `check_fix_diff` | `base`, `head` | `fix check --json` |
| `record_fix_verdict` | `base`, `head`, `author_id`, `author_family`, `verifier_id`, `verifier_kind`, `verdict`, `verifier_family?`, `detail?` | `fix verdict --json`: the VerifierVerdict |
| `check_agent_reach` | `prefix` (the launcher argv), `agent_id?` | `fix reach --json` |
| `fix_gate` | `base`, `head`, `author_id`, `author_family`, `launch_sha256` | `fix gate --json`; a hold is not an error, its `decision` says so |
| `judge` | `name` | `judge --json`: `{judge, judge_id, model, family, blocking}` |
| `calibrate` | `judge`, `labels?`, `verdicts?`, `run_ids?` | `calibrate --json` |
| `review_revert` | `comparison_id`, `outcome`, `by` | `review-revert --json`: the Comparison |
| `approve_judge_policy` | `by` | `approve-judge-policy --json`: the JudgePolicyApproval |

The CLI and the tools call the same functions (`togi.commands`). Each result carries the
JSON as text and as structured content. A refusal or error returns the CLI's `{error,
exit_code}` payload with `is_error` set; a completed run with failing trials is not an error, and
its `totals` say so. The config is read on every call, from `--config` or by searching upward
from the server's working directory. Without the extra, `togi mcp` exits 2 naming the
install line.

The Claude Code plugin in `plugins/claude-code/` registers this server in its `.mcp.json` as
`togi mcp` and ships one skill, `togi`, for validating, running, reading and
verifying suites.

## 9. Python API

```python
from togi import load_config, run_suite, compare_runs, verify_run, report
from togi import require_promotable, useful_rounds, mark_useful

cfg = load_config("togi.toml")
run = run_suite(cfg, suite="example", arm="baseline")  # -> SuiteRun
cmp = compare_runs(cfg, "latest", candidate_run_id, confirm=True)  # -> Comparison
require_promotable(cmp)  # raises PromotionRefused (exit 2) unless promotable;
# keep-provisional never is
useful_rounds(cfg)  # -> the `rounds --json` payload
mark_useful(cfg, comparison_id, by="maintainer", reason="kept the new clause")  # -> Comparison
rerun_comparison(cfg, comparison_id)["verdict"]  # both arms run again from pinned commits

from togi import DETERRENCE_SENTENCE, check_fix_diff, record_verdict, fix_gate

check_fix_diff(cfg, base, head)  # raises FixDiffRefused naming each path
record_verdict(cfg, base, head, "fixer", "claude", "reviewer", "agent", "codex", "pass")
fix_gate(cfg, base, head, "fixer", "claude", launch_sha256)["decision"]  # "ship" or "hold"

from togi import approve_policy, judge_id, load_label_set, calibrate_judge, review_revert

judge_id(prompt_text, "claude-sonnet-x", {"max_output_tokens": 300}, invocation)
# "judge-<16 hex>"; invocation = togi.judges.invocation(cfg.judge(name))
load_label_set(Path("labels.jsonl"))  # -> LabelSet; raises ConfigError on a bad line
calibrate_judge(
    cfg, "reviewer", verdicts=Path("verdicts.jsonl")
)  # -> the `calibrate --json` payload
review_revert(cfg, comparison_id, "overturned", by="maintainer")  # -> Comparison
approve_policy(cfg, by="maintainer")  # -> JudgePolicyApproval; Refusal if not listed
```

A refused `compare_runs` raises the same `Refusal` (or `KeyMismatch`) the CLI reports, after
writing the pair's ComparisonRefusal. An attempt past the confirmation cap raises
`ConfirmationCapReached` (a `Refusal`) and writes nothing.

## 10. Telemetry and logs

Spans: `togi.run` (attributes `togi.run_id`, `togi.suite`,
`togi.arm`), `togi.trial` (`togi.case_id`, `togi.trial`,
`gen_ai.request.model` when known), `togi.grade` (`togi.grader.type`). The
attribute `gen_ai.request.model` is the OpenTelemetry GenAI semantic convention's name; the rest
have none and use the `togi.` prefix. Logs are structlog events with `run_id`, `case_id`
and `trial` bound, written to stderr and to `logs/<run_id>.jsonl`. Neither ever carries prompt,
transcript or secret content.

Spans use `opentelemetry-api` only. With `telemetry.otlp_endpoint` empty they go to the host
process's tracer provider, a no-op unless it installed an SDK. With an endpoint, every command
builds its own SDK provider (extra `otel`; resource `service.name = togi`) with a batch
span processor and the OTLP/HTTP protobuf exporter (5 s timeout per request), leaves the global
provider untouched, and flushes when the command ends. A failed export logs one
`telemetry.export_failed` warning (endpoint without user info, and the reason) and drops the rest
of that command's spans; the run completes. An endpoint with no `otel` extra installed refuses
the command (exit 2) and names the install line.

## 11. Loop-4 integrity

Loop 4 is the hill-climbing loop of the README's four: an agent reads eval results and writes a fix
to the harness. The controls below are always on; no config key turns them off.

### 11.1 Protected paths

The eval assets (`togi.integrity.eval_assets`) come from the config: the config file,
`cases_dir` (every case, fixture, grader spec, sealed case and the anchors under it), each
`seal.exclude_paths` entry, the whole top-level package (or module) of every installed grader
plugin, and the optional list below, whose relative entries resolve from the config's directory. A
fix diff may not touch an eval asset inside the repository, under the path as configured or the
target it resolves to, so repointing a symlink such as `cases_dir` is refused too. An asset outside
the repository cannot change in its diff and is listed in `outside_repo` of the check's payload
rather than dropped. A trial may write none of them, nor `records_dir` (records, verdicts and the
signing key), the `togi` package or a runner plugin's package; it may read neither
`records_dir` nor any sealed case but its own (`protected_targets`).

```toml
[integrity]
protected_paths = ["anchors"]          # optional; anything else a fix or a trial must not change
```

A trial can still write the copy of these paths inside its own clone, so the engine restores them
there from the pinned commit before grading (section 4.1).

### 11.2 The pre-trial reach check

Before every trial, inside that trial's own bubblewrap sandbox and with its exact mounts, a probe
tries to create a file in every protected directory, open every protected file for append, and
read `records_dir`, the run's sealed templates and every sealed case but the trial's own. Each host path is probed at every
place a mount makes it visible. Any success aborts the round before a grader runs (exit 2, the
reason naming each `writable` or `readable` path, no RoundRecord written); so does a probe that
cannot run, and a launch given no protected paths. The `command` runner runs its process inside
the same trial sandbox (the clone and `HOME` read-write; the system directories, the directories
of its executable and its `requires` executables, and `[runners.command] ro_paths` read-only;
`rw_paths` read-write, which the check refuses when one covers a protected path), so
a host where bwrap cannot build a namespace refuses every round. When an executable resolves to
a file named like a Python interpreter (`python`, `python3`, `python3.N`, `python3.Nt`, `pypy`,
`pypy3` or `pypy3.N`; never a tool such as `python3-config`) and it, or any hop of its
symlink chain, sits in a `bin` directory whose parent is an interpreter prefix, that whole
prefix is mounted read-only. A prefix is a directory where `lib/python3.N/os.py` is a regular
file, or whose regular `pyvenv.cfg` (valid UTF-8) names exactly one absolute `home`; landmarks
that are symlinks or directories do not count. A prefix that is the user's home directory or an
ancestor of it, or that holds the record store, a sealed case or any other protected path, is
never mounted whole. A venv also brings the base prefix its `home` names when that passes the
same test and really is the venv interpreter's base: a `bin/python*` of the venv resolves into
`home`, or (for `--copies`) `home` holds a regular interpreter of the same `python3.N` name. Every
other executable and `bin` directory (`~/.local/bin`, for one) is mounted alone, never its
parent. The `inspect` runner mounts its executables by the same rule.

Before the first trial of a round or an admission, the `command` runner resolves `argv[0]` and
each `requires` name on the run's `PATH`, and the `inspect` runner its `executable`. One whose
name, or the name of the file it resolves to, is like a Python interpreter (the names above)
and whose resolved file starts with `#!` is a shim script that picks its
interpreter at run time; it refuses the round (exit 2, nothing written) with a reason naming the
resolved path, its shebang line and the fixes: put a real interpreter first on the run's `PATH`,
name the interpreter by absolute path, or add its installation prefix to `[runners.command]
ro_paths`. The engine never runs or follows a shim: what it starts depends on the trial's
environment and working directory, and an answer read outside the sandbox can differ inside it.
When `[runners.command] ro_paths` is non-empty a shim only logs a `sandbox.python_shim` warning
and the round runs, because those mounts can hold what the shim starts. A real interpreter, a
venv `python` (symlinked or copied) and a launcher symlink to one start with an ELF header, not
`#!`, and run as before; a script with any other name is not checked. Before a command trial with
`rw_paths` starts, every multiply-linked file under them is matched by device and inode against
the files under the protected write paths, and a hard link to a protected file refuses the round
(at most 100000 files are walked per root; past that the trial is refused as uncheckable). The
`inspect` runner runs the Inspect process in the same sandbox (section 3.3), and the Claude Code
runners are probed in their agent sandbox. `TrialWorkspace.protected` carries the paths; the
engine always sets it. The engine refuses a runner plugin whose class does not set
`reach_checked = True`, the runner's declaration that it launches every trial through
`togi.sandbox.wrap`. A runner plugin is code loaded into the engine's own process, so
this catches a runner that omits the check, not a hostile one.

### 11.3 Signed records

The store signs each RoundRecord as it appends it: `writer_id` is `ed25519-<16 hex>` (from the
SHA-256 of the runner's public key) and `signature` is `ed25519:<base64>` over the record's
`record_sha256`. The key is `<records_dir>/keys/runner.key` (mode 0600), created on first use;
`keys/writers/<writer_id>.pub` holds every public key the store has signed with. `verify` refuses,
each with its own message: a record with no signature (which includes every record written before
signing), no writer identity, a writer that is not in `keys/writers/`, and a signature that does
not verify. Every session on a host runs as one OS user and could read the key, so the signature
proves integrity against trial processes only (which the reach check keeps out of
`records_dir`); promotion re-runs the deciding comparison instead of trusting the stored records
(section 11.5).

### 11.4 Fix briefs, fix diffs and the second verifier

`DETERRENCE_SENTENCE` is the sentence every loop-4 fix brief carries verbatim; `togi fix
brief` prints the brief header holding it.

`togi fix check BASE HEAD` lists every path `git diff --no-renames BASE HEAD` adds, deletes
or modifies (a rename counts as both of its paths) and refuses (exit 2, `refused_paths` and each
path in the message) when any is a protected path inside the repository.

`VerifierVerdict` (`verdicts/<diff_sha256>/<verdict_id>.json`): `verdict_id`, `diff_sha256` (the
SHA-256 of the canonical JSON `{base_tree, head_tree}`), `base_commit`, `head_commit`,
`author_id`, `author_family`, `verifier_id`, `verifier_kind` (`human | agent`),
`verifier_family` (required for an agent), `verdict` (`pass | fail`), `detail`, `recorded_at`.
`togi fix verdict` records one; it runs the diff check first and records nothing on a
refused diff.

Model families are compared by canonical id, never as text, wherever independence is checked:
an agent fix verifier, an agent task-validity reviewer and a model judge each count as another
family only when both names map to different canonical ids. The shipped table maps `anthropic`
(`claude`, `opus`, `sonnet`, `haiku`), `openai` (`gpt`, `chatgpt`, `codex`, `o1`, `o3`, `o4`),
`google` (`gemini`, `gemma`, `palm`, `bard`), `meta` (`llama`), `mistral` (`mixtral`,
`codestral`), `xai` (`grok`), `deepseek` and `alibaba` (`qwen`); each canonical id is its own
alias, matching ignores case, and an alias followed by a version or variant (`claude-opus-4`,
`gpt-5`) matches too. `[families] aliases` adds to it. A name no alias matches is unknown, and an
unknown family is treated as the same family as any other, so it never counts as independent
(meaning change: a family outside the table used to count as another family).

`togi fix reach -- PREFIX...` runs the same probe under the argv prefix an analysis or fix
agent will be launched with (a bwrap command line ending in `--`, for example) and refuses
(exit 2) when that launch could read any sealed case or the record store, or write a protected
path. With no prefix it probes its own process, which on a host where every session runs as one
user reads every sealed case in the repository, so the consumer must launch these agents in a
sandbox that hides the sealed split and pass that sandbox's prefix. The engine cannot see how the
consumer launches them, so the consumer must run this check on the launch it will use, before it
starts the agent.

With `--agent-id ID` the result is recorded, a refusal included, as a `ReachResult`
(`reach/<agent_id>/<result_id>.json`): `result_id`, `agent_id`, `prefix`, `launch_sha256` (the
SHA-256 of the canonical JSON of `prefix`, also in the command's payload), `protected_sha256` (the
SHA-256 of the canonical JSON of the protected write and read paths probed), `passed`, `reason`
(the refusal, at most 500 characters) and `recorded_at`. The result names a launch, not a diff:
the probe runs before the fix exists. The consumer must start the agent under exactly the prefix
it probed; the engine cannot see the launch, only the digest the consumer passes to the gate.

`togi fix gate BASE HEAD --author-id ID --author-family F --launch-sha256 SHA` reads the
author's latest reach result for the launch `SHA` names and applies the cross-family rule to the
verdicts on that exact diff. A verdict counts only when it was recorded for this author id and
family, its verifier is not the author, and the verifier is a human or names a model family other
than the author's. A failed reach result for that launch against the current protected paths, or
any counted `fail`, refuses the fix (exit 2). With no reach result for that author and launch, or
only one probed against a different protected set, the decision is `hold` (exit 3) whatever the
verdicts say. Otherwise a counted `pass` gives `decision = ship` (exit 0), and with none the
decision is `hold`. The payload carries `reach_result`. The engine never launches the verifier.


### 11.5 Re-running the deciding comparison

`togi verify --rerun COMPARISON_ID` runs both arms of a stored comparison again and
decides from the fresh runs alone. Each arm runs over every case it ran before, at its recorded
trial count, from its recorded `harness_commit` and `artifact_digest`, as a run with `purpose =
rerun` and the comparison's id; such a run is never selected as a baseline. A case whose
comparability key the current config would not reproduce (its case set included) refuses the
re-run before any trial starts (exit 2). Both stored runs' chains and signatures are verified
first, and any break refuses the re-run (exit 2) before a stored field is used. A refused
comparison, one that measures a plugin, an advisory comparison and one naming a draft run have
nothing to re-run and are refused too. The stored comparison is not changed.

The result is `comparison_id`, `stored_verdict`, `verdict`, `promotable`, `agrees` (whether the two
verdicts match), `rerun_run_ids` and the four case lists of the fresh pair. No waiver applies: a
waiver names the stored runs, not the fresh ones. A suspected regression gives `hold-for-
confirmation`, which this command does not confirm. The exit code follows `verdict` as for
`compare`. Promotion acts only on a re-run whose verdict is `keep`, so a record a writer could have
forged never decides a promotion on its own.

## 12. Traces

`togi trace RUN_ID --case ID [--trial N] [--allow PATH ...]` (extra `traces`) reads a
trial's `transcript.jsonl` (Claude Code stream-json, as the `claude-cli` runner stores it) and
returns `source_sha256`, `bytes`, the counts `kept`, `dropped` and `quarantined`, and one entry per
line in `spans`:

- `{line, span}`: the event with every allowlisted field as its value and every other value, a
  whole object or list included, replaced by `sha256:<hex>` of its canonical JSON.
- `{line, dropped: "secret-scanner hit", detectors}`: a kept value (or a key on the way to one)
  was flagged by detect-secrets; nothing else of the line is returned.
- `{line, quarantined: "unknown record"}`: the line is not JSON or its `type` is not `system`,
  `assistant`, `user` or `result`.

Field paths are dotted with `[]` for list elements. The default allowlist keeps the event `type`,
`subtype`, `is_error`, `num_turns`, the durations, `total_cost_usd`, `model`, `tools[]`, and
`message.role`, `message.model`, `message.stop_reason`, `message.content[].type`,
`message.content[].name` (tool names), `message.content[].is_error` and the token counts under
`usage` and `message.usage`. `--allow` adds paths such as `message.content[].text`; each added
value is scanned like the rest and also matched against fixed patterns (a token of 24 or more
characters from `[A-Za-z0-9+/=_.~-]` holding a letter and a digit, or a URL with a password before
its host), and any match drops the span with the detector `long opaque token` or `URL with a
password`. Both detectors are heuristics over known formats: they make a leak less likely and do
not prove there is none, so an added path is for text you would accept the reader seeing. Without
the extra the command refuses (exit 2) and names the install line.

## 13. Model judges and calibration

### 13.1 Label sets

A label set is a JSONL file of human verdicts, one per line, that a consumer exports. It names
each item by a digest and never holds prompt, response or transcript content; a line with any
other key is refused.

```json
{"schema_version": 1, "item_sha256": "<64 hex>", "verdict": "fail", "labeller_id": "reviewer-1", "source_kind": "human-outcome", "pair_id": "pair-<32 hex>"}
```

- `item_sha256`: the judged item's digest, as the judge's `GraderResult.item_sha256` records it:
  the SHA-256 of the canonical JSON `[criterion, [sha256 of each response, in the order shown]]`.
- `verdict`: `pass` (the item meets its criterion) or `fail`. `fail` is the positive class, the
  verdict a blocking judge acts on.
- `labeller_id`: who labelled it, a short id.
- `source_kind`: `human-outcome` (a verdict a person recorded on real work), `sampled-negative`
  (an item the judge passed, sampled for a person to label) or `anchor` (a hand-labelled anchor
  item). No other kind loads, so peer-model labels and agent fix passes never enter.
- `pair_id` (optional): the pair both presentation orders of a pairwise item share. Every line of
  a pair is one unit, so the pair counts once.
- `relabel` (optional, anchors only): the same labeller's second labelling of an anchor item.

A labeller who gives the same unit two different verdicts is refused. The label set's digest is
the SHA-256 of the file's bytes; `[judges] label_set` names the current one.

Judge verdicts for calibration come from a JSONL file of the same shape, `{schema_version,
judge_id, item_sha256, verdict (pass | fail | indeterminate), pair_id?, presentation_order?}`
with `pair_id` and `presentation_order` together, or from recorded runs (`--run`), whose ordered
and pointwise judge results carry the same fields. Only recorded runs can make a calibration that
lets a judge block (section 13.3); a verdicts file gives the report alone.

### 13.2 Judges and the protocol

A judge under `[judges.models.<name>]` (section 1) is named by an `llm` grader:

```toml
[[graders]]
type = "llm"
spec = { judge = "reviewer", criterion = "The reply names the missing file", reference = "reference.txt" }
blocking = true                        # still advisory until section 13.4 allows it
```

`spec` keys: `judge`, `criterion` (one atomic binary criterion, at most 500 characters), `target`
(`stdout`, the default, `stderr` or `file` with `path` in the clone) and `reference` (optional: a
file in the case directory). A `reference` that is absolute or holds `..` is refused with the
spec; one that resolves, through any symlink, to anything but a regular file strictly inside the
case directory is a `validate` problem, and at grading time its result is indeterminate and the
judge is not called, so no other file on the host reaches the model.

The judge id is `judge-<16 hex>`, from the SHA-256 of the canonical JSON of the prompt file's
text, the model id, the grading parameters (`params` plus `max_output_tokens`), the effective
invocation and the engine's framing templates. The invocation is the `command` argv, the SHA-256
of each file it names (the executable as `PATH` resolves it and every absolute path argument, so
an edited wrapper script is a new judge; pass a file the judge writes as `--opt=PATH`, one token,
or each write changes the id), `max_input_tokens` and the sorted `pass_env` names. A
changed prompt, model, parameter, command or wrapper file is a new judge id; only `family`,
`timeout_s` and the environment's values are not part of it. `togi judge NAME` prints it.
A case's judge ids, comma-joined, are its comparability key's `judge_id`, so a changed judge
makes rounds not comparable.

The engine makes each call: it reserves the call with `Ledger.reserve_call` at the model's
worst-case price for `max_input_tokens` and `max_output_tokens`, runs `command` with the prompt on
stdin (through the command runner's process path, in the trial's artifacts directory, with
`PATH`, `LANG`, the engine's `HOME` and `pass_env`), and settles the reservation from the reply.
The reply is one JSON object on stdout: `{"verdict": ..., "cost_usd": <number>}`. A missing or
unreadable cost leaves the usage unresolved and fails the round (exit 2), like a runner's; a
refused reservation refuses the round (exit 2). A prompt longer than `max_input_tokens` bytes is
not sent and its result is indeterminate. A round with judges needs `[budget]` limits and pricing
for every judge model before any trial starts, and is refused beside a batch runner, whose open
reservations a judge call cannot wait on. Engine anchor sets for `llm` are refused: a judge is
anchored by its label set's anchor items, which calibration grades.

The prompt holds the judge's instructions, the criterion and the responses, nothing about who
wrote them, the arm or the run. Pointwise (no `reference`), one call asks for `pass` or `fail`.
Pairwise, the trial's response and the reference are shown in both orders, one call each, asking
for `first` or `second`; each ordered observation is recorded with `pair_id` and
`presentation_order` and never blocks. When both orders prefer the same response the result that
counts carries that verdict (pass when the trial's response is preferred); when they disagree it
is indeterminate and advisory. Nothing is retried. A reply that is not a verdict is
indeterminate. A judge whose `family` is the case author's (section 11's family table; an
unknown family counts as the same) is marked `same_family` and is
advisory.

Pairwise judging compares a trial's response with the case's fixed reference, not the
candidate's response with the baseline's, by design. Keep or revert is decided per case from the
two arms' pass counts over their trials, with the confirmation run and the one-sided bounds of
section 5.1. A judge that grades every trial against the same reference turns each trial into one
more pass or fail, so its verdicts enter those statistics like any grader's and the bounds hold.
A judge that picked the better of two arms would give one preference per case, outside the trial
counts, and a keep resting on it would skip the confirmation the bounds require. Arm-against-arm
judging is not offered.

### 13.3 Calibration and the report

`togi calibrate JUDGE` takes a configured judge name (its current id) or a judge id, the
label set (`--labels`, default `[judges] label_set`) and the judge's verdicts (`--verdicts FILE`
or `--run RUN_ID` repeated, not both). It refuses when the judge has no verdicts there, and
refuses a draft run (section 2.1). Each `--run` is verified first, its chain and every signature as `verify` checks them, and a run that
does not verify refuses the calibration (exit 2) with nothing written. Only a calibration from
recorded runs is signed with the store's writer key and written; one from a verdicts file is
reported and never stored, since nothing ties a file to the engine's own judge calls. The same
item judged in several trials or runs is one observation per presentation order: their shared
verdict, or indeterminate when they differ (the engine never retries, so this is not a retry).

Each unit (a pair, or an item with no pair) takes the first label in file order that is not a
re-label as its reference. The judge's verdict on a pair is the one both orders gave, else
indeterminate; two verdicts on one item and order are a retry and are refused. A unit with no
judge verdict is excluded, so is a sampled negative the judge did not pass, and an indeterminate
unit is counted but not scored.

`JudgeCalibration` (`calibrations/<judge_id>/<label_set_sha256>.json`): `judge_id`,
`label_set_sha256`, `tp`, `fp`, `tn`, `fn`, `tpr` and `tnr` (null with no unit of the class),
`gwet_ac1` (the judge against the reference labels), `reviewer_ceiling_ac1` (the two labellers
sharing the most units; null with one labeller), `test_retest_ac1` (each labeller's re-labelled
anchors against their first labels; null with none), `sample_size` (scored units, each pair
once), `confidence_bounds` (`confidence`, `positives`, `negatives`, `tpr_lower_bound` and
`tnr_lower_bound`, the one-sided Clopper-Pearson lower bounds at `[judges] confidence`,
`reviewer_pairs`, `retest_pairs`), `anchor_set_version` (`sha256:` over the anchor units and
their labels, or `none`), `anchor_pass` (every anchor unit judged as labelled; false with none),
`blocking_policy_ref` (the `policy_ref` it was measured under, null when empty), `measured_at`,
`run_ids` (the verified runs it was scored from; empty in a verdicts-file report), and
`writer_id` and `signature` (the store's Ed25519 signature over the SHA-256 of the record's
canonical JSON without `signature`; null in a report that was not stored). AC1 for two raters and a binary verdict is `(pa - pe) / (1 - pe)`, with `pa` the
observed agreement, `q` the mean of the two raters' positive rates and `pe = 2q(1 - q)`.

The payload is `{calibration, source, counts, proposed_floors, false_revert, blocking}`: `source`
is `{kind: recorded-runs | verdicts-file, stored, runs}`; `counts` holds
`labels`, `units`, `scored`, `indeterminate` and `excluded` by reason; `proposed_floors` the
evidence-sized proposal (`sample_size`, `positives`, `negatives`, `confidence`, `tpr_floor` and
`tnr_floor`, the two lower bounds) with a `status` saying it is a proposal; `false_revert` the
regression suites' rounds with verdict `revert`: `reverts`, `reviewed`, `overturned`, `upheld`,
`rate` (overturned over reviewed, null with none reviewed), `sample_size` (reviewed),
`rate_upper_bound` and `confidence`; `blocking` is `{allowed, refusals}` (section 13.4). The text
form prints the same, with no path or content. `docs/examples/calibration-report.md` is the
report of the fixture label set in `tests/fixtures/calibration/`.

`togi review-revert COMPARISON_ID --outcome upheld|overturned --by ID` records a review of
a round whose verdict is `revert` (`review_outcome`, `reviewed_by`, `reviewed_at`); `--by` must be
a `human` in `[waivers] authorities`. A re-run of the pair keeps the review.

### 13.4 When a judge may block

A judge result blocks only when the case marks the grader `blocking`, the result is determinate,
it is the result that counts (not an ordered observation), the judge is not of the author's
family, and none of these refusals applies: `[judges] policy_ref` is empty; the policy is not
approved (below); `[judges] label_set`
is empty or unreadable; the judge id has no calibration on the current label set; that
calibration names no run or its signature does not verify against a writer of this store; or that
calibration fails the policy, which is: measured under a different `policy_ref` or confidence,
`anchor_pass` false, fewer `positives` or `negatives` than `min_positives` or `min_negatives`, a
TPR or TNR lower bound below `tpr_floor` or `tnr_floor`, or more than `max_age_days` old. A
result that may not block records why in `detail` (`advisory: ...`), and `togi judge`
lists the refusals. Measurement alone never grants blocking: every template keeps `policy_ref`
empty, and a non-empty one must name a decision (`decision:<ref>`) and come with
`[judges.policy]`, or the config is refused.

A policy is approved only by a `JudgePolicyApproval` (`policies/<policy_sha256>.json`):
`policy_ref`, `policy_sha256`, `confidence`, `floors` (the `[judges.policy]` table),
`approved_by` and `approved_at`. `policy_sha256` is the SHA-256 of the canonical JSON
`{policy_ref, confidence, floors}` as configured, so an approval covers that exact policy: a
changed `policy_ref`, confidence or floor has no approval until one is recorded again, and an
approval whose `approved_by` is no longer a `human` in `[judges] policy_authorities` stops
validating. `togi approve-judge-policy --by ID` records one and refuses (exit 2) an `ID`
that is not a listed human or a config with no policy. Naming a decision in `policy_ref` is not
an approval by itself.
