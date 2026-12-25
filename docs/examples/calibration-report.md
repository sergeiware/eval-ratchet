# Example calibration report

This is what `togi calibrate` prints for the fixture label set in
`tests/fixtures/calibration/`: 33 label lines from two labellers over 19 units, and 20 verdicts
from one judge. The JSON form of the same report, from `--json`, is
`tests/fixtures/calibration/report.json`. A test reruns the command on the fixture and fails
when either file drifts from what it prints.

```shell
togi calibrate judge-0123456789abcdef \
  --labels tests/fixtures/calibration/labels.jsonl \
  --verdicts tests/fixtures/calibration/verdicts.jsonl
```

```text
calibration of judge-0123456789abcdef on label set ec9b66c38fb5
  units 19 from 33 labels: scored 16 (each pair once), indeterminate 1; excluded: no judge verdict 1, sampled negative the judge did not pass 1
  confusion (positive = fail): tp 6, fp 1, tn 7, fn 2
  TPR 0.750 (one-sided lower bound 0.400 at 95%), TNR 0.875 (lower bound 0.529)
  Gwet's AC1 0.626; reviewer ceiling 0.754 over 8 shared units; test-retest 0.529 over 4 re-labelled anchors
  anchor items: all classified (sha256:3d3b3c79db10)
  false-revert rate: 0 overturned of 0 reviewed reverts (none), sample size 0
  proposed floors: sample size 16, 8 positives, 8 negatives, TPR floor 0.400, TNR floor 0.529 at 95%
    a proposal sized by this evidence; no judge blocks until [judges] policy_ref names an approved policy and the judge meets its floors
  source: a verdicts file; not stored, so it cannot let the judge block
  blocking: refused
    - [judges] policy_ref is empty: no blocking policy is approved
    - [judges] label_set is empty: there is no current label set
```

How to read it:

- `fail` is the positive class, the verdict a blocking judge acts on. TPR is the share of the
  units a human failed that the judge failed too; TNR the share a human passed that it passed.
- A pair counts once. Its verdict is the one both presentation orders gave; when they disagree
  the unit is indeterminate, counted and not scored.
- A sampled negative enters only when the judge passed it; one the judge failed is excluded.
- The reviewer ceiling is the AC1 of the two labellers on the units both labelled. The
  test-retest figure is one labeller's AC1 with their own re-labelling of the anchor items.
- The proposed floors are what this evidence supports: the one-sided Clopper-Pearson lower
  bounds on TPR and TNR at `[judges] confidence`, with the sample size and class split. They are
  a proposal. A judge blocks only once `[judges] policy_ref` names an approved policy, the judge
  has a calibration on the current label set and that calibration meets the policy's floors.
- The fixture's verdicts come from a file, so the report is printed and nothing is stored. Only
  `--run RUN_ID`, the judge results the engine recorded in verified runs, writes the signed
  calibration that can let a judge block.
- The false-revert rate is overturned reverts over reviewed reverts in the regression suites,
  from the reviews `togi review-revert` records. This project has none yet.
