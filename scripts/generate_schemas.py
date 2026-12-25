#!/usr/bin/env python3
"""Write src/togi/schemas/<record>.json from the pydantic models.

Run with `uv run python scripts/generate_schemas.py` after changing a record; the schema test fails
until the committed copies match.
"""

from __future__ import annotations

import json
from pathlib import Path

from togi.records import RECORDS, json_schema

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "src" / "togi" / "schemas"


def render(name: str) -> str:
    return json.dumps(json_schema(name), indent=2, sort_keys=True) + "\n"


def main() -> None:
    SCHEMA_DIR.mkdir(parents=True, exist_ok=True)
    for name in RECORDS:
        (SCHEMA_DIR / f"{name}.json").write_text(render(name), encoding="utf-8")
        print(f"wrote {name}.json")


if __name__ == "__main__":
    main()
