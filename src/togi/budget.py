"""The budget ledger: reserve before every paid launch or call, settle when usage arrives.

One BudgetLedger record per round at `<records_dir>/ledgers/<round_id>.json`. Every change takes
an exclusive lock on the ledger, re-reads it, applies one transition and replaces the file, so two
writers never reserve against the same headroom. The committed spend is the actual cost of every
settled entry plus the full reservation of every unresolved one; a reservation is refused when it
would take the committed spend past the hard limit.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NoReturn

from togi.config import DECISION_REF, Budget
from togi.errors import BudgetExceeded, BudgetRefused
from togi.logging import get_logger
from togi.protocols import RunnerIdentity
from togi.records import BudgetLedger, LedgerEntry

UNRESOLVED = "reserved"
_EPSILON = 1e-9


def require_limits(budget: Budget) -> None:
    """Refuse a paid round whose limits are missing or carry no decision record."""
    if budget.hard_limit_usd is None:
        raise BudgetRefused("budget.hard_limit_usd is required when a runner can spend money")
    if not DECISION_REF.match(budget.limit_source):
        raise BudgetRefused(
            "budget.limit_source must name the decision record that set the limits "
            f"(decision:<ref>), not {budget.limit_source!r}"
        )
    if budget.soft_limit_usd is not None and budget.soft_limit_usd > budget.hard_limit_usd:
        raise BudgetRefused("budget.soft_limit_usd is above budget.hard_limit_usd")


def call_worst_case_usd(
    budget: Budget, model: str | None, max_input_tokens: int | None, max_output_tokens: int | None
) -> float:
    """The provider's worst-case price for one call at the declared token maxima."""
    if model is None or model not in budget.pricing:
        raise BudgetRefused(f"pricing is unknown for model {model!r}: add it to [budget.pricing]")
    if max_input_tokens is None or max_output_tokens is None:
        raise BudgetRefused(f"model {model!r}: the runner declares no per-call token maxima")
    price = budget.pricing[model]
    input_rate = max(price.input_usd_per_mtok, price.cache_write_usd_per_mtok or 0.0)
    return (max_input_tokens * input_rate + max_output_tokens * price.output_usd_per_mtok) / 1e6


def trial_reservation_usd(budget: Budget, identity: RunnerIdentity) -> float:
    """A trial's cap plus its declared worst-case overshoot beyond that cap."""
    call = call_worst_case_usd(
        budget,
        identity.agent_model,
        identity.call_max_input_tokens,
        identity.call_max_output_tokens,
    )
    return (identity.per_trial_cap_usd or 0.0) + identity.overshoot_calls * call


class Ledger:
    def __init__(self, path: Path, budget: Budget, round_id: str) -> None:
        require_limits(budget)
        self.path = path
        self.budget = budget
        self.round_id = round_id
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._locked():
            if path.exists():
                return
            self._write(
                BudgetLedger(
                    ledger_id=round_id,
                    round_id=round_id,
                    soft_limit_usd=budget.soft_limit_usd
                    if budget.soft_limit_usd is not None
                    else budget.hard_limit_usd,
                    hard_limit_usd=budget.hard_limit_usd,
                    limit_source=budget.limit_source,
                )
            )

    # -- storage --------------------------------------------------------------------------------

    def _write(self, ledger: BudgetLedger) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(ledger.model_dump_json(indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def read(self) -> BudgetLedger:
        return BudgetLedger.model_validate_json(self.path.read_text(encoding="utf-8"))

    def _transition(self, fn: Callable[[BudgetLedger], BudgetLedger]) -> BudgetLedger:
        with self._locked():
            ledger = fn(self.read())
            self._write(ledger)
            return ledger

    # -- accounting -----------------------------------------------------------------------------

    @staticmethod
    def committed_usd(ledger: BudgetLedger) -> float:
        total = 0.0
        for e in ledger.entries:
            if e.state == UNRESOLVED:
                total += e.reserved_usd
            elif e.state in ("settled", "overshoot"):
                total += e.actual_usd or 0.0
        return total

    def reserve(self, entry_id: str, amount_usd: float, require_resolved: bool = False) -> None:
        """Reserve amount_usd or raise BudgetRefused; the refusal is itself recorded."""
        refusal: list[str] = []

        def apply(ledger: BudgetLedger) -> BudgetLedger:
            if any(e.call_or_trial_id == entry_id for e in ledger.entries):
                refusal.append(f"{entry_id} already has a ledger entry")
                return ledger
            committed = self.committed_usd(ledger)
            if any(e.state == "overshoot" for e in ledger.entries):
                refusal.append("an earlier charge overshot its reservation; calls are disabled")
            elif require_resolved and any(e.state == UNRESOLVED for e in ledger.entries):
                refusal.append("earlier usage is unresolved")
            elif committed + amount_usd > ledger.hard_limit_usd + _EPSILON:
                refusal.append(
                    f"reserving {amount_usd:.4f} USD on {committed:.4f} USD committed would "
                    f"exceed the hard limit of {ledger.hard_limit_usd:.4f} USD"
                )
            state = "refused" if refusal else UNRESOLVED
            entry = LedgerEntry(call_or_trial_id=entry_id, reserved_usd=amount_usd, state=state)
            if not refusal and committed + amount_usd > ledger.soft_limit_usd + _EPSILON:
                get_logger().warning(
                    "budget.soft_limit", committed_usd=committed + amount_usd, entry=entry_id
                )
            return ledger.model_copy(update={"entries": [*ledger.entries, entry]})

        self._transition(apply)
        if refusal:
            raise BudgetRefused(f"budget ledger {self.round_id}: {refusal[0]}")

    def reserve_trial(self, trial_id: str, identity: RunnerIdentity) -> float:
        """Reserve an agent trial's cap plus one declared worst-case overshoot."""
        try:
            amount = trial_reservation_usd(self.budget, identity)
        except BudgetRefused as exc:
            self._refuse(trial_id, str(exc))
        self.reserve(trial_id, amount)
        return amount

    def reserve_call(
        self, call_id: str, model: str | None, max_input_tokens: int, max_output_tokens: int
    ) -> float:
        """Reserve a call the runner makes itself (a judge) at its provider's worst-case price."""
        try:
            amount = call_worst_case_usd(self.budget, model, max_input_tokens, max_output_tokens)
        except BudgetRefused as exc:
            self._refuse(call_id, str(exc))
        self.reserve(call_id, amount, require_resolved=True)
        return amount

    def _refuse(self, entry_id: str, reason: str) -> NoReturn:
        def apply(ledger: BudgetLedger) -> BudgetLedger:
            entry = LedgerEntry(call_or_trial_id=entry_id, reserved_usd=0.0, state="refused")
            return ledger.model_copy(update={"entries": [*ledger.entries, entry]})

        self._transition(apply)
        raise BudgetRefused(f"budget ledger {self.round_id}: {reason}")

    def settle(self, entry_id: str, actual_usd: float | None) -> LedgerEntry:
        """Replace a reservation with its actual cost.

        Raises BudgetExceeded when the charge passes the reservation (the overshoot is recorded
        and further calls are disabled) or when the cost is unknown (the reservation stays
        counted and unresolved).
        """
        settled: list[LedgerEntry] = []

        def apply(ledger: BudgetLedger) -> BudgetLedger:
            entries = []
            for e in ledger.entries:
                if e.call_or_trial_id == entry_id and e.state == UNRESOLVED:
                    if actual_usd is not None:
                        over = actual_usd - e.reserved_usd
                        e = e.model_copy(
                            update={
                                "actual_usd": actual_usd,
                                "overshoot_usd": over if over > _EPSILON else None,
                                "state": "overshoot" if over > _EPSILON else "settled",
                            }
                        )
                    settled.append(e)
                entries.append(e)
            return ledger.model_copy(update={"entries": entries})

        self._transition(apply)
        if not settled:
            raise BudgetExceeded(f"budget ledger {self.round_id}: no open reservation {entry_id}")
        entry = settled[0]
        if entry.state == UNRESOLVED:
            raise BudgetExceeded(
                f"budget ledger {self.round_id}: usage of {entry_id} is unresolved; "
                "its reservation stays counted and the round fails"
            )
        if entry.state == "overshoot":
            raise BudgetExceeded(
                f"budget ledger {self.round_id}: {entry_id} charged {entry.actual_usd:.4f} USD, "
                f"{entry.overshoot_usd:.4f} USD beyond its {entry.reserved_usd:.4f} USD "
                "reservation; further calls are disabled and the round fails"
            )
        return entry
