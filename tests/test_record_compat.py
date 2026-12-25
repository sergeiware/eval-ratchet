"""A store written before draft runs and advisory suites still verifies and compares, and a
record that is neither keeps the canonical form 0.2.2 signed."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from tests.conftest import REPO_ROOT
from tests.helpers import cli_json, write_config
from tests.runs import fixture_run
from togi.store import Store

# Written by togi 0.2.2's own Store (its tests.runs.fixture_run at tag v0.2.2): two runs,
# their chains and the writer's public key, without the private key.
STORE_022 = REPO_ROOT / "tests" / "fixtures" / "store-0.2.2"


def test_given_a_store_written_by_0_2_2_when_verified_and_compared_then_both_accept_it(
    tmp_path: Path,
) -> None:
    records = tmp_path / "rec"
    shutil.copytree(STORE_022, records)
    lines = (records / "runs" / "base" / "records.jsonl").read_text().splitlines()
    assert lines and not any({"draft", "advisory"} & set(json.loads(line)) for line in lines)
    cfg = write_config(tmp_path / "p", records)
    for run_id in ("base", "cand"):
        code, data = cli_json("verify", run_id, "--config", str(cfg))
        assert (code, data.get("chain")) == (0, "ok"), data
    code, data = cli_json("compare", "base", "cand", "--config", str(cfg))
    assert (code, data["verdict"], data["promotable"]) == (0, "keep", True)


def test_given_a_run_that_is_neither_draft_nor_advisory_when_its_records_are_written_then_they_carry_neither_flag(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "rec")
    fixture_run(store, "plain", {"a": "pp"})
    fixture_run(store, "marked", {"a": "pp"}, draft=True, record_fields={"draft": True})
    plain = [json.loads(line) for line in store.records_path("plain").read_text().splitlines()]
    assert not any({"draft", "advisory"} & set(record) for record in plain)
    marked = [json.loads(line) for line in store.records_path("marked").read_text().splitlines()]
    assert all(record["draft"] is True and "advisory" not in record for record in marked)
    assert store.verify("plain").records == store.verify("marked").records == 2
