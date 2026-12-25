"""Which manual rounds were useful, and whether that is enough to schedule one (design T-2.3).

A round is a comparison of a candidate round with its baseline. A negative control's nested
comparison, a plugin delta, an advisory suite's comparison and any comparison naming a draft run
are not rounds of their own. A round is useful when it surfaced a confirmed regression or
improvement, or when a human listed in `[waivers] authorities` recorded that it informed a
decision. The nightly job stays off while fewer than two rounds are useful.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from togi.compare import ADVISORY, NIGHTLY_USEFUL_ROUNDS, stored_runs
from togi.config import Config
from togi.errors import Refusal
from togi.records import Comparison
from togi.store import Store


def _comparisons(store: Store) -> list[Comparison]:
    return [store.read_comparison(store.comparison_path(cid)) for cid in store.comparison_ids()]


def not_a_round(store: Store, cmp: Comparison, controls: set[str]) -> str | None:
    """Why a stored comparison is not a round of its own, or None when it is one.

    Both runs are verified first, as `verify` checks them (ChainBroken, exit 2, on any break),
    and draft and advisory are read from the verified runs, never from the comparison alone,
    so a hand-written keep or revert naming such runs is no round.
    """
    marks = {r: store.verified_marks(r) for r in (cmp.baseline_run_id, cmp.candidate_run_id)}
    if cmp.candidate_run_id in controls:
        return "it is a negative control's comparison"
    if cmp.candidate_dimension == "plugin_arm":
        return "it measures a plugin"
    draft = [r for r, (is_draft, _) in marks.items() if is_draft]
    if draft:
        return f"it names draft run(s) {', '.join(draft)}, which no round accepts"
    if cmp.verdict == ADVISORY or any(advisory for _, advisory in marks.values()):
        return "it is an advisory suite's comparison, which decides nothing"
    return None


def _controls(store: Store) -> set[str]:
    return {r.negative_control_run_id for r in stored_runs(store) if r.negative_control_run_id}


def rounds(store: Store) -> list[Comparison]:
    """Every stored comparison that is a round of its own; the others are skipped."""
    controls = _controls(store)
    return [c for c in _comparisons(store) if not_a_round(store, c, controls) is None]


def useful_rounds(cfg: Config) -> dict[str, Any]:
    """The round count, the useful ones and whether the nightly job may be enabled."""
    found = rounds(Store(cfg.records_path))
    useful = [c.comparison_id for c in found if c.useful]
    return {
        "rounds": len(found),
        "useful": len(useful),
        "useful_comparison_ids": useful,
        "required": NIGHTLY_USEFUL_ROUNDS,
        "nightly_allowed": len(useful) >= NIGHTLY_USEFUL_ROUNDS,
    }


def _require_human(cfg: Config, by: str) -> None:
    human = {a.id for a in cfg.waivers.authorities if a.kind == "human"}
    if by not in human:
        raise Refusal(f"{by!r} is not a human listed in [waivers] authorities")


def _round(cfg: Config, comparison_id: str) -> tuple[Store, Comparison]:
    store = Store(cfg.records_path)
    cmp = next((c for c in _comparisons(store) if c.comparison_id == comparison_id), None)
    if cmp is None:
        raise Refusal(f"no round {comparison_id!r} in {store.root}")
    why = not_a_round(store, cmp, _controls(store))
    if why is not None:
        raise Refusal(f"{comparison_id!r} is not a round: {why}")
    return store, cmp


def review_revert(cfg: Config, comparison_id: str, outcome: str, by: str) -> Comparison:
    """Record a human's review of a revert: upheld, or overturned as a false revert. The review
    survives a re-run of the pair and feeds the false-revert rate calibration reports."""
    if outcome not in ("upheld", "overturned"):
        raise Refusal(f"--outcome must be upheld or overturned, not {outcome!r}")
    _require_human(cfg, by)
    store, cmp = _round(cfg, comparison_id)
    if cmp.verdict != "revert":
        raise Refusal(
            f"round {comparison_id!r} has verdict {cmp.verdict!r}; only a revert is reviewed"
        )
    reviewed = cmp.model_copy(
        update={"review_outcome": outcome, "reviewed_by": by, "reviewed_at": datetime.now(UTC)}
    )
    store.write_json(store.comparison_path(comparison_id), reviewed)
    return reviewed


def mark_useful(cfg: Config, comparison_id: str, by: str, reason: str) -> Comparison:
    """Record that a human found this round useful; the mark survives a re-run of the pair."""
    _require_human(cfg, by)
    if not reason.strip():
        raise Refusal("give the decision this round informed (--reason)")
    store, cmp = _round(cfg, comparison_id)
    marked = cmp.model_copy(
        update={
            "useful": True,
            "marked_useful_by": by,
            "marked_useful_at": datetime.now(UTC),
            "marked_useful_reason": reason.strip(),
        }
    )
    store.write_json(store.comparison_path(comparison_id), marked)
    return marked
