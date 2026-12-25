"""The redacting trace reader: Claude Code stream-json transcripts as safe loop-4 inputs.

Each transcript line is one span. A field on the allowlist keeps its value; every other value is
replaced by `sha256:<hex>` of its canonical JSON, so two spans can still be compared without
their content. Every kept string is run through detect-secrets (extra `traces`); a span with any
hit is dropped whole and only its line number and the detector types are reported. A value kept
only because the caller allowed its path (free text such as `message.content[].text`) also
passes fixed patterns that drop any long token mixing letters and digits and any URL carrying a
password, so a credential in a format detect-secrets does not know is dropped too. Both are
heuristics over formats: they lower the chance of a leak, they do not prove its absence. A line that
is not JSON, or whose `type` the reader does not know, is quarantined the same way: its content
never reaches the output.

Field paths are dotted, with `[]` for every list element: `message.content[].name` is the tool
name of each content block.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from togi.errors import Refusal, install_line
from togi.records import canonical_json, sha256_text

KNOWN_TYPES = frozenset({"system", "assistant", "user", "result"})
DEFAULT_ALLOW = frozenset(
    {
        "type",
        "subtype",
        "is_error",
        "num_turns",
        "duration_ms",
        "duration_api_ms",
        "total_cost_usd",
        "model",
        "tools[]",
        "message.role",
        "message.model",
        "message.stop_reason",
        "message.content[].type",
        "message.content[].name",
        "message.content[].is_error",
        *(
            f"{prefix}usage.{field}"
            for prefix in ("", "message.")
            for field in (
                "input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            )
        ),
    }
)
INSTALL = install_line("traces")
# Verification sends a found secret to its provider; the reader never makes a network call.
_NO_NETWORK_FILTER = "detect_secrets.filters.common.is_ignored_due_to_verification_policies"

Scanner = Callable[[list[str]], list[str]]

# Fixed patterns for caller-allowed values: an opaque token (24+ characters of a token alphabet
# with both a letter and a digit) or a URL with user:password before its host.
_TOKEN = re.compile(r"[A-Za-z0-9+/=_.~-]{24,}")
_URL_PASSWORD = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@", re.IGNORECASE)
LONG_TOKEN, URL_PASSWORD = "long opaque token", "URL with a password"


def fixed_patterns(texts: list[str]) -> list[str]:
    """The fixed-pattern detectors that fire on any of the strings."""
    types: set[str] = set()
    for text in texts:
        if _URL_PASSWORD.search(text):
            types.add(URL_PASSWORD)
        for token in _TOKEN.findall(text):
            if re.search(r"[A-Za-z]", token) and re.search(r"[0-9]", token):
                types.add(LONG_TOKEN)
    return sorted(types)


def detect_secrets_scanner() -> Scanner:
    """A scanner returning the detector types that fire on any of the strings it is given.

    Refused (exit 2, naming the install line) when the `traces` extra is missing.
    """
    try:
        from detect_secrets.core.scan import scan_line
        from detect_secrets.plugins.high_entropy_strings import HighEntropyStringsPlugin
        from detect_secrets.settings import default_settings, get_plugins
    except ImportError as exc:
        raise Refusal(f"reading a trace needs the traces extra: {INSTALL}") from exc

    def scan(texts: list[str]) -> list[str]:
        types: set[str] = set()
        with default_settings() as settings:
            settings.disable_filters(_NO_NETWORK_FILTER)
            # scan_line searches eagerly and leaves the entropy limit to its caller.
            entropy = {
                p.secret_type: p for p in get_plugins() if isinstance(p, HighEntropyStringsPlugin)
            }
            for text in texts:
                for line in text.splitlines() or [text]:
                    for secret in scan_line(line):
                        plugin = entropy.get(secret.type)
                        value = str(secret.secret_value or "")
                        if plugin is None or (
                            plugin.calculate_shannon_entropy(value) > plugin.entropy_limit
                        ):
                            types.add(secret.type)
        return sorted(types)

    return scan


def digest(value: Any) -> str:
    return "sha256:" + sha256_text(canonical_json(value))


def prefixes(allow: Iterable[str]) -> frozenset[str]:
    """Every container path on the way to an allowlisted field."""
    found: set[str] = set()
    for path in allow:
        parts = path.split(".")
        for i in range(1, len(parts) + 1):
            partial = ".".join(parts[:i])
            if i < len(parts):
                found.add(partial)
            if partial.endswith("[]"):
                found.add(partial[:-2])
    return frozenset(found)


def redact(
    value: Any,
    allow: frozenset[str],
    inner: frozenset[str],
    kept: list[str],
    path: str = "",
    free: list[str] | None = None,
) -> Any:
    """Keep allowlisted leaves, recurse only toward them, hash everything else whole.

    Every kept leaf and every key on the way to one is appended to `kept` for the scanner; a kept
    leaf outside `DEFAULT_ALLOW` is also appended to `free` for the fixed patterns.
    """
    if path in allow and not isinstance(value, dict | list):
        if value is not None:
            kept.append(str(value))
            if free is not None and path not in DEFAULT_ALLOW:
                free.append(str(value))
        return value
    if path and path not in inner:
        return digest(value)
    if isinstance(value, dict):
        kept.extend(str(k) for k in value)
        return {
            k: redact(v, allow, inner, kept, f"{path}.{k}" if path else str(k), free)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v, allow, inner, kept, f"{path}[]", free) for v in value]
    return digest(value)


def redact_transcript(
    lines: Iterable[str], allow: frozenset[str] = DEFAULT_ALLOW, scan: Scanner | None = None
) -> dict[str, Any]:
    """Redact every line into a span; a span is emitted only after its kept values scan clean."""
    scanner = scan or detect_secrets_scanner()
    inner = prefixes(allow)
    spans: list[dict[str, Any]] = []
    counts = {"kept": 0, "dropped": 0, "quarantined": 0}
    for lineno, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            event = None
        if not isinstance(event, dict) or event.get("type") not in KNOWN_TYPES:
            spans.append({"line": lineno, "quarantined": "unknown record"})
            counts["quarantined"] += 1
            continue
        kept: list[str] = []
        free: list[str] = []
        span = redact(event, allow, inner, kept, free=free)
        hits = sorted({*(scanner(kept) if kept else []), *fixed_patterns(free)})
        if hits:
            spans.append({"line": lineno, "dropped": "secret-scanner hit", "detectors": hits})
            counts["dropped"] += 1
            continue
        spans.append({"line": lineno, "span": span})
        counts["kept"] += 1
    return {"spans": spans, **counts}


def read_trace(path: Path, allow: Iterable[str] = (), scan: Scanner | None = None) -> dict:
    """Read one stream-json transcript; `allow` adds field paths to the default allowlist."""
    scanner = scan or detect_secrets_scanner()  # refuse before reading anything
    if not path.is_file():
        raise Refusal(f"no transcript at {path}")
    raw = path.read_bytes()
    text = raw.decode("utf-8", "replace")
    result = redact_transcript(text.splitlines(), DEFAULT_ALLOW | frozenset(allow), scanner)
    return {"source_sha256": sha256_text(text), "bytes": len(raw), **result}
