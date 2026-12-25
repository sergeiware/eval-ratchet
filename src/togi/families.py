"""Model families, compared by canonical id rather than by the text a case or verdict carries.

Every independence rule compares families: a model judge of the case author's family stays
advisory, an agent task-validity reviewer of the author's family does not admit the case, and an
agent fix verdict of the author's family does not ship the fix. Free text would let `gpt`,
`openai` and `codex` count as three families, so each name is mapped to a canonical id first:
a name is an alias, or an alias followed by a version or variant (`claude-opus-4`, `gpt-5`).
`[families] aliases` extends the shipped table. A name no alias matches has no known family, and
two names are treated as the same family whenever either is unknown, so an unrecognised family
never earns the independence an independent one would.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

DEFAULT_ALIASES: dict[str, tuple[str, ...]] = {
    "anthropic": ("anthropic", "claude", "opus", "sonnet", "haiku"),
    "openai": ("openai", "gpt", "chatgpt", "codex", "o1", "o3", "o4"),
    "google": ("google", "gemini", "gemma", "palm", "bard"),
    "meta": ("meta", "llama"),
    "mistral": ("mistral", "mixtral", "codestral"),
    "xai": ("xai", "grok"),
    "deepseek": ("deepseek",),
    "alibaba": ("alibaba", "qwen"),
}
_VARIANT = re.compile(r"[-_. /:0-9]")


def table(extra: Mapping[str, Sequence[str]] | None = None) -> dict[str, str]:
    """Alias to canonical id: the shipped table with `extra` added, each canonical id its own
    alias. An alias that would name two families is refused."""
    found: dict[str, str] = {}
    merged: dict[str, list[str]] = {k: list(v) for k, v in DEFAULT_ALIASES.items()}
    for canonical, aliases in (extra or {}).items():
        merged.setdefault(canonical.strip().lower(), []).extend(aliases)
    for canonical, aliases in merged.items():
        for alias in (canonical, *aliases):
            key = alias.strip().lower()
            if found.get(key, canonical) != canonical:
                raise ValueError(f"family alias {alias!r} names both {found[key]} and {canonical}")
            found[key] = canonical
    return found


def canonical(name: str | None, aliases: Mapping[str, str]) -> str | None:
    """The canonical family of a name, or None when no alias matches it."""
    text = (name or "").strip().lower()
    if not text:
        return None
    if text in aliases:
        return aliases[text]
    for alias in sorted(aliases, key=len, reverse=True):
        if text.startswith(alias) and _VARIANT.match(text, len(alias)):
            return aliases[alias]
    return None


def same(a: str | None, b: str | None, aliases: Mapping[str, str]) -> bool:
    """Whether two names are, or may be, one family: equal canonical ids, or either unknown."""
    first, second = canonical(a, aliases), canonical(b, aliases)
    return first is None or second is None or first == second
