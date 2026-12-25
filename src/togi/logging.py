"""Structured logs: structlog events on stderr and in `<records_dir>/logs/<run_id>.jsonl`.

Events carry bound `run_id`, `case_id` and `trial`. A processor withholds any field whose name
suggests prompt, transcript, output or secret content, so a careless call site cannot leak it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

import structlog
from structlog.contextvars import bind_contextvars, clear_contextvars, unbind_contextvars

WITHHELD = "[withheld]"
_FORBIDDEN_PARTS = (
    "prompt",
    "transcript",
    "stdout",
    "stderr",
    "secret",
    "token",
    "password",
    "credential",
    "api_key",
    "apikey",
    "env",
)

_state: dict[str, Any] = {"file": None}


def _withhold(_: Any, __: str, event: dict[str, Any]) -> dict[str, Any]:
    for key in list(event):
        if key != "event" and any(part in key.lower() for part in _FORBIDDEN_PARTS):
            event[key] = WITHHELD
    return event


def _tee(_: Any, __: str, event: dict[str, Any]) -> dict[str, Any]:
    fh: TextIO | None = _state["file"]
    if fh is not None:
        fh.write(json.dumps(event, default=str, sort_keys=True) + "\n")
        fh.flush()
    return event


class _CurrentStderr:
    """Write to whatever sys.stderr is at write time, so a swapped stream never sticks."""

    def write(self, text: str) -> int:
        return sys.stderr.write(text)

    def flush(self) -> None:
        sys.stderr.flush()


_state["settings"] = ("json", "info")


def configure(fmt: str = "json", level: str = "info") -> None:
    """Set togi's own log format and level. Global structlog config is left alone."""
    _state["settings"] = (fmt, level)


def get_logger() -> Any:
    fmt, level = _state["settings"]
    renderer = (
        structlog.processors.JSONRenderer(sort_keys=True)
        if fmt == "json"
        else structlog.dev.ConsoleRenderer(colors=False)
    )
    return structlog.wrap_logger(
        structlog.PrintLogger(_CurrentStderr()),
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _withhold,
            _tee,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
    )


def open_run_log(path: Path) -> None:
    close_run_log()
    path.parent.mkdir(parents=True, exist_ok=True)
    _state["file"] = path.open("a", encoding="utf-8")


def close_run_log() -> None:
    fh = _state["file"]
    if fh is not None:
        fh.close()
    _state["file"] = None


__all__ = [
    "bind_contextvars",
    "clear_contextvars",
    "close_run_log",
    "configure",
    "get_logger",
    "open_run_log",
    "unbind_contextvars",
]
