# Contributing

```bash
uv sync --all-extras
uv run ruff format --check src tests scripts
uv run ruff check src tests scripts
uv run pytest
python3 scripts/hygiene.py
```

Every change lands through a pull request with green CI and is squash-merged. Tests describe
behaviour at the real entry point (the CLI, the Python API or the MCP server) first; a
function-level test is added only where the behaviour cannot be reached from one.

A change to a record, the config schema, a runner or grader protocol, or the CLI's exit codes is a
contract change: update [docs/contracts.md](docs/contracts.md), regenerate the JSON Schemas
(`uv run python scripts/generate_schemas.py`), and add a `CHANGELOG.md` entry.

The tests use a stand-in for `claude`, so they cannot notice a Claude Code release that breaks a
trial's isolation. Before each release, and after a change to the sandbox or the Claude Code
runners, run the check against the current Claude Code release on a Linux host:

```bash
uv run python scripts/check_isolation.py
```

It probes only a Bash call and a `PreToolUse` hook, not the `Read` and `Edit` deny rules or an
MCP server. It talks to a fake API server on this machine and uses a made-up key, so it calls no model.

Never weaken a grader, edit a case's expected outcome, or special-case a case to make a run pass.
If a case cannot be passed honestly, say so in the pull request.
