"""The seven versioned result records (contract section 5).

Each model forbids unknown fields, so a record carrying, say, transcript content under a new key is
rejected on load rather than stored.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from togi.errors import Refusal

SCHEMA_VERSION = 1
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
DETAIL_MAX = 500
TRACE_REF_MAX = 1024
_TRACE_REF = re.compile(r"^(?:sha256:[0-9a-f]{64}|[^\s\x00]+)$")

NON_PROMOTABLE_VERDICTS = (
    "revert",
    "hold-for-confirmation",
    "waiver-pending",
    "keep-provisional",
    "advisory",
)


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = SCHEMA_VERSION


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# EvalCase -------------------------------------------------------------------------------------


class Author(Strict):
    id: str = Field(min_length=1)
    kind: Literal["human", "agent"]
    family: str | None = None

    @model_validator(mode="after")
    def _agent_has_family(self) -> Author:
        if self.kind == "agent" and not self.family:
            raise ValueError("an agent author must name its model family")
        return self


class Origin(Strict):
    type: Literal["bug", "lesson", "held", "escape"]
    ref: str = Field(min_length=1)


class Workspace(Strict):
    fixture: str | None = None
    repo: str | None = None
    commit: str | None = None
    paths: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _one_form(self) -> Workspace:
        if self.paths and self.repo is None:
            raise ValueError("workspace.paths applies only to a {repo, commit} workspace")
        for rel in self.paths:
            if not rel or rel.startswith("/") or ".." in rel.split("/"):
                raise ValueError(f"workspace.paths entry {rel!r} escapes the workspace")
        if self.fixture is not None and (self.repo is not None or self.commit is not None):
            raise ValueError("workspace is either {fixture} or {repo, commit}, not both")
        if self.fixture is None and (self.repo is None or self.commit is None):
            raise ValueError("workspace needs fixture, or both repo and commit")
        return self


class GraderSpec(Strict):
    type: str = Field(min_length=1)
    spec: dict[str, Any] = Field(default_factory=dict)
    blocking: bool = True


class CommandSpec(Strict):
    argv: list[str] = Field(min_length=1)
    stdin_file: str | None = None
    cwd: str | None = None
    env: list[str] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)  # executables the trial's PATH must hold


PAID_PLUGIN_GRADERS = ("llm", "baseline")


class PluginSpec(Strict):
    """A `claude-plugin` case: where the plugin sits in the clone and the runner's own graders."""

    path: str = "."
    graders: list[dict[str, Any]] = Field(min_length=1)

    @field_validator("graders")
    @classmethod
    def _free_graders(cls, graders: list[dict[str, Any]]) -> list[dict[str, Any]]:
        paid = [g.get("type") for g in graders if g.get("type") in PAID_PLUGIN_GRADERS]
        if paid:
            raise ValueError(f"paid plugin graders {paid} are not budgeted by the ledger")
        return graders


class InspectSpec(Strict):
    """An `inspect` case: the Inspect AI task to run and the one sample it is scored on."""

    task: str = Field(min_length=1)  # "<file>.py[@name]" beside case.toml, or a registry name
    task_args: dict[str, Any] = Field(default_factory=dict)
    sample_id: str | int | None = None


class AdversarialResult(Strict):
    id: str
    expected_failure: str
    observed_failure: str | None


class TaskValidityReview(Strict):
    reviewer: str = Field(min_length=1)
    reviewer_kind: Literal["human", "agent"]
    reviewer_family: str | None = None
    rubric_version: str
    no_unstated_requirements: bool
    reviewed_at: datetime


class Validation(Strict):
    reference_passes: bool
    null_fails: bool
    adversarial_solutions: list[AdversarialResult] = Field(default_factory=list)
    task_validity_review: TaskValidityReview | None = None
    validated_at: datetime


class EvalCase(Record):
    case_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    suite: str
    kind: Literal["capability", "regression"]
    split: Literal["development", "sealed"]
    summary_id: str | None = None
    summary: str = ""
    runner: str | None = None
    author: Author
    origin: Origin
    prompt: str
    workspace: Workspace
    grants: list[str] = Field(default_factory=list)
    graders: list[GraderSpec] = Field(min_length=1)
    command: CommandSpec | None = None
    plugin: PluginSpec | None = None
    inspect: InspectSpec | None = None
    vocabulary_exempt: list[str] = Field(default_factory=list)
    validation: Validation | None = None


# SuiteRun -------------------------------------------------------------------------------------


class SuiteRun(Record):
    run_id: str
    suite: str
    arm: Literal["baseline", "candidate"]
    plugin_arm: Literal["with", "without"] | None = None
    split: Literal["development", "sealed"]
    candidate_dimension: str | None
    case_set_sha256: Sha256
    trial_count: int = Field(ge=1)
    # The cases the run was launched over, fixed at run start: `compare` refuses a run with no
    # records for one of them, so a case dropped from both arms is never silently left out.
    case_ids: list[str] = Field(min_length=1)
    member_record_ids: list[str]
    normalized_key_sha256: str | None
    state: Literal["running", "complete", "kept", "reverted", "invalid"]
    started_at: datetime
    ended_at: datetime | None = None
    solved_cases: int = Field(default=0, ge=0)
    cost_per_solved_case_usd: float | None = Field(default=None, ge=0)
    wall_seconds_per_solved_case: float | None = Field(default=None, ge=0)
    # Why the run exists: a round a consumer started, a run `compare` launched for a
    # comparison (its fresh confirmation of both arms, or one clause's ablation), or an arm
    # `verify --rerun` re-executed from its pinned commit.
    purpose: Literal["round", "confirmation", "ablation", "rerun"] = "round"
    comparison_id: str | None = None
    negative_control_run_id: str | None = None  # the control suite's run for this candidate
    ablation_clause: str | None = None  # for an ablation run: the clause it leaves out
    # For a confirmation run: the one `--confirm` launch it came from, shared by both arms, so
    # arms from two attempts never pair.
    confirmation_attempt: str | None = None
    control_of: str | None = None  # for a no-plugin arm (`<run_id>-without`): its with-arm run
    # For a confirmation or ablation run: the arms key of the comparison it serves. For a
    # reduced candidate, `reduction_of`: the arms key whose dead clauses it leaves out.
    arms_key: str | None = None
    reduction_of: str | None = None
    # A draft run (`run --draft`) ran cases admission has not admitted: no comparison,
    # re-run, round count or calibration accepts it. Every record repeats the flag inside its
    # signed digest, so clearing it here does not make the run comparable.
    draft: bool = False
    # A run of an advisory suite (`[[suites]] advisory = true`): it is reported, and its
    # comparison is `advisory`, never keep, revert or promotable. Its records repeat the flag.
    advisory: bool = False


# RoundRecord ----------------------------------------------------------------------------------


class Dependence(Strict):
    seed: int | None
    order_index: int | None
    host: str | None
    time_bucket: str | None
    provider_cache_state: str | None
    process_id: int | None
    dependent_group: str | None


class ComparabilityKey(Strict):
    """Every field is required. Null means "not applicable to this runner", never "omitted"."""

    agent_model: str | None
    effort: str | None
    harness_commit: str | None
    context_generation: str | None
    artifact_digest: str | None
    grants_digest: Sha256
    resource_limits: dict[str, Any]
    judge_id: str | None
    case_set_sha256: Sha256
    anchor_set_version: str | None
    seal_tier: Literal["score", "block"]


KEY_FIELDS = tuple(ComparabilityKey.model_fields)


ADMISSION_OUTPUT_MAX = 1000


class AdmissionReading(Strict):
    exit_code: int
    output: str = Field(max_length=ADMISSION_OUTPUT_MAX)


class RestoredPath(Strict):
    path: str = Field(min_length=1)  # relative to the trial's clone
    sha256: Sha256  # of the bytes written there from the pinned commit (a link: its target)


class GraderResult(Strict):
    type: str
    passed: bool | None
    blocking: bool
    # The grader's kind, stamped by the engine from the grader itself: false for a model judge,
    # whether or not a calibration lets it block.
    deterministic: bool = False
    detail: str = Field(default="", max_length=DETAIL_MAX)
    judge_id: str | None = None
    judge_family: str | None = None
    pair_id: str | None = None
    presentation_order: int | None = None
    # A model judge of the case author's family: its verdict is recorded and never blocks.
    same_family: bool | None = None
    # The digest a calibration label names this judged item by (criterion and responses).
    item_sha256: Sha256 | None = None
    # The protected files the engine restored in the clone from the pinned commit before this
    # grader read it (contract section 4.1); empty when it does not read the clone.
    restored_paths: list[RestoredPath] = Field(default_factory=list)
    # A best-effort hint drawn from a `command` grader's argv words only: paths they name that
    # exist at the pinned commit but no `[integrity] protected_paths` entry covers, so the trial
    # could have rewritten them. A file a script sources or imports never shows here;
    # `protected_paths` is the author's declared dependency closure and must list it.
    unprotected_paths: list[str] = Field(default_factory=list)


class RoundRecord(Record):
    record_id: str
    run_id: str
    arm: Literal["baseline", "candidate"]
    plugin_arm: Literal["with", "without"] | None = None
    case_id: str
    trial: int = Field(ge=1)
    invocation_id: str
    writer_id: str | None = None
    author_family: str | None
    seal_tier: Literal["score", "block"]
    dependence: Dependence
    comparability_key: ComparabilityKey
    outcome: Literal["pass", "fail", "error"]
    grader_results: list[GraderResult]
    trace_ref: str | None
    cost_usd: float | None = Field(ge=0)
    wall_seconds: float = Field(ge=0)
    admission: AdmissionReading | None
    started_at: datetime
    ended_at: datetime
    previous_record_sha256: Sha256
    record_sha256: Sha256
    signature: str | None = None
    # Copied from the SuiteRun and covered by record_sha256 and the signature, so neither flag
    # can be cleared without `verify` refusing the run.
    draft: bool = False
    advisory: bool = False

    @field_validator("trace_ref")
    @classmethod
    def _trace_ref_is_a_reference(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if len(value) > TRACE_REF_MAX or not _TRACE_REF.match(value):
            raise ValueError("trace_ref must be a path or a sha256 hash, never content")
        return value

    @model_validator(mode="after")
    def _tier_matches_key(self) -> RoundRecord:
        if self.seal_tier != self.comparability_key.seal_tier:
            raise ValueError("seal_tier differs from comparability_key.seal_tier")
        return self

    @model_serializer(mode="wrap")
    def _flags_only_when_set(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A record that is neither draft nor advisory serializes, and so is digested and
        signed, exactly as one 0.2.2 wrote without the two fields."""
        data = handler(self)
        for flag in ("draft", "advisory"):
            if data.get(flag) is False:
                del data[flag]
        return data


# Comparison -----------------------------------------------------------------------------------


class ArmCounts(Strict):
    baseline_passes: int = Field(ge=0)
    baseline_trials: int = Field(ge=0)
    candidate_passes: int = Field(ge=0)
    candidate_trials: int = Field(ge=0)


class CaseCounts(ArmCounts):
    case_id: str
    # For a regression or improvement: `suspected` from the discovery round, then `confirmed`
    # or `not-confirmed` by the fresh confirmation run, whose counts are in `confirmation`.
    status: Literal["suspected", "confirmed", "not-confirmed"] | None = None
    confirmation: ArmCounts | None = None


class NegativeControl(Strict):
    suite: str
    comparison_id: str
    run_ids: list[str]  # [baseline, candidate] of the control suite
    verdict: str


class AblationEntry(Strict):
    clause_id: str
    run_id: str | None  # null until the leave-one-out run exists
    verdict_changed: bool | None  # false: removing the clause changed no case verdict (dead)
    changed_case_ids: list[str] = Field(default_factory=list)
    # The reduced candidate's comparison when it confirmed a regression: the clause is not dead.
    refuted_by: str | None


class ConfirmationPlan(Strict):
    """Fixed for an arms key when a comparison first finds a suspected case; a later config
    change, or a rerun of either arm, leaves it. A case suspected later is appended, and every
    planned case stays suspected in each later comparison of the same arms until it settles.

    Each attempt runs `trials_per_arm` trials of both arms over the unsettled cases and compares
    one-sided Clopper-Pearson bounds at `bound_confidence`, which is `1 - (1 - confidence) / (2 *
    max_attempts)`: the two bounds of every allowed attempt share the error budget, so a case with
    no real change is confirmed in any attempt with probability at most `1 - confidence`.
    """

    arms_key: str
    regression_case_ids: list[str]
    improvement_case_ids: list[str]
    trials_per_arm: int = Field(ge=1)
    max_attempts: int = Field(ge=1)
    confidence: float = Field(gt=0, lt=1)
    bound_confidence: float = Field(gt=0, lt=1)
    planned_at: datetime

    @model_validator(mode="after")
    def _some_case(self) -> ConfirmationPlan:
        if not (self.regression_case_ids or self.improvement_case_ids):
            raise ValueError("a confirmation plan names at least one case")
        return self

    @property
    def case_ids(self) -> list[str]:
        return sorted({*self.regression_case_ids, *self.improvement_case_ids})


class ReductionPin(Strict):
    """The reduced candidate an arms key committed to when its reduction first ran; a later
    `[ablation] reduced` that differs is refused."""

    arms_key: str
    dead_clause_ids: list[str]
    value: str  # as configured: a commit-ish or an artifact digest
    launch_value: str | None  # the candidate-dimension value its runs record
    pinned_at: datetime


class Reduction(Strict):
    """A keep with dead clauses is provisional until the candidate without them keeps too."""

    dead_clause_ids: list[str]
    value: str | None  # `[ablation] reduced`, or the pinned value; null when neither is set
    run_id: str | None
    comparison_id: str | None
    verdict: str | None


class Comparison(Record):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "if": {
                "properties": {"verdict": {"enum": list(NON_PROMOTABLE_VERDICTS)}},
                "required": ["verdict"],
            },
            "then": {"properties": {"promotable": {"const": False}}},
        },
    )

    baseline_run_id: str
    candidate_run_id: str
    candidate_dimension: str
    key_diff: list[str]
    regressions: list[CaseCounts] = Field(default_factory=list)
    improvements: list[CaseCounts] = Field(default_factory=list)
    unchanged: list[CaseCounts] = Field(default_factory=list)
    changed_not_decisive: list[CaseCounts] = Field(default_factory=list)
    confirmation_run_ids: list[str] = Field(default_factory=list)
    # Identity of the two arms across reruns of either (`compare.arms_key`); the confirmation
    # plan, its attempts, the ablation runs and the reduction are keyed by it.
    arms_key: str
    verdict: Literal[
        "keep",
        "revert",
        "hold-for-confirmation",
        "waiver-pending",
        "keep-with-waiver",
        "keep-provisional",
        "advisory",
    ]
    promotable: bool
    waiver_ref: str | None = None
    review_outcome: Literal["upheld", "overturned", "unreviewed"] | None = None
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    comparison_id: str | None = None
    split: Literal["development", "sealed"] | None = None
    compared_at: datetime | None = None
    # What stopped a launch this comparison asked for (a refused confirmation run, say); the
    # verdict stands on what was recorded before it.
    refusals: list[str] = Field(default_factory=list)
    # Why each waiver filed for this comparison does not validate.
    waiver_problems: list[str] = Field(default_factory=list)
    negative_control: NegativeControl | None = None
    ablation: list[AblationEntry] | None = None  # null: no ablation applies
    # The preregistered confirmation (null: no case was ever suspected), and the `--confirm`
    # attempts it has used, in launch order. Required, so a comparison an older togi
    # wrote does not load.
    confirmation_plan: ConfirmationPlan | None
    confirmation_attempts: list[str]
    reduction: Reduction | None  # null: the ablation found no dead clause, or none ran
    # A round is useful when it surfaced a confirmed regression or improvement, here or in its
    # negative control, or a listed human recorded that it informed a decision.
    useful: bool = False
    marked_useful_by: str | None = None
    marked_useful_at: datetime | None = None
    marked_useful_reason: str | None = None

    @model_validator(mode="after")
    def _non_promotable(self) -> Comparison:
        if self.promotable and self.verdict in NON_PROMOTABLE_VERDICTS:
            raise ValueError(f"verdict {self.verdict!r} is never promotable")
        return self


class ComparisonRefusal(Record):
    """A comparison `compare` refused: no verdict exists for the pair while this stands."""

    comparison_id: str
    baseline_run_id: str | None
    candidate_run_id: str
    error: str
    exit_code: int
    differences: list[str] = Field(default_factory=list)
    refused_at: datetime


class PromotionRefused(Refusal):
    pass


def require_promotable(*comparisons: Comparison) -> None:
    """Raise PromotionRefused unless every comparison of one candidate allows promotion.

    Pass all of them: the development split's and the sealed split's. A confirmed regression on
    either makes its comparison non-promotable, whatever the other one says.
    """
    if not comparisons:
        raise PromotionRefused("no comparison given")
    for comparison in comparisons:
        if comparison.verdict in NON_PROMOTABLE_VERDICTS or not comparison.promotable:
            where = f" on the {comparison.split} split" if comparison.split else ""
            raise PromotionRefused(
                f"comparison {comparison.comparison_id or comparison.candidate_run_id}{where}: "
                f"verdict {comparison.verdict!r} does not allow promotion"
            )


# WaiverRecord, BudgetLedger, JudgeCalibration -------------------------------------------------


class WaiverRecord(Record):
    waiver_id: str
    baseline_run_id: str
    candidate_run_id: str
    case_ids: list[str] = Field(min_length=1)
    evidence_refs: list[str]
    scope: str
    expires_at: datetime
    authorized_by: str
    authority_ref: str


class LedgerEntry(Strict):
    call_or_trial_id: str
    reserved_usd: float = Field(ge=0)
    actual_usd: float | None = Field(default=None, ge=0)
    overshoot_usd: float | None = Field(default=None, ge=0)
    state: Literal["reserved", "settled", "overshoot", "refused"]


class BudgetLedger(Record):
    ledger_id: str
    round_id: str
    soft_limit_usd: float = Field(ge=0)
    hard_limit_usd: float = Field(ge=0)
    limit_source: str = Field(min_length=1)
    entries: list[LedgerEntry] = Field(default_factory=list)


class JudgeCalibration(Record):
    judge_id: str
    label_set_sha256: Sha256
    tp: int = Field(ge=0)
    fp: int = Field(ge=0)
    tn: int = Field(ge=0)
    fn: int = Field(ge=0)
    tpr: float | None
    tnr: float | None
    gwet_ac1: float | None
    reviewer_ceiling_ac1: float | None
    test_retest_ac1: float | None
    sample_size: int = Field(ge=0)
    confidence_bounds: dict[str, Any]
    anchor_set_version: str
    anchor_pass: bool
    blocking_policy_ref: str | None
    measured_at: datetime
    # The verified runs whose engine-recorded judge results it was scored from; empty for a
    # report scored from a verdicts file, which is never stored.
    run_ids: list[str]
    writer_id: str | None = None  # set, with the signature, by the store that writes it
    signature: str | None = None


class JudgePolicyApproval(Record):
    """A listed human's approval of one blocking policy: its `policy_ref`, the confidence and
    the exact floors, bound by `policy_sha256`."""

    policy_ref: str = Field(min_length=1)
    policy_sha256: Sha256
    confidence: float
    floors: dict[str, Any]
    approved_by: str = Field(min_length=1)
    approved_at: datetime


class VerifierVerdict(Record):
    """A second verifier's verdict on a loop-4 fix diff, bound to the diff by its digest."""

    verdict_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    diff_sha256: Sha256
    base_commit: str
    head_commit: str
    author_id: str = Field(min_length=1)
    author_family: str = Field(min_length=1)
    verifier_id: str = Field(min_length=1)
    verifier_kind: Literal["human", "agent"]
    verifier_family: str | None = None
    verdict: Literal["pass", "fail"]
    detail: str = Field(default="", max_length=DETAIL_MAX)
    recorded_at: datetime

    @model_validator(mode="after")
    def _agent_has_family(self) -> VerifierVerdict:
        if self.verifier_kind == "agent" and not self.verifier_family:
            raise ValueError("an agent verifier must name its model family")
        return self


class ReachResult(Record):
    """One `fix reach` probe of the launch an analysis or fix agent runs under."""

    result_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    agent_id: str = Field(min_length=1)
    prefix: list[str]
    launch_sha256: Sha256  # the canonical JSON of `prefix`; the gate names the launch by it
    protected_sha256: Sha256  # the protected set probed; a changed set needs a new probe
    passed: bool
    reason: str = Field(default="", max_length=DETAIL_MAX)
    recorded_at: datetime


RECORDS: dict[str, type[Record]] = {
    "eval_case": EvalCase,
    "suite_run": SuiteRun,
    "round_record": RoundRecord,
    "comparison": Comparison,
    "comparison_refusal": ComparisonRefusal,
    "waiver_record": WaiverRecord,
    "budget_ledger": BudgetLedger,
    "judge_calibration": JudgeCalibration,
    "judge_policy_approval": JudgePolicyApproval,
    "verifier_verdict": VerifierVerdict,
    "reach_result": ReachResult,
}


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record_digest(payload: dict[str, Any]) -> str:
    """SHA-256 of a record's canonical JSON with record_sha256 and signature omitted."""
    body = {k: v for k, v in payload.items() if k not in ("record_sha256", "signature")}
    return sha256_text(canonical_json(body))


def json_schema(name: str) -> dict[str, Any]:
    return RECORDS[name].model_json_schema()
