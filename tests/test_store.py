from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.factories import round_fields, suite_run
from togi.errors import ChainBroken, Refusal
from togi.records import record_digest
from togi.store import Store, genesis_digest, new_run_id


def filled_store(tmp_path: Path, n: int = 3) -> tuple[Store, str, list[str]]:
    store = Store(tmp_path / "records")
    run_id = new_run_id("proj", "suite")
    ids = [f"r{i}" for i in range(n)]
    for i, rid in enumerate(ids):
        store.append_record(run_id, round_fields(record_id=rid, trial=i + 1))
    store.write_suite_run(suite_run(run_id, ids))
    return store, run_id, ids


def rewrite_lines(store: Store, run_id: str, edit) -> None:
    path = store.records_path(run_id)
    lines = path.read_text(encoding="utf-8").splitlines()
    lines = edit(lines)
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")


def test_given_a_project_and_suite_when_a_run_id_is_made_then_it_follows_the_contract_format() -> (
    None
):
    assert re.fullmatch(r"proj-suite-\d{8}T\d{6}Z-[0-9a-f]{8}", new_run_id("proj", "suite"))


def test_given_appended_records_when_verified_then_the_chain_holds(tmp_path: Path) -> None:
    store, run_id, ids = filled_store(tmp_path)
    result = store.verify(run_id)
    assert result.records == 3
    records = store.read_records(run_id)
    assert records[0].previous_record_sha256 == genesis_digest(run_id)
    assert records[1].previous_record_sha256 == records[0].record_sha256
    for rec in records:
        assert rec.record_sha256 == record_digest(rec.model_dump(mode="json"))


def test_given_appended_records_when_inspected_then_case_set_and_artifact_digests_are_bound(
    tmp_path: Path,
) -> None:
    store, run_id, _ = filled_store(tmp_path, n=1)
    rewrite_lines(
        store,
        run_id,
        lambda lines: [
            lines[0].replace('"case_set_sha256":"' + "a" * 64, '"case_set_sha256":"' + "c" * 64)
        ],
    )
    with pytest.raises(ChainBroken, match="payload digest changed"):
        store.verify(run_id)


def test_given_a_changed_payload_when_verified_then_the_run_is_refused(tmp_path: Path) -> None:
    store, run_id, _ = filled_store(tmp_path)

    def flip(lines):
        rec = json.loads(lines[1])
        rec["outcome"] = "fail"
        lines[1] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
        return lines

    rewrite_lines(store, run_id, flip)
    with pytest.raises(ChainBroken, match="line 2 payload digest changed"):
        store.verify(run_id)


def test_given_a_removed_middle_record_when_verified_then_the_missing_link_is_refused(
    tmp_path: Path,
) -> None:
    store, run_id, _ = filled_store(tmp_path)
    rewrite_lines(store, run_id, lambda lines: [lines[0], lines[2]])
    with pytest.raises(ChainBroken, match="line 2 breaks the chain"):
        store.verify(run_id)


def test_given_a_truncated_tail_when_verified_then_membership_refuses(tmp_path: Path) -> None:
    store, run_id, _ = filled_store(tmp_path)
    rewrite_lines(store, run_id, lambda lines: lines[:2])
    with pytest.raises(ChainBroken, match="missing \\['r2'\\]"):
        store.verify(run_id)


def test_given_a_missing_digest_field_when_verified_then_refused(tmp_path: Path) -> None:
    store, run_id, _ = filled_store(tmp_path)

    def drop(lines):
        rec = json.loads(lines[0])
        rec.pop("record_sha256")
        lines[0] = json.dumps(rec)
        return lines

    rewrite_lines(store, run_id, drop)
    with pytest.raises(ChainBroken, match="line 1 is not a valid RoundRecord"):
        store.verify(run_id)


def test_given_an_unknown_run_when_verified_then_refused(tmp_path: Path) -> None:
    with pytest.raises(Refusal, match="no run"):
        Store(tmp_path).verify("proj-suite-20261209T000000Z-00000000")


def test_given_a_path_traversal_run_id_when_used_then_refused(tmp_path: Path) -> None:
    with pytest.raises(Refusal, match="not a safe identifier"):
        Store(tmp_path).run_dir("../escape")


def resign(store: Store, run_id: str, **changes) -> None:
    """Change fields of the only record and recompute its digest, keeping its signature."""

    def edit(lines):
        rec = json.loads(lines[0])
        rec.update(changes)
        rec["record_sha256"] = record_digest(rec)
        return [json.dumps(rec, sort_keys=True, separators=(",", ":"))]

    rewrite_lines(store, run_id, edit)


def test_given_appended_records_when_read_then_each_is_signed_by_the_runner_key(
    tmp_path: Path,
) -> None:
    store, run_id, _ = filled_store(tmp_path)
    writer = store.signer().writer_id
    key = tmp_path / "records" / "keys" / "runner.key"
    assert key.stat().st_mode & 0o777 == 0o600
    assert not key.is_relative_to(store.run_dir(run_id))
    for rec in store.read_records(run_id):
        assert rec.writer_id == writer
        assert rec.signature and rec.signature.startswith("ed25519:")


def test_given_a_stripped_signature_when_verified_then_the_run_is_refused(tmp_path: Path) -> None:
    store, run_id, _ = filled_store(tmp_path, n=1)
    resign(store, run_id, signature=None)
    with pytest.raises(ChainBroken, match="line 1 has no signature"):
        store.verify(run_id)


def test_given_a_record_written_before_signing_when_verified_then_it_is_refused(
    tmp_path: Path,
) -> None:
    store, run_id, _ = filled_store(tmp_path, n=1)
    resign(store, run_id, signature=None, writer_id=None)
    with pytest.raises(ChainBroken, match="unsigned records are refused"):
        store.verify(run_id)


def test_given_a_missing_writer_identity_when_verified_then_the_run_is_refused(
    tmp_path: Path,
) -> None:
    store, run_id, _ = filled_store(tmp_path, n=1)
    resign(store, run_id, writer_id=None)
    with pytest.raises(ChainBroken, match="line 1 has no writer identity"):
        store.verify(run_id)


def test_given_an_unknown_writer_identity_when_verified_then_the_run_is_refused(
    tmp_path: Path,
) -> None:
    store, run_id, _ = filled_store(tmp_path, n=1)
    resign(store, run_id, writer_id="ed25519-" + "0" * 16)
    with pytest.raises(ChainBroken, match="not a writer of this store"):
        store.verify(run_id)


def test_given_a_payload_rehashed_after_signing_when_verified_then_the_signature_fails(
    tmp_path: Path,
) -> None:
    store, run_id, _ = filled_store(tmp_path, n=1)
    resign(store, run_id, outcome="fail")
    with pytest.raises(ChainBroken, match="signature does not verify"):
        store.verify(run_id)


def test_given_a_signature_from_another_key_when_verified_then_the_run_is_refused(
    tmp_path: Path,
) -> None:
    store, run_id, _ = filled_store(tmp_path, n=1)
    (rec,) = store.read_records(run_id)
    forged = Store(tmp_path / "other").signer().sign(rec.record_sha256)
    resign(store, run_id, signature=forged)
    with pytest.raises(ChainBroken, match="signature does not verify"):
        store.verify(run_id)


def test_given_two_stores_when_signers_are_made_then_each_has_its_own_identity(
    tmp_path: Path,
) -> None:
    first = Store(tmp_path / "a").signer().writer_id
    again = Store(tmp_path / "a").signer().writer_id
    other = Store(tmp_path / "b").signer().writer_id
    assert first == again != other
