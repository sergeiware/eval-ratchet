from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest
from pydantic import ValidationError

from tests.conftest import REPO_ROOT
from tests.factories import round_fields
from togi.records import (
    KEY_FIELDS,
    RECORDS,
    Comparison,
    PromotionRefused,
    RoundRecord,
    json_schema,
    require_promotable,
)

SCHEMA_DIR = REPO_ROOT / "src" / "togi" / "schemas"


def committed_schema(name: str) -> dict:
    return json.loads((SCHEMA_DIR / f"{name}.json").read_text(encoding="utf-8"))


def mismatched_schemas(schema_dir: Path) -> list[str]:
    bad = []
    for name in RECORDS:
        path = schema_dir / f"{name}.json"
        if not path.is_file() or json.loads(path.read_text(encoding="utf-8")) != json_schema(name):
            bad.append(name)
    return bad


def full_record(**overrides) -> dict:
    fields = round_fields()
    fields.update(
        run_id="run-1",
        previous_record_sha256="0" * 64,
        record_sha256="1" * 64,
        signature=None,
    )
    fields.update(overrides)
    return fields


def test_given_the_models_when_schemas_are_generated_then_committed_copies_match() -> None:
    assert mismatched_schemas(SCHEMA_DIR) == []
    assert sorted(p.stem for p in SCHEMA_DIR.glob("*.json")) == sorted(RECORDS)


def test_given_a_stale_committed_schema_when_checked_then_the_check_names_the_record(
    tmp_path: Path,
) -> None:
    for name in RECORDS:
        (tmp_path / f"{name}.json").write_text(json.dumps(json_schema(name)), encoding="utf-8")
    stale = committed_schema("suite_run")
    stale["properties"].pop("trial_count")
    (tmp_path / "suite_run.json").write_text(json.dumps(stale), encoding="utf-8")
    assert mismatched_schemas(tmp_path) == ["suite_run"]


def test_given_every_record_when_its_schema_is_read_then_it_carries_schema_version() -> None:
    for name in RECORDS:
        assert "schema_version" in committed_schema(name)["properties"], name


@pytest.mark.parametrize("missing", KEY_FIELDS)
def test_given_a_round_record_missing_a_key_field_when_loaded_then_it_is_rejected(
    missing: str,
) -> None:
    data = full_record()
    data["comparability_key"].pop(missing)
    with pytest.raises(ValidationError, match=missing):
        RoundRecord.model_validate(data)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(data, committed_schema("round_record"))


def test_given_a_complete_round_record_when_loaded_then_it_is_accepted() -> None:
    record = RoundRecord.model_validate(full_record())
    jsonschema.validate(record.model_dump(mode="json"), committed_schema("round_record"))
    assert record.comparability_key.seal_tier == "score"


@pytest.mark.parametrize(
    "overrides",
    [
        {"trace_ref": "USER: please fix the bug\nASSISTANT: sure, here is the diff"},
        {"transcript": "USER: hi"},
    ],
    ids=["content-in-trace-ref", "transcript-field"],
)
def test_given_transcript_content_instead_of_a_trace_ref_when_loaded_then_rejected(
    overrides: dict,
) -> None:
    with pytest.raises(ValidationError):
        RoundRecord.model_validate(full_record(**overrides))


def test_given_a_hold_for_confirmation_comparison_when_serialized_and_loaded_then_verdict_kept_and_promotion_refused() -> (
    None
):
    cmp = Comparison(
        baseline_run_id="a",
        candidate_run_id="b",
        candidate_dimension="artifact_digest",
        key_diff=["artifact_digest"],
        arms_key="k",
        verdict="hold-for-confirmation",
        promotable=False,
        confirmation_plan=None,
        confirmation_attempts=[],
        reduction=None,
    )
    data = json.loads(cmp.model_dump_json())
    jsonschema.validate(data, committed_schema("comparison"))
    loaded = Comparison.model_validate(data)
    assert loaded.verdict == "hold-for-confirmation"
    with pytest.raises(PromotionRefused):
        require_promotable(loaded)

    data["promotable"] = True
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(data, committed_schema("comparison"))
    with pytest.raises(ValidationError, match="never promotable"):
        Comparison.model_validate(data)


def test_given_a_keep_comparison_when_checked_then_promotion_is_allowed() -> None:
    cmp = Comparison(
        baseline_run_id="a",
        candidate_run_id="b",
        candidate_dimension="artifact_digest",
        key_diff=["artifact_digest"],
        arms_key="k",
        verdict="keep",
        promotable=True,
        confirmation_plan=None,
        confirmation_attempts=[],
        reduction=None,
    )
    require_promotable(cmp)
