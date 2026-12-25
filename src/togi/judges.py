"""Model judges: judge ids and the blind, both-orders protocol (design T-3.1 and T-3.3).

A judge id is a digest of what decides a judge's verdicts: its prompt text, its model id, its
grading parameters and its effective invocation (the command's argv, the bytes of the files it
names, the input limit and the environment names passed), together with the framing text the
engine wraps around every prompt. Change any of them and the id changes, so a calibration or a
comparison never carries over to a judge that is not the one measured. Only the judge's family,
its timeout and the environment's values stay out of the id.

The engine makes every judge call itself, through the command runner's process path and the
round's budget ledger: each call is reserved with `Ledger.reserve_call` before it starts and
settled from the cost the judge reports. A judge reads only its instructions, the criterion and
the responses, never who wrote them or which arm they came from. A pairwise grade runs in both
presentation orders, once each; when the orders agree their verdict stands, when they disagree
the result is indeterminate and advisory, and nothing is retried. A judge of the author's model
family is marked same-family and stays advisory.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from togi import families
from togi.budget import Ledger, call_worst_case_usd, require_limits
from togi.config import Config, JudgeModel
from togi.errors import BudgetRefused, ConfigError, Refusal
from togi.protocols import TrialResult, TrialWorkspace
from togi.records import (
    EvalCase,
    GraderResult,
    GraderSpec,
    JudgeCalibration,
    JudgePolicyApproval,
    canonical_json,
    sha256_text,
)
from togi.runners.command import run_process, trial_env
from togi.store import Store

JUDGE_TYPE = "llm"
POINTWISE = (
    "{instructions}\n\nCriterion: {criterion}\n\nResponse:\n<<<\n{first}\n>>>\n\n"
    "Does the response meet the criterion? Reply with the verdict pass or fail.\n"
)
PAIRWISE = (
    "{instructions}\n\nCriterion: {criterion}\n\nResponse 1:\n<<<\n{first}\n>>>\n\n"
    "Response 2:\n<<<\n{second}\n>>>\n\n"
    "Which response meets the criterion better? Reply with the verdict first or second.\n"
)


def judge_id(
    prompt: str,
    model: str,
    params: dict[str, Any] | None = None,
    invocation: dict[str, Any] | None = None,
) -> str:
    """`judge-<16 hex>` over the prompt text, the model id, the grading parameters, the
    effective invocation (`invocation(...)`) and the engine's framing templates."""
    body = {
        "prompt": prompt,
        "model": model,
        "params": params or {},
        "invocation": invocation or {},
        "templates": [POINTWISE, PAIRWISE],
    }
    return "judge-" + sha256_text(canonical_json(body))[:16]


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def invocation(judge: JudgeModel) -> dict[str, Any]:
    """What reaches the model besides the prompt: the argv, the digest of every file it names
    (the executable as PATH resolves it, and each absolute path argument), the input limit,
    which decides what is sent, and the names (never values) of the environment passed."""
    files: dict[str, str] = {}
    for i, arg in enumerate(judge.command):
        found = shutil.which(arg) if i == 0 else None
        path = Path(found or arg)
        if (found or path.is_absolute()) and path.is_file():
            files[arg] = _file_sha256(path.resolve())
    return {
        "argv": list(judge.command),
        "files": files,
        "max_input_tokens": judge.max_input_tokens,
        "pass_env": sorted(judge.pass_env),
    }


def prompt_text(cfg: Config, name: str) -> str:
    path = cfg.judge_prompt_path(name)
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"judge {name!r}: prompt_file {path} cannot be read: {exc}") from exc


def configured_id(cfg: Config, name: str) -> str:
    """The judge id of a configured judge, from its prompt file and the files its command
    names as they read now."""
    judge = cfg.judge(name)
    params = {**judge.params, "max_output_tokens": judge.max_output_tokens}
    return judge_id(prompt_text(cfg, name), judge.model, params, invocation(judge))


# The protocol ------------------------------------------------------------------------------


class JudgeSpec(BaseModel):
    """An `llm` grader's spec in case.toml."""

    model_config = ConfigDict(extra="forbid")

    judge: str = Field(min_length=1)  # a judge under [judges.models]
    criterion: str = Field(min_length=1, max_length=500)  # one atomic, binary criterion
    target: Literal["stdout", "stderr", "file"] = "stdout"
    path: str | None = None  # for target = "file": a path in the clone
    # A file beside case.toml the response is compared with, pairwise in both orders.
    reference: str | None = None

    @model_validator(mode="after")
    def _path_for_file(self) -> JudgeSpec:
        if (self.target == "file") != (self.path is not None):
            raise ValueError("path is required for target 'file' and only for it")
        if self.reference is not None:
            ref = PurePosixPath(self.reference)
            if ref.is_absolute() or ".." in ref.parts or "\\" in self.reference:
                raise ValueError("reference must be a relative path inside the case directory")
        return self


def reference_path(case_dir: Path, reference: str) -> Path | None:
    """The reference file with its symlinks resolved; None unless it is a regular file strictly
    inside the case directory, so the judge is never sent any other file on the host."""
    root = case_dir.resolve()
    target = (root / reference).resolve()
    if target == root or not target.is_relative_to(root) or not target.is_file():
        return None
    return target


class JudgeGrader:
    """The `llm` grader entry point. Its calls cost money, so only the engine, which budgets
    them, grades with it; called from anywhere else it returns an advisory indeterminate."""

    type = JUDGE_TYPE
    deterministic = False

    def validate_spec(self, spec: dict[str, Any]) -> JudgeSpec:
        return JudgeSpec.model_validate(spec)

    def grade(
        self, case: EvalCase, spec: dict[str, Any], result: TrialResult, workspace: TrialWorkspace
    ) -> GraderResult:
        return GraderResult(
            type=JUDGE_TYPE,
            passed=None,
            blocking=False,
            detail="a model judge grades only inside the engine, which budgets its calls",
        )


@dataclass(frozen=True)
class JudgeContext:
    """What a judge call needs from the engine: the config, the round's ledger and a prefix
    that makes each call's ledger entry unique within the round."""

    cfg: Config
    ledger: Ledger | None
    call_prefix: str


def case_judges(case: EvalCase) -> list[str]:
    """The judges a case's `llm` graders name, in order, without repeats."""
    names = [g.spec.get("judge") for g in case.graders if g.type == JUDGE_TYPE]
    return list(dict.fromkeys(str(n) for n in names if n))


def same_family(cfg: Config, case: EvalCase, family: str) -> bool:
    """An agent author whose family is the judge's, or either family unknown to the table."""
    if case.author.kind != "agent":
        return False
    return families.same(case.author.family, family, cfg.families.table)


def label_set_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def policy_failures(cfg: Config, cal: JudgeCalibration, now: datetime) -> list[str]:
    """Where a stored calibration falls short of the approved policy's floors, or the policy's
    revocation rule withdraws it."""
    policy = cfg.judges.policy
    if policy is None:
        return ["[judges.policy] states no floors"]
    bounds = cal.confidence_bounds
    found = []
    if cal.blocking_policy_ref != cfg.judges.policy_ref:
        found.append(f"calibrated under policy {cal.blocking_policy_ref!r}, not the current one")
    if bounds.get("confidence") != cfg.judges.confidence:
        found.append(f"calibrated at confidence {bounds.get('confidence')}, not the configured one")
    if not cal.anchor_pass:
        found.append("the judge did not classify every anchor item of the label set")
    for cls, floor in (("positives", policy.min_positives), ("negatives", policy.min_negatives)):
        if (bounds.get(cls) or 0) < floor:
            found.append(f"{bounds.get(cls) or 0} {cls}, below the policy's {floor}")
    for rate, floor in (("tpr", policy.tpr_floor), ("tnr", policy.tnr_floor)):
        low = bounds.get(f"{rate}_lower_bound")
        if low is None or low < floor:
            shown = "none" if low is None else f"{low:.3f}"
            found.append(f"{rate.upper()} lower bound {shown}, below the policy's {floor}")
    age = now - cal.measured_at
    if age > timedelta(days=policy.max_age_days):
        days = age / timedelta(days=1)
        found.append(f"the calibration is {days:.2f} days old; the policy revokes it after "
                     f"{policy.max_age_days}")  # fmt: skip
    return found


def policy_sha256(cfg: Config) -> str:
    """The digest an approval binds: the policy_ref, the confidence and the exact floors."""
    policy = cfg.judges.policy
    body = {
        "policy_ref": cfg.judges.policy_ref,
        "confidence": cfg.judges.confidence,
        "floors": policy.model_dump() if policy else None,
    }
    return sha256_text(canonical_json(body))


def _approvers(cfg: Config) -> set[str]:
    return {a.id for a in cfg.judges.policy_authorities if a.kind == "human"}


def approval_problems(cfg: Config) -> list[str]:
    """Why the configured policy is not approved: no approval recorded for this policy_ref,
    confidence and floors, or one from someone not a listed human."""
    digest = policy_sha256(cfg)
    approval = Store(cfg.records_path).read_policy_approval(digest)
    if approval is None:
        return [
            f"no approval of {cfg.judges.policy_ref} with the configured confidence and floors "
            "is recorded (togi approve-judge-policy)"
        ]
    found = []
    if approval.policy_ref != cfg.judges.policy_ref or approval.policy_sha256 != digest:
        found.append("the recorded approval names another policy or other floors")
    if approval.approved_by not in _approvers(cfg):
        found.append(
            f"{approval.approved_by!r}, who approved the policy, is not a human listed in "
            "[judges] policy_authorities"
        )
    return found


def approve_policy(cfg: Config, by: str) -> JudgePolicyApproval:
    """Record a listed human's approval of the configured policy as it reads now."""
    policy = cfg.judges.policy
    if not cfg.judges.policy_ref or policy is None:
        raise Refusal("there is no policy to approve: set [judges] policy_ref and [judges.policy]")
    if by not in _approvers(cfg):
        raise Refusal(f"{by!r} is not a human listed in [judges] policy_authorities")
    digest = policy_sha256(cfg)
    approval = JudgePolicyApproval(
        policy_ref=cfg.judges.policy_ref,
        policy_sha256=digest,
        confidence=cfg.judges.confidence,
        floors=policy.model_dump(),
        approved_by=by,
        approved_at=datetime.now(UTC).replace(microsecond=0),
    )
    store = Store(cfg.records_path)
    store.write_json(store.policy_approval_path(digest), approval)
    return approval


def blocking_refusals(cfg: Config, jid: str, now: datetime | None = None) -> list[str]:
    """Why this judge may not block, whatever its verdict; empty only when an approved policy
    is named and the judge's calibration on the current label set meets it (design T-3.2)."""
    found = []
    if not cfg.judges.policy_ref:
        found.append("[judges] policy_ref is empty: no blocking policy is approved")
    else:
        found += approval_problems(cfg)
    path = cfg.label_set_path
    if path is None:
        return [*found, "[judges] label_set is empty: there is no current label set"]
    try:
        digest = label_set_sha256(path)
    except OSError:
        return [*found, f"the current label set {path} cannot be read"]
    store = Store(cfg.records_path)
    cal = store.read_calibration(jid, digest)
    if cal is None:
        return [*found, f"{jid} has no calibration on the current label set"]
    if not cal.run_ids or not store.calibration_signed(cal):
        return [
            *found,
            f"{jid}'s calibration on the current label set is not one this store signed from "
            "verified recorded runs",
        ]
    if not found:
        found += policy_failures(cfg, cal, now or datetime.now(UTC))
    return found


def _subject(spec: JudgeSpec, result: TrialResult, ws: TrialWorkspace) -> str | None:
    source: Path | None
    if spec.target == "file":
        root = ws.path.resolve()
        source = (root / (spec.path or "")).resolve()
        if not source.is_relative_to(root):
            return None
    else:
        source = result.stdout_path if spec.target == "stdout" else result.stderr_path
    if source is None or not source.is_file():
        return None
    return source.read_text(encoding="utf-8", errors="replace")


def _reply(path: Path) -> tuple[str | None, float | None]:
    """The verdict and cost from a judge's JSON reply; None for what it lacks."""
    try:
        reply = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(reply, dict):
        return None, None
    cost = reply.get("cost_usd")
    usable = isinstance(cost, int | float) and not isinstance(cost, bool) and cost >= 0
    verdict = reply.get("verdict")
    return (verdict if isinstance(verdict, str) else None), (float(cost) if usable else None)


def call(ctx: JudgeContext, name: str, prompt: str, label: str, ws: TrialWorkspace) -> str | None:
    """One judge call, reserved before it starts and settled after; its verdict, or None.

    A refused reservation raises BudgetRefused, and a cost the judge did not report or one past
    the reservation raises BudgetExceeded from the settlement, so the round stops either way.
    """
    judge = ctx.cfg.judge(name)
    if ctx.ledger is None:
        raise BudgetRefused(f"judge {name!r} calls a model and the round has no budget ledger")
    call_id = f"{ctx.call_prefix}--{label}--{uuid.uuid4().hex[:8]}"
    ctx.ledger.reserve_call(call_id, judge.model, judge.max_input_tokens, judge.max_output_tokens)
    prompt_path = ws.artifacts_dir / f"{label}.prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    stdout = ws.artifacts_dir / f"{label}.stdout.txt"
    stderr = ws.artifacts_dir / f"{label}.stderr.txt"
    env = trial_env(tuple(judge.pass_env), Path.home())
    state, code, _ = run_process(
        judge.command, ws.artifacts_dir, env, stdout, stderr, judge.timeout_s, prompt_path
    )
    verdict, cost = _reply(stdout)
    ctx.ledger.settle(call_id, cost)
    return verdict if state == "completed" and code == 0 else None


def _fits(cfg: Config, name: str, prompt: str) -> bool:
    """A prompt of at most max_input_tokens bytes cannot hold more tokens than that, so the
    call's reservation covers it."""
    return len(prompt.encode("utf-8")) <= cfg.judge(name).max_input_tokens


def item_digest(criterion: str, responses: list[str]) -> str:
    """The digest a label names an item by: the criterion and the responses in order."""
    return sha256_text(canonical_json([criterion, [sha256_text(r) for r in responses]]))


def pair_digest(criterion: str, subject: str, reference: str) -> str:
    """One id for both presentation orders of a response and its reference."""
    body = [criterion, sha256_text(subject), sha256_text(reference)]
    return "pair-" + sha256_text(canonical_json(body))[:32]


def grade(
    ctx: JudgeContext,
    case: EvalCase,
    grader: GraderSpec,
    result: TrialResult,
    ws: TrialWorkspace,
    index: int,
) -> list[GraderResult]:
    """Grade one trial with an `llm` grader.

    Pointwise (no `reference`): one call and one result. Pairwise: the response and the
    reference in both presentation orders, one ordered result each (never blocking), then the
    result that counts: their shared verdict when they agree, indeterminate when they do not.
    Only that last result may block, and only when no refusal applies to it.
    """
    spec = JudgeSpec.model_validate(grader.spec)
    judge = ctx.cfg.judge(spec.judge)
    jid = configured_id(ctx.cfg, spec.judge)
    instructions = prompt_text(ctx.cfg, spec.judge)
    family = same_family(ctx.cfg, case, judge.family)
    refusals = blocking_refusals(ctx.cfg, jid)
    if family:
        refusals.append(
            f"same-family: the judge ({judge.family}) and the author ({case.author.family}) are "
            "one family, or one is not in the family table"
        )
    common: dict[str, Any] = {
        "type": JUDGE_TYPE,
        "judge_id": jid,
        "judge_family": judge.family,
        "same_family": family,
    }

    def counted(passed: bool | None, detail: str, **extra: Any) -> GraderResult:
        why = refusals if passed is not None else ["indeterminate", *refusals]
        blocking = grader.blocking and passed is not None and not why
        note = f"{detail}; advisory: {'; '.join(why)}" if why else detail
        return GraderResult(passed=passed, blocking=blocking, detail=note[:400], **common, **extra)

    subject = _subject(spec, result, ws)
    if subject is None:
        return [counted(None, f"{spec.target} not available to the judge")]
    criterion = spec.criterion
    if spec.reference is None:
        prompt = POINTWISE.format(instructions=instructions, criterion=criterion, first=subject)
        item = item_digest(criterion, [subject])
        if not _fits(ctx.cfg, spec.judge, prompt):
            return [counted(None, "prompt exceeds max_input_tokens", item_sha256=item)]
        verdict = call(ctx, spec.judge, prompt, f"judge-{index}", ws)
        passed = {"pass": True, "fail": False}.get(verdict or "")
        return [counted(passed, f"judge verdict {verdict!r}", item_sha256=item)]

    ref_path = reference_path(ws.case_dir, spec.reference)
    if ref_path is None:
        return [counted(None, "the reference is not a regular file inside the case directory")]
    reference = ref_path.read_text(encoding="utf-8", errors="replace")
    pair = pair_digest(criterion, subject, reference)
    ordered: list[GraderResult] = []
    for order, shown in ((1, (subject, reference)), (2, (reference, subject))):
        prompt = PAIRWISE.format(
            instructions=instructions, criterion=criterion, first=shown[0], second=shown[1]
        )
        observed: bool | None = None
        detail = "prompt exceeds max_input_tokens"
        if _fits(ctx.cfg, spec.judge, prompt):
            verdict = call(ctx, spec.judge, prompt, f"judge-{index}-order-{order}", ws)
            observed = {"first": order == 1, "second": order == 2}.get(verdict or "")
            detail = f"order {order}: judge verdict {verdict!r}"
        ordered.append(
            GraderResult(
                passed=observed,
                blocking=False,
                detail=detail,
                pair_id=pair,
                presentation_order=order,
                item_sha256=item_digest(criterion, list(shown)),
                **common,
            )
        )
    first, second = (r.passed for r in ordered)
    if first is not None and first == second:
        return [*ordered, counted(first, "both orders agree", pair_id=pair)]
    return [*ordered, counted(None, "the orders disagree: indeterminate", pair_id=pair)]


def check_round(cfg: Config, cases: list[EvalCase], batch_spending: bool) -> bool:
    """Refuse, before any trial, a round whose judges cannot be called or budgeted.

    Returns whether any case uses a judge, so the round needs a ledger.
    """
    names = list(dict.fromkeys(n for c in cases for n in case_judges(c)))
    if not names:
        return False
    if batch_spending:
        raise BudgetRefused(
            "a model judge cannot grade a batch runner's trials: the batch keeps reservations "
            "open while it grades, and a judge call needs every earlier usage resolved"
        )
    require_limits(cfg.budget)
    for name in names:
        judge = cfg.judge(name)
        prompt_text(cfg, name)
        call_worst_case_usd(
            cfg.budget, judge.model, judge.max_input_tokens, judge.max_output_tokens
        )
    return True
