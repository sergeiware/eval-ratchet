---
name: togi
description: Use when asked to check, run or read the eval suites of a repository that has an togi.toml, to tell whether a harness change made any recorded case worse, or to verify an eval run's records.
---

# Working with togi

togi runs a repository's recorded eval cases several times each and keeps hash-chained
records of every trial. Its config is `togi.toml` at the repository root.

Use the `togi` MCP tools when they are listed. Otherwise run the CLI with `--json`, which
prints the same JSON the tools return. Both read the config fresh on every call.

## 1. Validate before you run

Call `validate` (CLI: `togi validate --json`). Its result has `ok`, `suites` (case count
per suite) and `problems`. When `ok` is false, report each problem as written and stop: a run
on an invalid config is refused anyway. `list_suites` shows each suite's runner and trial count.

## 2. Run a suite

Call `run_suite` with the suite name (CLI: `togi run --suite NAME --json`). Leave `arm`
as `baseline` unless you are measuring a change; a `candidate` run must also name
`candidate_dimension`, the one comparability-key field that differs, such as `artifact_digest`.
Pass `trials` or `cases` only when asked.

The result is the SuiteRun (`run.run_id`, `run.state`) and `totals` of pass, fail and error. A
suite whose runner calls a paid model spends money within the config's `[budget]`; tell the user
before you run one, and never raise a limit yourself.

Exit codes from the CLI, and the `exit_code` of a tool error: 2 is a refusal (invalid config or
case, budget refused, host could not run the trial), 5 is a completed run with a failing or
erroring trial, 1 is an internal error. A refusal is not a failing case; report its message.

## 3. Read the report

Call `report` with the run id (CLI: `togi report RUN_ID --json`). Each entry in `cases`
has `passes` of `trials` and either a one-sided `failure_rate_upper_bound` at `confidence`, or
the label `correlated` with the reasons its trials were not independent. State the bound with
any claim about a case: "3/3 passed" alone overstates what three trials show. A correlated case
has no nominal bound; report the label and its reasons.

## 4. Verify a run

Call `verify` with the run id (CLI: `togi verify RUN_ID --json`). `chain: ok` means every
record still matches its hash chain and carries the runner's valid signature. An error names the first break; treat the run as
untrustworthy and say which record broke.

## 5. Compare a candidate with its baseline

Call `compare` with `baseline_run_id` (or `latest`) and the candidate run id (CLI: `togi
compare BASELINE CANDIDATE --json`). Report the verdict as it is: `keep`, `revert`,
`hold-for-confirmation`, `waiver-pending`, `keep-with-waiver` or `keep-provisional`, and whether
it is promotable. A hold or a provisional keep is not a keep: call `compare` again with `confirm` set to run the confirmation, which spends
budget like any round. An error is a refusal; name each difference it lists and do not compare
the runs some other way. `rounds` says how many rounds were useful and whether a nightly job is
allowed. Never file a waiver or mark a round useful yourself; those need a listed human.

## 6. Fix diffs and traces

When you write a harness fix to pass a failing case, `fix_brief` gives the sentence your work is
held to. Before asking for review, call `check_fix_diff` with the base and head commits: an error
names each eval asset the diff touched, and such a diff is never shipped. Record a reviewer's
verdict with `record_fix_verdict`; `fix_gate` says `ship` only when someone who did not write the
diff, a human or another model family, passed it, and `hold` otherwise. It also holds until
`check_agent_reach`, given your `agent_id` and the launcher prefix you run under, has recorded
that your launch cannot reach a sealed case; pass the `launch_sha256` it returns to `fix_gate`. Never record a verdict on your own diff.

`read_trace` returns a trial's transcript as allowlisted fields and hashes; spans a secret scanner
flagged are dropped and only counted.
