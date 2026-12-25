"""Spans and their OTLP export (contract section 10), driven through `togi run`."""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from tests.agents import needs_bwrap
from tests.helpers import cli, write_case, write_config
from togi import load_config, run_suite, telemetry, verify_run

needs_otel = pytest.mark.skipif(
    importlib.util.find_spec("opentelemetry.sdk") is None
    or importlib.util.find_spec("opentelemetry.exporter.otlp.proto.http") is None,
    reason="the otel extra is not installed",
)
PROMPT_MARKER = "PROMPT-MARKER-DO-NOT-EXPORT"
PASSING = (
    f'prompt = "echo {PROMPT_MARKER}"\n[[graders]]\ntype = "exit_code"\nspec = {{ equals = 0 }}\n'
)


@pytest.fixture(autouse=True)
def reset_telemetry() -> Iterator[None]:
    yield
    telemetry.configure(True, "", None)


def project(tmp_path: Path, telemetry_table: str = "") -> Path:
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra=telemetry_table)
    write_case(tmp_path / "p", "a", PASSING)
    return cfg


def endpoint_table(url: str) -> str:
    return f'\n[telemetry]\notlp_endpoint = "{url}"\n'


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def warnings(stderr: str) -> list[dict[str, Any]]:
    events = [json.loads(line) for line in stderr.splitlines() if line.startswith("{")]
    return [e for e in events if e["level"] == "warning"]


@pytest.fixture
def collector() -> Iterator[tuple[str, list[tuple[str, bytes]]]]:
    """A local OTLP/HTTP collector that records each request's path and body."""
    received: list[tuple[str, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", received
    server.shutdown()
    server.server_close()


@needs_bwrap
@needs_otel
def test_given_an_unreachable_endpoint_when_run_then_the_run_completes_and_logs_one_warning(
    tmp_path: Path,
) -> None:
    cfg = project(tmp_path, endpoint_table(f"http://127.0.0.1:{closed_port()}"))
    result = cli("run", "--suite", "s", "--trials", "3", "--config", str(cfg))
    assert result.exit_code == 0
    found = warnings(result.stderr)
    assert [w["event"] for w in found] == ["telemetry.export_failed"]
    assert result.stdout.strip().startswith("t-s-")


@needs_bwrap
@needs_otel
def test_given_a_collector_when_run_then_it_receives_the_contract_spans_and_no_prompt(
    tmp_path: Path, collector: tuple[str, list[tuple[str, bytes]]]
) -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    url, received = collector
    cfg = project(tmp_path, endpoint_table(url))
    result = cli("run", "--suite", "s", "--config", str(cfg), "--json")
    assert result.exit_code == 0 and warnings(result.stderr) == []
    run_id = json.loads(result.stdout)["run"]["run_id"]
    assert received and {path for path, _ in received} == {"/v1/traces"}
    spans: dict[str, dict[str, Any]] = {}
    resource: dict[str, Any] = {}
    for _, body in received:
        request = ExportTraceServiceRequest.FromString(body)
        for rs in request.resource_spans:
            resource.update({a.key: a.value.string_value for a in rs.resource.attributes})
            for ss in rs.scope_spans:
                for s in ss.spans:
                    spans[s.name] = {
                        a.key: a.value.string_value or a.value.int_value for a in s.attributes
                    }
    assert resource["service.name"] == "togi"
    assert spans["togi.run"] == {
        "togi.run_id": run_id,
        "togi.suite": "s",
        "togi.arm": "baseline",
    }
    assert spans["togi.trial"] == {"togi.case_id": "a", "togi.trial": 1}
    assert spans["togi.grade"] == {"togi.grader.type": "exit_code"}
    assert all(PROMPT_MARKER.encode() not in body for _, body in received)


def test_given_an_endpoint_without_the_otel_extra_when_run_then_exit_2_names_the_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "opentelemetry.sdk.trace", None)
    cfg = project(tmp_path, endpoint_table("http://127.0.0.1:4318"))
    result = cli("run", "--suite", "s", "--config", str(cfg))
    assert result.exit_code == 2
    assert "uv tool install 'togi[otel] @ git+https://github.com/sergeiware/togi'" in result.stderr


@needs_bwrap
@needs_otel
def test_given_an_sdk_provider_when_a_suite_runs_then_run_trial_and_grade_spans_are_created(
    tmp_path: Path,
) -> None:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    if trace.get_tracer_provider() is not provider:
        pytest.skip("another test installed the global tracer provider first")
    cfg = project(tmp_path)
    run = run_suite(load_config(cfg), "s")
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert {"togi.run", "togi.trial", "togi.grade"} <= set(spans)
    assert spans["togi.run"].attributes["togi.run_id"] == run.run_id
    assert spans["togi.trial"].attributes["togi.case_id"] == "a"
    assert verify_run(load_config(cfg), run.run_id)["chain"] == "ok"

    exporter.clear()
    disabled = project(tmp_path / "off", "\n[telemetry]\nenabled = false\n")
    assert cli("run", "--suite", "s", "--config", str(disabled)).exit_code == 0
    assert exporter.get_finished_spans() == ()
