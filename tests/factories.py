from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from togi.records import SuiteRun

NOW = datetime(2026, 12, 9, 0, 0, 0, tzinfo=UTC)
DIGEST = "a" * 64


def key(**overrides: Any) -> dict[str, Any]:
    base = {
        "agent_model": None,
        "effort": None,
        "harness_commit": "b" * 40,
        "context_generation": None,
        "artifact_digest": None,
        "grants_digest": DIGEST,
        "resource_limits": {"timeout_s": 10},
        "judge_id": None,
        "case_set_sha256": DIGEST,
        "anchor_set_version": None,
        "seal_tier": "score",
    }
    base.update(overrides)
    return base


def round_fields(record_id: str = "r1", case_id: str = "c1", trial: int = 1) -> dict[str, Any]:
    return {
        "record_id": record_id,
        "arm": "baseline",
        "plugin_arm": None,
        "case_id": case_id,
        "trial": trial,
        "invocation_id": "inv-1",
        "writer_id": None,
        "author_family": "claude",
        "seal_tier": "score",
        "dependence": {
            "seed": 1,
            "order_index": 0,
            "host": "h",
            "time_bucket": "2026-12-09T00",
            "provider_cache_state": "none",
            "process_id": 123,
            "dependent_group": None,
        },
        "comparability_key": key(),
        "outcome": "pass",
        "grader_results": [{"type": "exit_code", "passed": True, "blocking": True}],
        "trace_ref": "artifacts/c1/1/stdout.txt",
        "cost_usd": None,
        "wall_seconds": 0.5,
        "admission": None,
        "started_at": NOW.isoformat(),
        "ended_at": NOW.isoformat(),
    }


def suite_run(run_id: str, members: list[str], state: str = "complete") -> SuiteRun:
    return SuiteRun(
        run_id=run_id,
        suite="s",
        arm="baseline",
        split="development",
        candidate_dimension=None,
        case_set_sha256=DIGEST,
        trial_count=1,
        case_ids=["a"],
        member_record_ids=members,
        normalized_key_sha256=DIGEST,
        state=state,
        started_at=NOW,
        ended_at=NOW,
    )
