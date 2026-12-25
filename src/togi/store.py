"""The runner-owned record store and its hash chain (contract section 5, Store layout)."""

from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from togi import signing
from togi.errors import ChainBroken, DraftRefused, Refusal
from togi.records import (
    Comparison,
    JudgeCalibration,
    JudgePolicyApproval,
    ReachResult,
    RoundRecord,
    SuiteRun,
    VerifierVerdict,
    canonical_json,
    record_digest,
    sha256_text,
)

TRANSCRIPT = "transcript.jsonl"
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def new_run_id(project: str, suite: str, now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    return f"{project}-{suite}-{stamp}-{secrets.token_hex(4)}"


def genesis_digest(run_id: str) -> str:
    """The previous_record_sha256 of a run's first record."""
    return sha256_text(run_id)


def _safe(value: str, what: str) -> str:
    if not _SAFE_ID.match(value):
        raise Refusal(f"{what} {value!r} is not a safe identifier")
    return value


@dataclass(frozen=True)
class VerifyResult:
    run_id: str
    records: int
    state: str


class Store:
    def __init__(self, records_dir: Path) -> None:
        self.root = records_dir
        self._signer: signing.Signer | None = None

    def signer(self) -> signing.Signer:
        """The runner's signing identity, created under keys/ on first use."""
        if self._signer is None:
            self._signer = signing.load_or_create(self.root)
        return self._signer

    def run_dir(self, run_id: str) -> Path:
        return self.root / "runs" / _safe(run_id, "run id")

    def suite_run_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "suite_run.json"

    def records_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "records.jsonl"

    def artifacts_dir(self, run_id: str, case_id: str, trial: int) -> Path:
        path = self.run_dir(run_id) / "artifacts" / _safe(case_id, "case id") / str(trial)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def transcript_path(self, run_id: str, case_id: str, trial: int) -> Path:
        """Where a runner left a trial's transcript (not created here)."""
        art = self.run_dir(run_id) / "artifacts" / _safe(case_id, "case id") / str(trial)
        return art / TRANSCRIPT

    def ledger_path(self, round_id: str) -> Path:
        return self.root / "ledgers" / f"{_safe(round_id, 'round id')}.json"

    def admission_dir(self, admission_id: str) -> Path:
        return self.root / "admissions" / _safe(admission_id, "admission id")

    def log_path(self, run_id: str) -> Path:
        return self.root / "logs" / f"{_safe(run_id, 'run id')}.jsonl"

    def reach_dir(self, agent_id: str) -> Path:
        return self.root / "reach" / _safe(agent_id, "agent id")

    def write_reach(self, result: ReachResult) -> Path:
        return self.write_json(self.reach_dir(result.agent_id) / f"{result.result_id}.json", result)

    def latest_reach(self, agent_id: str, launch_sha256: str) -> ReachResult | None:
        """The agent's most recent `fix reach` result for that launch prefix, or None."""
        folder = self.reach_dir(agent_id)
        found = []
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            try:
                found.append(ReachResult.model_validate_json(path.read_text("utf-8")))
            except ValidationError as exc:
                raise ChainBroken(f"reach result {path.name} does not load: {exc}") from exc
        found = [r for r in found if (r.agent_id, r.launch_sha256) == (agent_id, launch_sha256)]
        return max(found, key=lambda r: (r.recorded_at, r.result_id), default=None)

    def verdict_dir(self, diff_sha256: str) -> Path:
        return self.root / "verdicts" / _safe(diff_sha256, "diff digest")

    def write_verdict(self, verdict: VerifierVerdict) -> Path:
        return self.write_json(
            self.verdict_dir(verdict.diff_sha256) / f"{verdict.verdict_id}.json", verdict
        )

    def read_verdicts(self, diff_sha256: str) -> list[VerifierVerdict]:
        folder = self.verdict_dir(diff_sha256)
        if not folder.is_dir():
            return []
        verdicts = []
        for path in sorted(folder.glob("*.json")):
            try:
                verdicts.append(VerifierVerdict.model_validate_json(path.read_text("utf-8")))
            except ValidationError as exc:
                raise ChainBroken(f"verdict {path.name} does not load: {exc}") from exc
        return [v for v in verdicts if v.diff_sha256 == diff_sha256]

    def calibration_path(self, judge_id: str, label_set_sha256: str) -> Path:
        folder = self.root / "calibrations" / _safe(judge_id, "judge id")
        return folder / f"{_safe(label_set_sha256, 'label set digest')}.json"

    def write_calibration(self, calibration: JudgeCalibration) -> JudgeCalibration:
        """Sign the calibration with this store's writer key and write it; the signed record."""
        signer = self.signer()
        draft = calibration.model_copy(update={"writer_id": signer.writer_id, "signature": None})
        signed = draft.model_copy(update={"signature": signer.sign(_calibration_digest(draft))})
        self.write_json(self.calibration_path(signed.judge_id, signed.label_set_sha256), signed)
        return signed

    def calibration_signed(self, calibration: JudgeCalibration) -> bool:
        """Whether a writer of this store signed exactly this calibration."""
        key = signing.known_writers(self.root).get(calibration.writer_id or "")
        if key is None or not calibration.signature:
            return False
        digest = _calibration_digest(calibration)
        return signing.signature_valid(key, digest, calibration.signature)

    def read_calibration(self, judge_id: str, label_set_sha256: str) -> JudgeCalibration | None:
        """The judge's calibration on that label set, or None when it has none."""
        path = self.calibration_path(judge_id, label_set_sha256)
        if not path.is_file():
            return None
        try:
            return JudgeCalibration.model_validate_json(path.read_text(encoding="utf-8"))
        except ValidationError as exc:
            raise ChainBroken(f"calibration {path.name} does not load: {exc}") from exc

    def policy_approval_path(self, policy_sha256: str) -> Path:
        return self.root / "policies" / f"{_safe(policy_sha256, 'policy digest')}.json"

    def read_policy_approval(self, policy_sha256: str) -> JudgePolicyApproval | None:
        path = self.policy_approval_path(policy_sha256)
        if not path.is_file():
            return None
        try:
            return JudgePolicyApproval.model_validate_json(path.read_text(encoding="utf-8"))
        except ValidationError as exc:
            raise ChainBroken(f"policy approval {path.name} does not load: {exc}") from exc

    def comparison_path(self, comparison_id: str) -> Path:
        return self.root / "comparisons" / f"{_safe(comparison_id, 'comparison id')}.json"

    def refusal_path(self, comparison_id: str) -> Path:
        return self.root / "comparisons" / f"{_safe(comparison_id, 'comparison id')}.refused.json"

    def plan_path(self, arms_key: str) -> Path:
        return self.root / "plans" / f"{_safe(arms_key, 'arms key')}.json"

    def reduction_path(self, arms_key: str) -> Path:
        return self.root / "reductions" / f"{_safe(arms_key, 'arms key')}.json"

    def read_comparison(self, path: Path) -> Comparison:
        """A stored comparison; one that does not load, an older togi's included, is
        refused rather than skipped."""
        try:
            return Comparison.model_validate_json(path.read_text(encoding="utf-8"))
        except ValidationError as exc:
            first = exc.errors()[0]
            raise Refusal(
                f"{path.name} does not load as a comparison of this togi (an older one "
                "wrote it, or it was edited); compare the pair again, or start a fresh records "
                f"directory: {exc.error_count()} error(s), first at {first['loc']}: "
                f"{first['msg']}"
            ) from exc

    def waiver_dir(self, comparison_id: str) -> Path:
        return self.root / "waivers" / _safe(comparison_id, "comparison id")

    def run_ids(self) -> list[str]:
        runs = self.root / "runs"
        if not runs.is_dir():
            return []
        return sorted(p.name for p in runs.iterdir() if (p / "suite_run.json").is_file())

    def comparison_ids(self) -> list[str]:
        folder = self.root / "comparisons"
        if not folder.is_dir():
            return []
        side_files = (".refused.json", ".superseded.json")
        return sorted(
            p.name.removesuffix(".json")
            for p in folder.glob("*.json")
            if not p.name.endswith(side_files)
        )

    def write_json(self, path: Path, model: BaseModel) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(model.model_dump_json(indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return path

    def write_suite_run(self, run: SuiteRun) -> Path:
        return self.write_json(self.suite_run_path(run.run_id), run)

    def read_suite_run(self, run_id: str) -> SuiteRun:
        path = self.suite_run_path(run_id)
        if not path.is_file():
            raise Refusal(f"no run {run_id!r} in {self.root}")
        try:
            return SuiteRun.model_validate_json(path.read_text(encoding="utf-8"))
        except ValidationError as exc:
            raise ChainBroken(f"suite_run.json of {run_id} does not load: {exc}") from exc

    def is_draft(self, run_id: str) -> bool:
        """Whether the run or any of its records is marked draft. Read from the raw lines, so
        a record that no longer loads still counts, and a SuiteRun whose flag was cleared does
        not hide the signed flag its records carry."""
        path = self.suite_run_path(run_id)
        docs = [path.read_text(encoding="utf-8")] if path.is_file() else []
        records = self.records_path(run_id)
        docs += records.read_text(encoding="utf-8").splitlines() if records.is_file() else []
        for doc in docs:
            try:
                data = json.loads(doc)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and data.get("draft") is True:
                return True
        return False

    def verified_marks(self, run_id: str) -> tuple[bool, bool]:
        """Verify the run's chain and signatures (ChainBroken otherwise), then return whether it
        is draft and whether it is advisory, from the verified records and the SuiteRun. A flag
        on either counts, so clearing the unsigned SuiteRun's does not clear the run's."""
        self.verify(run_id)
        run = self.read_suite_run(run_id)
        records = self.read_records(run_id)
        draft = run.draft or any(r.draft for r in records)
        return draft, run.advisory or any(r.advisory for r in records)

    def refuse_draft(self, run_id: str, role: str) -> None:
        """Raise DraftRefused for a draft run: nothing a draft writes is compared, re-run,
        counted as a round or used to calibrate."""
        if self.is_draft(run_id):
            raise DraftRefused(
                f"{role} run {run_id} is a draft run (`run --draft`): its cases were not "
                "admitted, so no comparison, re-run, round or calibration accepts it; admit the "
                "cases and run again without --draft"
            )

    def _last_digest(self, run_id: str) -> str:
        path = self.records_path(run_id)
        if not path.is_file() or path.stat().st_size == 0:
            return genesis_digest(run_id)
        lines = path.read_text(encoding="utf-8").splitlines()
        return json.loads(lines[-1])["record_sha256"]

    def append_record(self, run_id: str, fields: dict[str, Any]) -> RoundRecord:
        """Chain, sign, validate and append one RoundRecord built from fields (no digests)."""
        signer = self.signer()
        draft = {**fields, "run_id": run_id, "previous_record_sha256": self._last_digest(run_id)}
        draft["writer_id"] = signer.writer_id
        draft["record_sha256"] = "0" * 64
        draft["signature"] = None
        payload = RoundRecord.model_validate(draft).model_dump(mode="json")
        payload["record_sha256"] = record_digest(payload)
        payload["signature"] = signer.sign(payload["record_sha256"])
        record = RoundRecord.model_validate(payload)
        path = self.records_path(run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(canonical_json(payload) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return record

    def read_records(self, run_id: str) -> list[RoundRecord]:
        path = self.records_path(run_id)
        if not path.is_file():
            return []
        return [
            RoundRecord.model_validate_json(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def verify(self, run_id: str) -> VerifyResult:
        """Recompute the chain and every signature; raise ChainBroken on the first failure."""
        run = self.read_suite_run(run_id)
        writers = signing.known_writers(self.root)
        path = self.records_path(run_id)
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
        expected_prev = genesis_digest(run_id)
        seen: list[str] = []
        for lineno, line in enumerate(lines, start=1):
            try:
                payload = json.loads(line)
                record = RoundRecord.model_validate(payload)
            except (json.JSONDecodeError, ValidationError) as exc:
                raise ChainBroken(f"{run_id}: line {lineno} is not a valid RoundRecord") from exc
            if record.run_id != run_id:
                raise ChainBroken(f"{run_id}: line {lineno} belongs to run {record.run_id}")
            if record.previous_record_sha256 != expected_prev:
                raise ChainBroken(f"{run_id}: line {lineno} breaks the chain (link missing)")
            if record_digest(payload) != record.record_sha256:
                raise ChainBroken(f"{run_id}: line {lineno} payload digest changed")
            _check_signature(run_id, lineno, record, writers)
            if record.record_id in seen:
                raise ChainBroken(f"{run_id}: record {record.record_id} appears twice")
            seen.append(record.record_id)
            expected_prev = record.record_sha256
        if run.state != "running" and seen != run.member_record_ids:
            missing = [r for r in run.member_record_ids if r not in seen]
            extra = [r for r in seen if r not in run.member_record_ids]
            raise ChainBroken(
                f"{run_id}: membership differs from the chain (missing {missing}, unlisted {extra})"
            )
        return VerifyResult(run_id=run_id, records=len(seen), state=run.state)


def _check_signature(
    run_id: str, lineno: int, record: RoundRecord, writers: dict[str, Any]
) -> None:
    where = f"{run_id}: line {lineno}"
    if not record.signature:
        raise ChainBroken(f"{where} has no signature (unsigned records are refused)")
    if not record.writer_id:
        raise ChainBroken(f"{where} has no writer identity")
    key = writers.get(record.writer_id)
    if key is None:
        raise ChainBroken(f"{where} names writer {record.writer_id}, not a writer of this store")
    if not signing.signature_valid(key, record.record_sha256, record.signature):
        raise ChainBroken(f"{where} signature does not verify for writer {record.writer_id}")


def _calibration_digest(calibration: JudgeCalibration) -> str:
    """SHA-256 of a calibration's canonical JSON without its signature."""
    return sha256_text(canonical_json(calibration.model_dump(mode="json", exclude={"signature"})))
