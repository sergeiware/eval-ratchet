"""A project whose cases carry a model judge played by tests/fakes/judge.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from tests.helpers import cli_json, write_case, write_config
from togi.store import Store

FAKE = Path(__file__).resolve().parent / "fakes" / "judge.py"
DECISION = "decision:docs/plans/example.md#D-8"
PROMPT = "Judge the response against the criterion only.\n"
# One call reserves 1000 input tokens at 1 USD and 100 output tokens at 2 USD per million.
CALL_USD = 0.0012


def judge_table(
    *fake_args: str,
    name: str = "reviewer",
    family: str = "codex",
    model: str = "j-1",
    params: dict[str, Any] | None = None,
    script: Path = FAKE,
) -> str:
    argv = [sys.executable, str(script), *fake_args]
    table = f"""
[judges.models.{name}]
command = {json.dumps(argv)}
model = "{model}"
family = "{family}"
prompt_file = "judges/{name}.md"
max_input_tokens = 1000
max_output_tokens = 100
"""
    if params:
        table += "params = { " + ", ".join(f"{k} = {json.dumps(v)}" for k, v in params.items())
        table += " }\n"
    return table


def budget_table(hard: float = 1.0, model: str = "j-1") -> str:
    return f"""
[budget]
hard_limit_usd = {hard}
limit_source = "{DECISION}"

[budget.pricing."{model}"]
input_usd_per_mtok = 1.0
output_usd_per_mtok = 2.0
"""


def judge_case(
    spec: str,
    blocking: bool = True,
    deterministic: str = "exit_code",
    reply: str = "the reply names GOOD-1",
) -> str:
    """A command case that prints a short reply, with an exit-code grader and a judge."""
    return (
        f"prompt = \"printf '{reply}\\n'\"\n"
        f'[[graders]]\ntype = "{deterministic}"\nspec = {{ equals = 0 }}\n'
        f'[[graders]]\ntype = "llm"\nspec = {spec}\nblocking = {str(blocking).lower()}\n'
    )


POINTWISE = '{ judge = "reviewer", criterion = "The reply names GOOD-1" }'
PAIRWISE = (
    '{ judge = "reviewer", criterion = "The reply names GOOD-1", reference = "reference.txt" }'
)


class JudgedProject:
    def __init__(
        self,
        tmp_path: Path,
        *fake_args: str,
        spec: str = PAIRWISE,
        family: str = "codex",
        author_family: str = "claude",
        hard: float = 1.0,
        extra: str = "",
        blocking: bool = True,
        reference: str = "the reply names nothing\n",
        price_model: str = "j-1",
    ) -> None:
        self.root = tmp_path / "p"
        self.records = tmp_path / "rec"
        self.log = tmp_path / "judge-prompts.jsonl"
        # One token, so the judge id does not take the log, which the judge writes, as one of
        # the files its command runs.
        args = (*fake_args, f"--log={self.log}")
        text = budget_table(hard, price_model) + judge_table(*args, family=family) + extra
        self.cfg = write_config(self.root, self.records, extra=text)
        prompt = self.root / "judges" / "reviewer.md"
        prompt.parent.mkdir(parents=True, exist_ok=True)
        prompt.write_text(PROMPT, encoding="utf-8")
        author = f'author = {{ id = "writer-7", kind = "agent", family = "{author_family}" }}'
        self.case_dir = write_case(
            self.root,
            "a",
            judge_case(spec, blocking),
            files={"reference.txt": reference},
            author=author,
        )
        self.store = Store(self.records)

    def run(self, *args: str) -> tuple[int, Any]:
        return cli_json("run", "--suite", "s", "--config", str(self.cfg), *args)

    def prompts(self) -> list[str]:
        if not self.log.is_file():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def judge_results(self, run_id: str) -> list[dict[str, Any]]:
        (record,) = self.store.read_records(run_id)
        return [g.model_dump() for g in record.grader_results if g.type == "llm"]
