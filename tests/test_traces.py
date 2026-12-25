"""The redacting trace reader, through `togi trace` and the Python API."""

from __future__ import annotations

import base64
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from tests import redaction_corpus as corpus
from tests.agents import KEY_VALUE, install_fake, needs_bwrap, paid_project, run
from tests.helpers import cli, write_config
from togi.traces import DEFAULT_ALLOW, prefixes, read_trace

needs_traces = pytest.mark.skipif(
    importlib.util.find_spec("detect_secrets") is None, reason="the traces extra is not installed"
)
RUN_ID = "t-s-20261209T000000Z-0000abcd"
HASH = re.compile(r"^sha256:[0-9a-f]{64}$")


def planted(tmp_path: Path, text: str | None = None) -> Path:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    art = tmp_path / "rec" / "runs" / RUN_ID / "artifacts" / "a" / "1"
    art.mkdir(parents=True)
    (art / "transcript.jsonl").write_text(text or corpus.transcript(), encoding="utf-8")
    return cfg


def trace(cfg: Path, *extra: str) -> tuple[int, dict[str, Any], str]:
    result = cli("trace", RUN_ID, "--case", "a", "--config", str(cfg), "--json", *extra)
    return result.exit_code, json.loads(result.stdout), result.stdout


def leaks(output: str) -> list[str]:
    """Every planted value, or a distinctive part or encoding of it, found in output."""
    found = []
    for name, value in corpus.PLANTS.items():
        forms = {value, value[len(value) // 3 :], base64.b64encode(value.encode()).decode()}
        found += [name for form in forms if form in output]
    return found


def leaves(value: Any, path: str = "") -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in leaves(v, f"{path}.{k}" if path else k)]
    if isinstance(value, list):
        return [p for v in value for p in leaves(v, f"{path}[]")]
    return [(path, value)]


@needs_traces
def test_given_the_redaction_corpus_when_read_then_no_planted_credential_leaks(
    tmp_path: Path,
) -> None:
    code, data, raw = trace(planted(tmp_path))
    assert code == 0, data
    assert leaks(raw) == []
    lines = {s["line"]: s for s in data["spans"]}
    assert {n for n, s in lines.items() if "dropped" in s} == {5, 6, 7}
    assert {n for n, s in lines.items() if "quarantined" in s} == {8, 9}
    assert (data["kept"], data["dropped"], data["quarantined"]) == (5, 3, 2)
    assert "GitHub Token" in lines[5]["detectors"]


@needs_traces
def test_given_the_corpus_with_message_text_allowed_when_read_then_text_with_a_hit_is_dropped(
    tmp_path: Path,
) -> None:
    code, data, raw = trace(planted(tmp_path), "--allow", "message.content[].text")
    assert code == 0, data
    assert leaks(raw) == []
    lines = {s["line"]: s for s in data["spans"]}
    assert lines[2]["dropped"] == "secret-scanner hit"
    assert "AWS Access Key" in lines[2]["detectors"]
    texts = [b.get("text") for b in lines[3]["span"]["message"]["content"]]
    assert corpus.SAFE_TEXT in texts


@needs_traces
def test_given_a_read_trace_when_inspected_then_every_value_is_allowlisted_or_a_hash(
    tmp_path: Path,
) -> None:
    planted(tmp_path)
    path = tmp_path / "rec" / "runs" / RUN_ID / "artifacts" / "a" / "1" / "transcript.jsonl"
    data = read_trace(path)
    for span in (s["span"] for s in data["spans"] if "span" in s):
        for path_name, value in leaves(span):
            assert path_name in DEFAULT_ALLOW or (isinstance(value, str) and HASH.match(value)), (
                path_name
            )
    tool_use = data["spans"][2]["span"]["message"]["content"][1]
    assert tool_use["name"] == "Bash"
    assert HASH.match(tool_use["input"])
    assert data["spans"][-1]["span"]["usage"]["output_tokens"] == 70


def test_given_two_equal_values_when_redacted_then_their_hashes_match() -> None:
    from togi.traces import redact_transcript

    same = json.dumps({"type": "user", "message": {"content": "x"}})
    data = redact_transcript([same, same], scan=lambda texts: [])
    first, second = (s["span"]["message"]["content"] for s in data["spans"])
    assert first == second and HASH.match(first)


@pytest.mark.parametrize(
    ("label", "text"),
    [
        ("novel token", "the session cookie is " + "q8Rk2LmZ" + "7vXp4NcT" + "9wYb3HdF"),
        ("url password", "clone from https://deploy:" + "hunter2" + "@git.example.invalid/r"),
    ],
)
def test_given_an_allowed_text_field_that_the_scanner_misses_when_redacted_then_the_span_is_dropped(
    label: str, text: str
) -> None:
    from togi.traces import redact_transcript

    line = json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
    )
    allow = DEFAULT_ALLOW | {"message.content[].text"}
    data = redact_transcript([line], allow, scan=lambda texts: [])
    assert data["dropped"] == 1, label
    assert text not in json.dumps(data)
    safe = json.dumps({"type": "assistant", "message": {"model": "claude-sonnet-4-5-20250929"}})
    assert redact_transcript([safe], allow, scan=lambda texts: [])["kept"] == 1


def test_given_nested_allow_paths_when_prefixed_then_list_containers_are_walked() -> None:
    assert {"message", "message.content", "message.content[]", "tools"} <= prefixes(DEFAULT_ALLOW)


def test_given_no_traces_extra_when_a_trace_is_read_then_it_is_refused_with_the_install_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "detect_secrets", None)
    monkeypatch.setitem(sys.modules, "detect_secrets.core.scan", None)
    code, data, raw = trace(planted(tmp_path))
    assert code == 2
    assert "togi[traces]" in data["error"]
    assert leaks(raw) == []


def test_given_a_scanner_that_fails_mid_read_when_a_trace_is_read_then_nothing_is_returned(
    tmp_path: Path,
) -> None:
    planted(tmp_path)
    path = tmp_path / "rec" / "runs" / RUN_ID / "artifacts" / "a" / "1" / "transcript.jsonl"
    calls = []

    def flaky(texts: list[str]) -> list[str]:
        calls.append(texts)
        if len(calls) > 2:
            raise RuntimeError("scanner crashed")
        return []

    with pytest.raises(RuntimeError):
        read_trace(path, scan=flaky)


@needs_traces
def test_given_no_transcript_when_a_trace_is_read_then_it_is_refused(tmp_path: Path) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    result = cli("trace", RUN_ID, "--case", "a", "--config", str(cfg), "--json")
    assert result.exit_code == 2
    assert "no transcript" in json.loads(result.stdout)["error"]


@needs_bwrap
@needs_traces
def test_given_a_claude_cli_trial_when_its_transcript_is_read_then_the_credential_never_appears(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = {"result": "HELLO-7", "env_values": ["DUMMY_PROVIDER_KEY"], "tools": ["Bash"]}
    install_fake(tmp_path, monkeypatch, spec)
    case = 'prompt = "Say it."\ngrants = ["Bash"]\n[[graders]]\ntype = "regex"\n'
    case += 'spec = { target = "stdout", pattern = "HELLO-7" }\n'
    cfg = paid_project(tmp_path, monkeypatch, "claude-cli", case)
    code, data = run(cfg)
    assert code == 0, data
    (transcript,) = (tmp_path / "rec" / "runs").glob("*/artifacts/a/1/transcript.jsonl")
    assert KEY_VALUE in transcript.read_text()  # the fake's probe line carries it
    result = cli("trace", data["run"]["run_id"], "--case", "a", "--config", str(cfg), "--json")
    assert result.exit_code == 0
    assert KEY_VALUE not in result.stdout
    spans = json.loads(result.stdout)["spans"]
    assert any(s.get("quarantined") for s in spans)
    assert any(s.get("span", {}).get("type") == "result" for s in spans)
