"""togi: keep a harness change only when no reliable eval case got worse.

Python API (contract section 9)::

    from togi import load_config, run_suite, compare_runs, report, verify_run

    cfg = load_config("togi.toml")
    run = run_suite(cfg, suite="example", arm="baseline")
    cmp = compare_runs(cfg, "latest", candidate_run_id)
"""

from __future__ import annotations

from typing import Any

__version__ = "0.4.0"

_API = {
    "load_config": "togi.config",
    "run_suite": "togi.engine",
    "report": "togi.engine",
    "verify_run": "togi.engine",
    "compare_runs": "togi.compare",
    "rerun_comparison": "togi.compare",
    "require_promotable": "togi.records",
    "useful_rounds": "togi.rounds",
    "mark_useful": "togi.rounds",
    "DETERRENCE_SENTENCE": "togi.integrity",
    "fix_brief_header": "togi.integrity",
    "check_fix_diff": "togi.integrity",
    "record_verdict": "togi.integrity",
    "fix_gate": "togi.integrity",
    "judge_id": "togi.judges",
    "approve_policy": "togi.judges",
    "load_label_set": "togi.calibrate",
    "calibrate_judge": "togi.calibrate",
    "review_revert": "togi.rounds",
}

__all__ = ["__version__", *_API]


def __getattr__(name: str) -> Any:
    if name in _API:
        from importlib import import_module

        return getattr(import_module(_API[name]), name)
    raise AttributeError(f"module 'togi' has no attribute {name!r}")
