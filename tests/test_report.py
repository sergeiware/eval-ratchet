"""`togi report --compare ID --format markdown`: the advisory report a consumer posts on a
pull request. Verdict first, then decisive cases, changed-not-decisive cases with both pass
counts and bounds, cost and wall time per solved case, and refusals; never prompt, transcript,
secret or host-path content."""

from __future__ import annotations

from pathlib import Path

from tests.agents import needs_bwrap
from tests.helpers import cli, cli_json
from tests.runs import Project, compare, compare_project, fixture_run, pair_key

MARKER = "PROMPT-OR-OUTPUT-MARKER-9f2c"


def markdown(cfg: Path, comparison_id: str) -> str:
    result = cli("report", "--compare", comparison_id, "--format", "markdown", "--config", str(cfg))
    assert result.exit_code == 0, result.stderr
    return result.stdout


@needs_bwrap
def test_given_a_held_comparison_of_real_runs_when_reported_then_the_markdown_leads_with_the_verdict_and_carries_no_output_or_paths(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("SECRET_TOKEN_VALUE", MARKER)
    p = Project(tmp_path)
    base = p.run("baseline", p.base)
    cand = p.run("candidate", p.commit(f"echo {MARKER}\necho {MARKER} >&2\nexit 1\n"))
    assert compare(p.cfg, base, cand)[0] == 3

    text = markdown(p.cfg, f"{base}__{cand}")
    assert text.startswith("### Eval comparison: hold-for-confirmation\n")
    sections = ["Decisive cases", "Changed, not decisive", "Cost and wall time", "Refusals"]
    positions = [text.index(f"#### {s}") for s in sections]
    assert positions == sorted(positions)
    assert "| `guard` | regression | suspected | 3/3 | 0/3 | not run |" in text
    assert "| baseline |" in text and "| candidate |" in text
    assert MARKER not in text
    assert str(tmp_path) not in text


def test_given_a_confirmed_comparison_when_reported_then_changed_cases_carry_both_counts_and_bounds(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp", "b": "ppf"}, wall_seconds=2.0)
    fixture_run(store, "cand", {"a": "pff", "b": "fff"}, arm="candidate", minute=5)
    conf = {"purpose": "confirmation", "arms_key": pair_key(store, "base", "cand")}
    fixture_run(store, "base-conf", {"a": "p" * 10}, minute=10, **conf)
    fixture_run(store, "cand-conf", {"a": "f" * 10}, arm="candidate", minute=10, **conf)
    assert compare(cfg, "base", "cand")[0] == 4

    text = markdown(cfg, "base__cand")
    assert text.startswith("### Eval comparison: revert\n")
    assert "Verdict: revert. Promotable: no." in text
    assert "| `a` | regression | confirmed | 3/3 | 1/3 | 10/10 vs 0/10 |" in text
    assert "| `b` | 2/3, failure rate <= 0.86 | 0/3, failure rate <= 1.00 | not run |" in text
    assert "| baseline | `base` | 1 | n/a | 12.0 s |" in text
    assert "| baseline confirmation | `base-conf` |" in text
    assert text.rstrip().endswith("None.")

    code, data = cli_json("report", "--compare", "base__cand", "--config", str(cfg))
    assert code == 0
    assert data["comparison"]["verdict"] == "revert"
    assert data["markdown"] == text


def test_given_a_refused_comparison_when_reported_then_it_says_there_is_no_verdict_and_names_the_differences_without_paths(
    tmp_path: Path,
) -> None:
    cfg, store = compare_project(tmp_path)
    fixture_run(store, "base", {"a": "ppp"})
    fixture_run(store, "cand", {"a": "ppp"}, arm="candidate", minute=5, key_overrides={"effort": "x"})  # fmt: skip
    assert compare(cfg, "base", "cand")[0] == 2
    text = markdown(cfg, "base__cand")
    assert text.startswith("### Eval comparison: refused\n")
    assert "no keep or revert" in text
    assert "effort differs outside the candidate dimension" in text

    assert compare(cfg, "base", "missing")[0] == 2
    text = markdown(cfg, "base__missing")
    assert "no run 'missing' in <path>" in text
    assert str(tmp_path) not in text


def test_given_a_bad_report_request_when_run_then_refused_with_exit_2(tmp_path: Path) -> None:
    cfg, _ = compare_project(tmp_path)
    for args, message in [
        (["--compare", "nope"], "no comparison 'nope'"),
        (["some-run", "--format", "markdown"], "--format markdown needs --compare"),
        (["--compare", "x", "--format", "html"], "must be text or markdown"),
        ([], "give either a RUN_ID or --compare"),
    ]:
        result = cli("report", *args, "--config", str(cfg))
        assert result.exit_code == 2, args
        assert message in result.stderr
