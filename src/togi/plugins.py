"""Runner and grader discovery through Python entry points (contract sections 3 and 4)."""

from __future__ import annotations

from importlib.metadata import entry_points
from typing import Any

from togi.errors import ConfigError

RUNNER_GROUP = "togi.runners"
GRADER_GROUP = "togi.graders"


def _load(group: str) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for ep in entry_points(group=group):
        try:
            found[ep.name] = ep.load()
        except Exception as exc:  # a broken plugin must not hide the others
            raise ConfigError(f"plugin {ep.name!r} in {group} failed to load: {exc}") from exc
    return found


def runners() -> dict[str, Any]:
    return _load(RUNNER_GROUP)


def graders() -> dict[str, Any]:
    return _load(GRADER_GROUP)


def runner_class(name: str) -> Any:
    found = runners()
    if name not in found:
        raise ConfigError(f"unknown runner {name!r} (installed: {', '.join(sorted(found))})")
    return found[name]


def grader(name: str) -> Any:
    found = graders()
    if name not in found:
        raise ConfigError(f"unknown grader {name!r} (installed: {', '.join(sorted(found))})")
    return found[name]()
