"""Exceptions that map to the CLI's fixed exit codes (contract section 7)."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError


def describe(prefix: str, exc: ValidationError) -> str:
    """One `<prefix>: <field path>: <problem>` line per pydantic error; unknown keys named."""
    lines = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        msg = "unknown key" if err["type"] == "extra_forbidden" else err["msg"]
        lines.append(f"{prefix}: {loc}: {msg}")
    return "\n".join(lines)


def install_line(extra: str) -> str:
    """The command that installs togi with an optional extra; togi is not on PyPI."""
    return f"uv tool install 'togi[{extra}] @ git+https://github.com/sergeiware/togi'"


class TogiError(Exception):
    exit_code = 1

    def __init__(self, message: str = "", details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details = details  # extra fields for the `--json` error payload


class Refusal(TogiError):
    """Invalid config or case, admission refused, budget refused, key mismatch: exit 2."""

    exit_code = 2


class ConfigError(Refusal):
    pass


class CaseError(Refusal):
    pass


class AdmissionRefused(Refusal):
    pass


class SealRefused(Refusal):
    pass


class ChainBroken(Refusal):
    pass


class BudgetRefused(Refusal):
    """A launch or call the budget ledger will not reserve: the round stops before it."""


class BudgetExceeded(Refusal):
    """A charge beyond its reservation, or usage that never resolved: the round fails."""


class EnvironmentRefused(Refusal):
    """The host could not run the trial (an expired credential, for example): not a failure."""


class KeyMismatch(Refusal):
    """Runs that differ outside their declared candidate dimension, or whose membership is
    missing or duplicated: `compare` refuses and names each difference."""


class ConfirmationCapReached(Refusal):
    """`compare --confirm` asked for an attempt past the comparison's preregistered cap; nothing
    is launched or written."""


class DraftRefused(Refusal):
    """A draft run reached a comparison, a re-run, a round count or a calibration: refused with
    nothing written."""


class IntegrityRefused(EnvironmentRefused):
    """A trial process could write a protected path or read the record store: the round stops
    before any grader runs and no record is written."""


class FixDiffRefused(Refusal):
    """A loop-4 fix diff touches a protected eval asset, or an independent verifier failed it."""
