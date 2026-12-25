"""Governed waivers for confirmed regressions (design D-7 item 3, audit AD-1 ruled (a)).

A waiver is a WaiverRecord file under `<records_dir>/waivers/<comparison_id>/`, never a free-text
reason. It validates only when it names the comparison's two runs, covers the waived cases,
carries evidence, scope and an authority reference, has not expired, and its `authorized_by` is
listed in `[waivers] authorities` with kind `human`. A file there that does not load as a
WaiverRecord, a free-text reason among them, never validates.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import ValidationError

from togi.config import Config
from togi.records import WaiverRecord
from togi.store import Store


@dataclass(frozen=True)
class WaiverCheck:
    """What the waivers filed for one comparison cover."""

    filed: bool  # any file exists for the comparison, valid or not
    covered: frozenset[str]  # cases covered by waivers that validate
    refs: tuple[str, ...]  # the ids of the waivers that validate
    problems: tuple[str, ...]  # why each other file does not validate


def problems(
    waiver: WaiverRecord, cfg: Config, baseline_run_id: str, candidate_run_id: str
) -> list[str]:
    found = []
    if (waiver.baseline_run_id, waiver.candidate_run_id) != (baseline_run_id, candidate_run_id):
        found.append("it names other runs")
    if waiver.expires_at.astimezone(UTC) <= datetime.now(UTC):
        found.append("it has expired")
    if not waiver.evidence_refs:
        found.append("it cites no evidence")
    if not waiver.scope.strip() or not waiver.authority_ref.strip():
        found.append("its scope or authority reference is empty")
    human = {a.id for a in cfg.waivers.authorities if a.kind == "human"}
    if waiver.authorized_by not in human:
        found.append(f"{waiver.authorized_by!r} is not a human listed in [waivers] authorities")
    return found


def check(
    cfg: Config, store: Store, comparison_id: str, baseline_run_id: str, candidate_run_id: str
) -> WaiverCheck:
    folder = store.waiver_dir(comparison_id)
    files = sorted(folder.glob("*.json")) if folder.is_dir() else []
    covered: set[str] = set()
    refs: list[str] = []
    issues: list[str] = []
    for path in files:
        try:
            waiver = WaiverRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except (ValidationError, ValueError, OSError):
            issues.append(f"{path.name}: not a WaiverRecord (a free-text reason is not a waiver)")
            continue
        found = problems(waiver, cfg, baseline_run_id, candidate_run_id)
        if found:
            issues.append(f"{waiver.waiver_id}: " + "; ".join(found))
            continue
        covered.update(waiver.case_ids)
        refs.append(waiver.waiver_id)
    return WaiverCheck(bool(files), frozenset(covered), tuple(refs), tuple(issues))
