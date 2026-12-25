# Architecture

togi is a small core with adapters at its edges. The adapters run trials with tools that
already exist; the core does the bookkeeping none of them does.

## Flow of one round

```mermaid
flowchart LR
    C[togi.toml] --> E[engine]
    S[suites and cases] --> A[admission]
    A --> E
    E --> AD[admission command]
    E --> W[sealed workspace]
    W --> R[runner adapter]
    R --> G[graders]
    G --> ST[(record store, hash-chained)]
    ST --> B[bounds and report]
    ST --> CMP[compare: keep, hold or revert]
```

1. The engine loads the config at call time and resolves each case's runner and graders.
2. Admission has already validated each case: its reference solution passes, its null and
   adversarial solutions fail for the intended reason, and a reviewer of another model family (or
   a human) found no unstated requirement.
3. Before each trial the engine runs the admission command (a host's load check, for example),
   checks free space, reserves the trial's budget cap, and builds a sealed workspace: a fresh
   clone of one pinned commit with no other refs and the eval assets removed.
4. The runner adapter runs the trial and returns paths to its output, never the content. An
   agent runner starts the agent inside a bubblewrap sandbox holding only the clone, a fresh
   `HOME` and declared read-only paths, and routes every shell the agent starts through a second
   bwrap layer that cannot read the model credential the agent process holds. When usage arrives
   the ledger replaces the reservation with the actual cost; an overshoot or a cost it cannot
   read fails the round.
5. Graders decide the outcome. Deterministic graders can block; model judges (`togi.judges`,
   contract section 13) stay advisory until a calibration policy allows them to block. The engine
   makes each judge call itself through the command runner's process path, reserving it on the
   round's ledger first, and settles the trial's own reservation before any grader runs. A
   pairwise judge sees both presentation orders with authorship hidden; disagreement is an
   advisory indeterminate.
6. The runner-owned writer appends one record per trial to an append-only, hash-chained file
   outside every trial workspace.
7. `report` states each case's pass count with the failure-rate bound it supports. `compare`
   (`togi.compare`) joins two runs case by case and refuses unless their comparability
   keys differ in exactly the declared candidate field. A case that went from always passing to
   failing holds the verdict until the comparison's preregistered confirmation plan settles it:
   fresh runs of both arms, launched through the same engine and ledger with the arms
   alternating, compared by Clopper-Pearson bounds, at most a fixed number of attempts. Waivers
   (`togi.waivers`) validate only for a listed human authority. A suite's negative control
   runs beside every candidate round and folds its verdict in; after a keep, configured clauses
   are ablated one at a time to find dead ones, and a keep with a dead clause stays provisional
   until the candidate without them keeps too.
8. Before any trial, each grader's anchor set (`togi.anchors`) must classify its known
   cases; the result goes into the comparability key, so a grader change that breaks its anchors
   makes the round not comparable.
9. `report --compare` (`togi.report`) renders the advisory markdown for a pull request
   from records only, and `rounds` counts the useful rounds that a nightly job waits on.

## Performance

Sealing dominates a deterministic suite: a guard case's own command runs in under half a second,
while sealing a large repository costs tens of seconds. A run therefore seals each (source,
commit) once into a template (`togi.seal.SealStore`). Each trial gets a copy of the
template's `.git` (one pack and a few small files), and git writes the work tree from the copied
index with parallel checkout; the copy is checked again before the trial starts.

The route was picked by timing the options alternately on one 34,155-file checkout (a 195 MB
pack and about 400 MB of work tree) on a 16-core host loaded throughout (load 47 to 83,
machine-contention verdict LOOK or HOLD):

| Per-trial preparation | Round 1 | Round 2 |
|---|---|---|
| Fresh sealed clone (fetch, checkout, purge, verify) | 83.9 s | 31.9 s |
| `cp -a` of the whole template | 137.5 s | 62.1 s |
| Copy `.git`, then `git checkout-index` | 4.3 s | 8.8 s |

Parallel checkout (`checkout.workers=0`) then cut the checkout step from 7.9, 5.5 and 11.4 s to
3.2, 2.5 and 5.1 s in three alternating pairs. A `git clone --local` of the template is not an
option: the template is shallow, so git ignores `--local` and the purged objects break the
transfer.

A ten-case `command` suite over that repository, one trial per case, all ten on one commit:

| Run | Host verdict (load) | Wall | First trial's preparation | Median later trial's |
|---|---|---|---|---|
| Fresh clone per trial | LOOK (52 to 55) | 562.7 s | 58.4 s | 57.1 s |
| Template and copies | LOOK (47 to 50) | 169.2 s | 51.9 s | 12.0 s |
| Template and copies, parallel checkout | HOLD (63 to 69) | 293.9 s | 121.3 s | 20.4 s |
| The same, one store per run, review fixes in | LOOK then HOLD (48 to 58) | 197.6 s | 109.1 s | 4.0 s |

Preparation here is the time between one trial's command ending and the next one's starting, so
it also holds the admission command (0.4 to 9 s on that host) and grading; each case's own
command took 0.23 to 0.26 s at the median. The first trial pays for the template, every later
one only for its copy. The last row ran after each run got its own store and every copy gained
its git-dir and inode checks; a single run still seals one template, so its cost is unchanged by
the per-run store. Four of the ten cases fail in every row for a reason in the suite, not the
engine (the sandbox's Python is older than the cases need).

## What is adopted and what is built

| Part | Adopted | Built here, and why |
|---|---|---|
| Trial execution for agents | Inspect AI (the `inspect` runner: a case's task, one epoch per trial), Claude Code's `claude plugin eval`, headless agent CLIs | Thin adapters only |
| Deterministic trials | Python `subprocess` | The `command` runner |
| Sandboxing | git (single-commit clones), bubblewrap, Claude Code's `CLAUDE_CODE_SHELL_PREFIX` | Orchestration: the trial sandbox around the agent, the shell guard around its shells, the negative probes |
| Records and schemas | pydantic v2, JSON Schema | The record fields, the hash chain |
| CLI | typer | Commands and exit codes |
| MCP server | the official `mcp` Python SDK (`MCPServer`, formerly FastMCP) | Tool wrappers over `togi.commands`, the module the CLI calls |
| Agent plugin | Claude Code plugins (manifest, skills, `.mcp.json`, `claude plugin eval`) | One skill and the server registration |
| Logs | structlog | Bound fields |
| Telemetry | OpenTelemetry API, SDK, batch span processor and OTLP/HTTP exporter; the GenAI semantic conventions' `gen_ai.request.model` | Span names and attributes, one warning on a failed export |
| Plugins | Python entry points | Two groups |
| Comparator, bounds, budget ledger, admission, calibration | none found that implements them | All of it: these are the gaps |
| Judge calls | Any model CLI behind a one-line JSON reply, launched by the command runner's process path | The protocol (orders, blinding, ids) and the ledger reservation per call |
| Agreement statistics | Gwet's AC1 as defined by Gwet; values cross-checked against the `irrCAC` package | A few lines in `togi.calibrate`, so no statistics dependency enters the core |

## Decisions behind keep or revert

Vocabulary blinding rests on one practitioner source (the pstack Eval playbook), so the word
list is exploratory: it stays enforced at admission and is to be revisited once rounds show
whether blinding changes outcomes or costs admissions. Matching is by whole token with simple
inflections; the substring match it replaced refused ordinary words such as `latest` for
`test`. The cost is that a derived word (`evaluation` for `eval`) no longer matches;
a project that wants it lists it.

Confirmation uses a preregistered fixed-N plan: the cases, trials per arm and maximum attempts
are recorded when a pair of arms first holds, every launched attempt counts, and each one-sided
bound is tested at `1 - (1 - confidence) / (2m)`, so the chance that a case with no real change
is confirmed in any of the `m` attempts stays within `1 - confidence`. A case clears only after
all `m` attempts complete. Before this, `compare --confirm` read the newest completed attempt,
so a caller could rerun it until a regression failed to confirm. A sequential test (Wald's SPRT,
or a group-sequential design with an alpha-spending function) was the alternative considered:
it would stop early on clear cases and spend fewer trials on average. Fixed-N was chosen because
the bounds comparison already in `togi.bounds` is not a likelihood-ratio statistic, so a
sequential design would need a second test and a spending schedule to preregister, while the
fixed plan reuses the shipped bounds and lets the budget ledger reserve one attempt's cost up
front. The bound is per case; across several suspected cases it is not adjusted. An attempt that
was launched and did not complete still uses its place in the plan, because stopping an attempt
early is itself a way to look at the data.

The plan and its attempts are keyed by the arms, not the run ids: a hash of the suite, split,
case set, normalized comparability key and each arm's value in the candidate dimension. Keyed by
run id, the cap could be reset by running the same candidate again under a new id. Each planned
case also stays suspected in every later comparison of those arms, since otherwise a rerun whose
discovery round happened to pass would drop the case without any confirmation.

A keep whose ablation finds a dead clause gets its own verdict, `keep-provisional`, so a consumer
reading only the verdict or the exit code (3) never sees a keep. A flag on `keep` was the
alternative considered.
The keep also stays provisional until every clause has a leave-one-out result, because a clause
with no result could still be dead. It becomes final when the reduced candidate, named by
`[ablation] reduced`, runs as a candidate round with its negative control and keeps against the
same baseline. The reduced candidate is one config value like the clauses' `without`, since the
dead clauses are known only after the ablation has run. The value is pinned to the arms when its
run first starts, so it cannot be swapped for another after a result is seen. togi cannot
check that the value really is the candidate without the dead clauses, only that it differs from
the candidate in the candidate dimension alone. A reduced candidate that confirms a regression
marks the dead clauses refuted, since the candidate turns out to need them.

## Trust boundaries

The candidate (the harness change and any agent that wrote it) never gets write access to cases,
graders, fixtures, anchors, the sealed split, the record store or the signing key. On a machine
where every process runs as one user, the record chain proves integrity against trial processes
only; promotion re-runs the deciding comparison from pinned commits until a separate signing
identity exists.

The loop-4 controls (`togi.integrity`, contract section 11) enforce that boundary at four
points:

1. Before a trial launches, a probe runs inside that trial's own bubblewrap sandbox, with its
   exact mounts, and tries to write every protected path and read the record store and every
   other sealed case. Any success, or a probe that cannot run, aborts the round before a grader
   runs and before a record is written. Every built-in runner launches through the same
   `sandbox.wrap`, the `command` runner included, and a host where bwrap cannot build a namespace
   refuses the round. The engine refuses a runner plugin that does not declare `reach_checked`;
   a plugin runs inside the engine's process, so that declaration guards against an omission,
   not against hostile plugin code, which could rewrite the records directly.
2. The runner signs each record (below), and `verify` refuses a missing, unknown or bad signature.
3. A fix diff that touches a protected path is refused, and a verdict cannot be recorded on it.
4. A fix ships only with a passing verdict on that exact diff (bound by the digest of its two
   trees) from a verifier that is not its author and is a human or another model family; with
   none it holds. It also holds until the author's launch, named by its digest, has a passing
   recorded reach check. The engine records and enforces both; the consumer launches the agents.

### Signing

The runner signs each record's `record_sha256` with Ed25519 through the `cryptography` package
(pyca), a core dependency. Options compared:

| Option | Fit | Upkeep | Chosen |
|---|---|---|---|
| Ed25519 via `cryptography` | In-process, one call per record, no extra binary; already in the lock file through `mcp` | pyca, released monthly | Yes |
| minisign | Needs the minisign binary on every host; one process per record | Small project, slow release cadence | No |
| `ssh-keygen -Y sign` | OpenSSH is on most hosts, but one process and a temporary file per record | OpenSSH | No |
| sigstore | Keyless signing needs an OIDC identity and network access per signature; built for release artifacts | Active | No |

The key is 32 raw bytes, hex-encoded in `<records_dir>/keys/runner.key` (mode 0600), created by
the first signed append; `records_dir` already resolves outside the repository and every trial
mount, and the reach check proves no trial can read it. `keys/writers/<writer_id>.pub` lists every
key this store has signed with, so a rotated key's older records still verify. Records written
before signing carry no signature and `verify` refuses them like any other unsigned record: the
signature is what the chain's integrity claim rests on, and a re-run regenerates the records.

### Secret scanning of traces

`togi.traces` keeps allowlisted transcript fields and hashes the rest; every kept value is
scanned with detect-secrets (Yelp), in the optional `traces` extra. Options compared:

| Option | Licence | Fit | Upkeep | Chosen |
|---|---|---|---|---|
| detect-secrets | Apache-2.0 | A Python library with an in-process `scan_line`; installs with uv | Releases slowed (1.5 in 2024) but the plugin set covers the common credential formats | Yes |
| gitleaks | MIT | The most active rule set, but a Go binary with no Python package; every host would need it on PATH | Very active | No |
| trufflehog | AGPL-3.0 | Verifies found secrets against live services over the network; licence and network use both conflict with a library that must not call out | Active | No |

The reader turns off detect-secrets' verification filter, so scanning never makes a network call.
A missing extra refuses the read (exit 2) before the transcript is opened.

## Front ends

The CLI (`togi.cli`) and the MCP server (`togi.mcp_server`, extra `mcp`) are two
front ends over one module, `togi.commands`: each command loads the config at call time,
calls the engine and returns the payload that `--json` prints and the tool returns. The Claude
Code plugin in `plugins/claude-code/` registers the MCP server and carries a skill that tells an
agent the order of operations (validate, run, report, compare, verify). Optional extras (`mcp`, `otel`,
`inspect`) are imported only by the code that needs them, and a missing one is refused with the
install line.

## Planned v0.4 Wave 1 upgrades

The next release wave adds four focused extensions to the core above while keeping containers
(Inspect AI), paired real/test twins, and reinforcement-learning exports deferred until a named
suite requires them:

1. **Paired repeated-trial comparison (`togi.compare`, `togi.bounds`, `togi.report`):** one
   default suite-level comparator based on paired task-level differences with clustered standard
   errors and a two-sided Student-t interval (`alpha = 0.05`, `df = N - 1`) across repeated runs
   of the same task, preserving the existing per-case regression gate, plus `pass^k` and
   intraclass correlation (`ICC`, `N/A` on zero variance) when `k >= 2`. When `N < 10` or
   `Var(d_bar) == 0`, `compare` selects one deterministic fallback: an exact paired sign-flip
   permutation test over the task differences `d_i`.
2. **Calibrated binary-rubric judges (`togi.judges`, `togi.calibrate`):** enforce binary
   rubric checklists (essential, important, optional, pitfall), rationale-first scoring, and
   order-swapped pairwise comparison with authorship hidden, reporting bias-corrected pass rates
   against held-out hand-labelled anchor sets.
3. **Active integrity and budget-matched ratcheting (`togi.integrity`, `togi.records`, `togi.compare`):**
   record rule-breaking counts beside pass/fail, support contradiction-trap cases where passing
   indicates test exploitation, enforce matched token/tool budgets between baseline and candidate,
   and log every candidate attempt immutably (no best-of-N retraction). Borrowed anomaly thresholds
   remain advisory until calibrated against each suite's own empirical run distribution.
4. **Skill activation and uplift reporting (`togi.runners.claude_plugin`, `togi.report`):**
   compare passive context against active skill delivery (`--baseline`) and report trigger
   precision, recall, and F1 (including negative-trigger controls) over subscription-backed CLI
   runners.
