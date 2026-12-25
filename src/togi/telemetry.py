"""OpenTelemetry spans for run, trial and grade (contract section 10), and their OTLP export.

Spans are created through `opentelemetry-api` only. With no `telemetry.otlp_endpoint` they go to
whatever tracer provider the host process installed, which is a no-op unless it installed an SDK.
With an endpoint, togi builds its own SDK provider (the `otel` extra) with a batch span
processor and an OTLP/HTTP exporter, without touching the global provider. An export that fails
logs one `telemetry.export_failed` warning per command and drops the rest of that command's spans,
so an unreachable collector never fails or slows a run beyond one export attempt.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from opentelemetry import trace

from togi import __version__
from togi.errors import ConfigError, install_line

TRACES_PATH = "/v1/traces"
EXPORT_TIMEOUT_S = 5.0
FLUSH_TIMEOUT_MS = 15_000
EXTRA_MISSING = (
    f"telemetry.otlp_endpoint is set but the otel extra is not installed: {install_line('otel')}"
)
# The OTLP exporter's own loggers; their per-attempt errors are replaced by one structured warning.
_EXPORTER_LOGGERS = (
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.exporter.otlp.common.http",
)

_state: dict[str, Any] = {"enabled": True, "endpoint": "", "provider": None, "exporter": None}


def traces_url(endpoint: str) -> str:
    """The OTLP/HTTP traces URL: a base URL gets the `/v1/traces` signal path."""
    parts = urlsplit(endpoint)
    if parts.path in ("", "/"):
        parts = parts._replace(path=TRACES_PATH)
    return urlunsplit(parts)


def _public(url: str) -> str:
    """The URL without user info, query or fragment, safe to log."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _build(endpoint: str, log: Any) -> None:
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import (
            BatchSpanProcessor,
            SpanExporter,
            SpanExportResult,
        )
    except ImportError as exc:
        raise ConfigError(EXTRA_MISSING) from exc

    class _OnceWarningExporter(SpanExporter):
        """Delegates to the OTLP exporter; after one failure it logs once and drops spans."""

        def __init__(self, url: str) -> None:
            self.url = url
            self.inner = OTLPSpanExporter(endpoint=url, timeout=EXPORT_TIMEOUT_S)
            self.log = log
            self.failed = False

        def export(self, spans: Sequence[Any]) -> SpanExportResult:
            if self.failed:
                return SpanExportResult.FAILURE
            try:
                result = self.inner.export(spans)
            except Exception as exc:  # an exporter crash must never reach the run
                result, detail = SpanExportResult.FAILURE, type(exc).__name__
            else:
                detail = "the collector did not accept the batch"
            if result is not SpanExportResult.SUCCESS:
                self.failed = True
                self.log.warning(
                    "telemetry.export_failed",
                    endpoint=_public(self.url),
                    detail=detail,
                    dropped="the remaining spans of this command",
                )
            return result

        def shutdown(self) -> None:
            self.inner.shutdown()

        def force_flush(self, timeout_millis: int = 30_000) -> bool:
            return True

    for name in _EXPORTER_LOGGERS:
        logger = logging.getLogger(name)
        logger.addHandler(logging.NullHandler())
        logger.propagate = False
    exporter = _OnceWarningExporter(traces_url(endpoint))
    provider = TracerProvider(
        resource=Resource.create({"service.name": "togi", "service.version": __version__})
    )
    provider.add_span_processor(BatchSpanProcessor(exporter))
    _state.update(endpoint=endpoint, provider=provider, exporter=exporter)


def configure(enabled: bool, otlp_endpoint: str, log: Any) -> None:
    """Apply the config's `[telemetry]` table; called by every command at config load."""
    _state["enabled"] = enabled
    if not (enabled and otlp_endpoint):
        _drop()
        return
    if _state["provider"] is None or _state["endpoint"] != otlp_endpoint:
        _drop()
        _build(otlp_endpoint, log)
    exporter = _state["exporter"]
    exporter.log = log
    exporter.failed = False


def _drop() -> None:
    provider = _state["provider"]
    if provider is not None:
        provider.shutdown()
    _state.update(endpoint="", provider=None, exporter=None)


def flush() -> None:
    """Send every finished span now; called when a command ends."""
    provider = _state["provider"]
    if provider is not None:
        provider.force_flush(FLUSH_TIMEOUT_MS)


def _tracer() -> trace.Tracer:
    if not _state["enabled"]:
        return trace.NoOpTracer()
    provider = _state["provider"]
    if provider is not None:
        return provider.get_tracer("togi", __version__)
    return trace.get_tracer("togi", __version__)


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[trace.Span]:
    attrs = {k: v for k, v in attributes.items() if v is not None}
    with _tracer().start_as_current_span(name, attributes=attrs) as current:
        yield current


def run_span(run_id: str, suite: str, arm: str) -> Any:
    return span(
        "togi.run",
        **{"togi.run_id": run_id, "togi.suite": suite, "togi.arm": arm},
    )


def trial_span(case_id: str, trial: int, model: str | None) -> Any:
    return span(
        "togi.trial",
        **{
            "togi.case_id": case_id,
            "togi.trial": trial,
            "gen_ai.request.model": model,
        },
    )


def grade_span(grader_type: str) -> Any:
    return span("togi.grade", **{"togi.grader.type": grader_type})
