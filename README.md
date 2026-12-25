# togi

*Togi (研ぎ): The multi-stage waterstone polishing of a Japanese blade, stepping from coarse grit
to mirror stone where each pass erases only the scratches left by the pass before it.*

togi checks changes to a coding-agent harness the way a test suite checks code. It runs a
fixed set of recorded agent tasks several times, compares each task with the last kept run, and
keeps the change only if no reliable task got worse. Like a ratchet, it moves one way: gains are
kept and regressions are refused.

It is a small, config-driven Python library with a CLI, an MCP server and an agent plugin. The
trials themselves run through tools that already do that well: a plain subprocess for
deterministic cases, a headless coding-agent CLI, Claude Code's plugin eval runner, or
[Inspect AI](https://inspect.aisi.org.uk/). togi adds what those tools leave out: a
comparability key that refuses to compare runs that differ in more than the change under test, a
per-case keep-or-revert rule with confirmation runs, reliability bounds stated with every claim, a
budget that is reserved before any paid call, and append-only, hash-chained records.

Status: early development (0.x). The record and config formats are versioned and may change before
1.0; see [CHANGELOG.md](CHANGELOG.md).

## Install

You need Python 3.11.5 or later, git, and [uv](https://docs.astral.sh/uv/). Trials also need Linux
with bubblewrap (the `bubblewrap` package) allowed to create user namespaces. Without it `togi run` and
`togi admit` refuse, so on macOS you can only write and validate suites and read results. Ubuntu
24.04 blocks those namespaces by default; give `bwrap` an AppArmor profile that allows them.

```bash
uv tool install git+https://github.com/sergeiware/togi
# with the MCP server and OpenTelemetry export:
uv tool install "togi[mcp,otel] @ git+https://github.com/sergeiware/togi"
```

To pin a release, install its tag; each tag also has a GitHub Release with the wheel and sdist.
A git tag is installable as soon as it is pushed, but its GitHub Release is created only after the
tag's gate passes, so pin a tag only once its Release exists:

```bash
uv tool install "togi[mcp,otel] @ git+https://github.com/sergeiware/togi@v0.4.0"
# or, in a project: uv add "togi @ git+https://github.com/sergeiware/togi" --tag v0.4.0
```

Do not use v0.4.0 for Claude Code trials: with Claude Code 2.1.358 the agent cannot run any shell
command there, and the trial is still scored. The fix is on `main` and not yet in a release.

Once togi is published to PyPI the same install is `uv tool install 'togi[mcp,otel]'`.
The extras are optional: `mcp` for `togi mcp`, `otel` for OTLP export, `inspect` for
the Inspect AI runner, and `traces` for `togi trace`.

## Quick start

```bash
mkdir my-evals && cd my-evals
togi init            # writes togi.toml and an example suite
togi validate
togi run --suite example
togi report <run-id>
```

`run` prints a run id. `report` shows each case's pass count over its trials and the one-sided 95%
bound on its failure rate that the count supports.

The example suite only shows the format: its cases run small shell scripts that `init` copied in.
To test a change to your own harness, put `togi.toml` in that repository and give each case
`workspace = { repo = "@self", commit = "@candidate" }`. `run` refuses a case until `togi admit
<case dir>` has checked it, and `run --draft` tries one before that. Then run the suite at the commit
before the change and at the commit after it, and compare the two runs:

```bash
togi run --suite <name> --arm baseline --commit <before>
togi run --suite <name> --arm candidate --candidate-dimension harness_commit --commit <after>
togi compare <baseline-run-id> <candidate-run-id>
```

`compare` refuses two runs that differ in anything besides the candidate dimension, and the commit
always counts. For a change that is not a commit, such as a new build of a tool, stay on one commit
and use `--candidate-dimension artifact_digest --artifact-digest <sha>` on the second run.

The verdict is `keep`, `hold-for-confirmation` (a reliable case failed at least once; run
`compare --confirm` to settle it), `revert`, or, when a listed human waived a confirmed
regression, `keep-with-waiver` (`waiver-pending` while the waiver does not validate). With
ablation clauses configured, a keep is `keep-provisional` until every clause has a leave-one-out
result and, when one is dead, until the candidate without it keeps too. Exit codes
are listed in [docs/contracts.md](docs/contracts.md#7-cli). `togi report --compare
<baseline>__<candidate> --format markdown` prints a short report for a pull request.

When a case's `command` grader runs a check script from the repository under test, that script
must already exist at the baseline commit. It runs from each arm's own clone, and the case set is
removed from that clone, so land the script on the baseline first as its own bootstrap commit and
list it in `[integrity] protected_paths`. Otherwise the baseline grades 0 of N and the first
comparison measures adding the script. A trial can rewrite its clone's copy, so before grading
the engine restores every protected path in the clone from the pinned commit and records each
restored file's digest, as
[docs/contracts.md](docs/contracts.md#41-where-a-check-script-lives) describes. In a
`{ fixture }` case, keep the check script inside the fixture: the engine restores every fixture
file a `command` grader's argv names the same way, from the case directory.

## Run Claude Code trials

The `claude-cli` runner starts one headless Claude Code session per trial and spends money. Install
`claude`, export `ANTHROPIC_API_KEY`, set `runner = "claude-cli"` on a suite, and add:

```toml
[runners.claude-cli]
model = "<model id>"
max_turns = 20
per_trial_cap_usd = 0.50
max_input_tokens_per_call = 30000
max_output_tokens_per_call = 4000
credential_env = ["ANTHROPIC_API_KEY"]   # the agent gets it, its shell commands do not

[budget]                                 # the template has this table; edit it there
hard_limit_usd = 5.0
limit_source = "decision:docs/budget.md"   # where you agreed this limit; no spaces

[budget.pricing."<model id>"]            # the model's current prices
input_usd_per_mtok = 3.0
output_usd_per_mtok = 15.0
```

Each case lists the tools the agent may use, for example `grants = ["Bash", "Read"]`. A trial sees
neither your own Claude Code login nor your user settings. Every key is described in
[docs/contracts.md](docs/contracts.md#31-the-claude-code-runners).

## The four loops

togi uses the loop vocabulary from LangChain's
["The art of loop engineering"](https://www.langchain.com/blog/the-art-of-loop-engineering): an
agent loop, a verification loop, event-driven loops, and a hill-climbing loop that improves the
harness from what it observes (the docs call this last one loop 4). togi is the gate between a
proposed harness change and its deployment in loop 4, and a slower tier of the verification loop.

## Configure

Everything is in one TOML file read at call time. The full schema, the case format, the runner and
grader protocols and the record formats are in [docs/contracts.md](docs/contracts.md). The design
rationale is in [docs/architecture.md](docs/architecture.md).

## Fix agents that cannot game the suite

When an agent writes a harness fix, the engine keeps it honest without trusting the agent:

- `togi fix brief` prints the brief header with the deterrence sentence the fix agent gets.
- `togi fix check BASE HEAD` refuses a diff that edits a case, grader, fixture, anchor,
  sealed case or the config.
- `togi fix verdict` records a second reader's verdict on that exact diff, and `togi
  fix gate` ships the fix only when a reader who is not its author, and is a human or another
  model family, passed it. With no such verdict the fix is held.
- `togi fix reach --agent-id ID -- PREFIX` probes the launch an analysis or fix agent
  runs under and records the result with the launch's digest; you run it on your own launcher,
  and `fix gate --launch-sha256` holds until the author's launch has passed it.
- Every trial first proves, inside its own sandbox, that it cannot write the cases, graders or
  records or read another sealed case; every record is signed by the runner.
- `togi trace` reads a trial's transcript as allowlisted fields and hashes, dropping any
  span a secret scanner flags (extra `traces`).

## Model judges stay advisory until measured

Deterministic graders decide what they can check. A case may add an `llm` grader, a model judge
that reads only the criterion and the responses. Compared with a reference answer, it judges both
presentation orders and records an indeterminate result when they disagree. Its calls are
reserved on the budget ledger like any trial.

- `togi judge NAME` prints the judge's id, a digest of its prompt, model and grading
  parameters, and every reason it may not block yet.
- `togi calibrate JUDGE` scores it against a label set of human verdicts: TPR, TNR, Gwet's
  AC1 with the confusion counts, the false-revert rate from `togi review-revert`, and the
  floors that evidence would support. See the
  [example report](docs/examples/calibration-report.md). Only a calibration scored from the
  judge results recorded in verified runs is signed and stored.
- A judge blocks only once `[judges] policy_ref` names a policy that a human listed in
  `[judges] policy_authorities` approved (`togi approve-judge-policy`), and its stored
  calibration on the current label set meets that policy's floors. A judge of the author's model
  family, or of a family the family table does not know, never blocks.

## Agents and telemetry

`togi mcp` serves the commands as MCP tools over stdio (`list_suites`, `validate`,
`run_suite`, `report`, `compare`, `rounds`, `verify`, `judge`, `calibrate` and the rest); each
returns the JSON the CLI's `--json` prints. For
Claude Code, the plugin in [plugins/claude-code](plugins/claude-code) registers that server and
adds a skill for validating, running, reading and verifying suites. Install togi with the `mcp`
extra, clone this repository and start `claude --plugin-dir <clone>/plugins/claude-code`. Set
`[telemetry] otlp_endpoint` to send run, trial and grade spans to an OpenTelemetry collector;
an unreachable collector costs one warning, never the run.

## Extend

Runners and graders are plugins discovered through Python entry points
(`togi.runners`, `togi.graders`). The built-in runners are `command`, `claude-cli`,
`claude-plugin` and `inspect` (an Inspect AI task, one epoch per trial). A package that declares one is picked up when it is
installed in the same environment.

## Help, security and license

Questions and bugs: GitHub issues. Security reports: see [SECURITY.md](SECURITY.md). Licensed
under the Apache License 2.0; see [LICENSE](LICENSE).
