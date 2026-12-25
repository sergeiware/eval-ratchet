from __future__ import annotations

from pathlib import Path

import pytest

from tests.agents import needs_bwrap
from tests.conftest import make_repo
from tests.helpers import cli, write_case, write_config
from togi import load_config
from togi.errors import ConfigError

PASSING = """
prompt = "true"

[[graders]]
type = "exit_code"
spec = { equals = 0 }
"""


def test_given_an_unknown_top_level_key_when_validated_then_exit_2_naming_it(
    tmp_path: Path,
) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra="bogus_key = 1\n")
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 2
    assert "bogus_key: unknown key" in result.stderr


def test_given_an_unknown_key_in_a_known_section_when_loaded_then_it_is_named(
    tmp_path: Path,
) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra="[gate]\nblockng = true\n")
    with pytest.raises(ConfigError, match=r"gate\.blockng: unknown key"):
        load_config(cfg)


def test_given_an_unknown_runner_table_when_validated_then_exit_2_naming_it(tmp_path: Path) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra="[runners.nosuch]\nx = 1\n")
    write_case(tmp_path / "p", "c1", PASSING)
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 2
    assert "unknown runner 'nosuch'" in result.stderr


def test_given_an_unknown_runner_setting_when_validated_then_exit_2_naming_it(
    tmp_path: Path,
) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra="[runners.command]\ntimeot_s = 5\n")
    write_case(tmp_path / "p", "c1", PASSING)
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 2
    assert "runners.command" in result.stderr and "timeot_s" in result.stderr


def test_given_an_unknown_grader_type_when_validated_then_exit_2_naming_it(tmp_path: Path) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    write_case(
        tmp_path / "p",
        "c1",
        PASSING + '\n[[graders]]\ntype = "smell_test"\nspec = {}\n',
    )
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 2
    assert "unknown grader 'smell_test'" in result.stderr


def test_given_an_unknown_case_key_when_validated_then_exit_2_naming_it(tmp_path: Path) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    write_case(tmp_path / "p", "c1", 'surprise = "x"\n' + PASSING)
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 2
    assert "surprise: unknown key" in result.stderr


def test_given_a_bad_grader_spec_when_validated_then_exit_2_naming_the_grader(
    tmp_path: Path,
) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    write_case(
        tmp_path / "p",
        "c1",
        'prompt = "true"\n[[graders]]\ntype = "exit_code"\nspec = { equal = 0 }\n',
    )
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 2
    assert "grader 'exit_code' spec" in result.stderr


def test_given_a_case_without_a_blocking_grader_when_validated_then_refused(tmp_path: Path) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    write_case(
        tmp_path / "p",
        "c1",
        'prompt = "true"\n[[graders]]\ntype = "exit_code"\nspec = { equals = 0 }\nblocking = false\n',
    )
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 2
    assert "at least one blocking deterministic grader" in result.stderr


def test_given_a_case_id_that_differs_from_its_directory_when_validated_then_refused(
    tmp_path: Path,
) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    case_dir = write_case(tmp_path / "p", "c1", PASSING)
    text = (case_dir / "case.toml").read_text().replace('case_id = "c1"', 'case_id = "other"')
    (case_dir / "case.toml").write_text(text)
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 2
    assert "differs from its directory name" in result.stderr


def test_given_a_valid_config_and_case_when_validated_then_exit_0(tmp_path: Path) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    write_case(tmp_path / "p", "c1", PASSING)
    result = cli("validate", "--config", str(cfg))
    assert result.exit_code == 0, result.stderr
    assert "s: 1 case(s)" in result.stdout


def test_given_records_dir_inside_the_repository_when_loaded_then_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    make_repo(repo, {"README.md": "x\n"})
    cfg = write_config(repo, repo / "state" / "records")
    with pytest.raises(ConfigError, match="project.records_dir: .* is inside the repository"):
        load_config(cfg)
    assert cli("validate", "--config", str(cfg)).exit_code == 2


def test_given_records_dir_relative_and_inside_a_plain_directory_when_loaded_then_refused(
    tmp_path: Path,
) -> None:
    cfg = write_config(tmp_path / "p", Path("records"))
    with pytest.raises(ConfigError, match="inside the repository"):
        load_config(cfg)


def test_given_records_dir_with_tilde_when_loaded_then_it_expands_and_is_created_on_demand(
    tmp_path: Path, isolated_home: Path
) -> None:
    cfg = load_config(write_config(tmp_path / "p", Path("~/state/togi")))
    assert cfg.records_path == (isolated_home / "state" / "togi").resolve()
    assert not cfg.records_path.exists()
    assert cfg.records_dir().is_dir()


def test_given_scratch_root_inside_a_repository_when_loaded_then_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    make_repo(repo, {"README.md": "x\n"})
    cfg = write_config(
        tmp_path / "p", tmp_path / "rec", extra=f'[seal]\nscratch_root = "{repo}/tmp"\n'
    )
    # [seal] appears twice in this file; rewrite to a single table.
    text = cfg.read_text().replace("[seal]\nmin_free_mb = 0\n", "")
    cfg.write_text(text)
    with pytest.raises(ConfigError, match="seal.scratch_root: .* is inside a repository"):
        load_config(cfg)


def test_given_no_config_file_when_validated_then_exit_2(tmp_path: Path) -> None:
    result = cli("validate", "--config", str(tmp_path / "missing.toml"))
    assert result.exit_code == 2
    assert "config file not found" in result.stderr


def test_given_the_config_edited_between_commands_when_read_then_the_new_value_applies(
    tmp_path: Path,
) -> None:
    cfg = write_config(tmp_path / "p", tmp_path / "rec")
    write_case(tmp_path / "p", "c1", PASSING)
    assert cli("validate", "--config", str(cfg)).exit_code == 0
    cfg.write_text(cfg.read_text() + "late_key = true\n")
    assert cli("validate", "--config", str(cfg)).exit_code == 2


@needs_bwrap
@pytest.mark.parametrize("prefix", ["~", "$HOME", "${HOME}"])
def test_given_an_admission_command_under_home_when_a_suite_runs_then_its_path_expands(
    tmp_path: Path, isolated_home: Path, prefix: str
) -> None:
    script = isolated_home / "bin" / "admit.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\necho admitted\n")
    script.chmod(0o755)
    extra = f'\n[admission]\ncommand = ["{prefix}/bin/admit.sh"]\n'
    cfg = write_config(tmp_path / "p", tmp_path / "rec", extra=extra)
    write_case(tmp_path / "p", "a", PASSING)
    result = cli("run", "--suite", "s", "--config", str(cfg))
    assert result.exit_code == 0, result.stderr


@pytest.mark.parametrize("prefix", ["$HOME", "${HOME}"])
def test_given_records_and_scratch_dirs_under_home_when_loaded_then_both_expand(
    tmp_path: Path, isolated_home: Path, prefix: str
) -> None:
    cfg = write_config(tmp_path / "p", Path(f"{prefix}/state/rec"))
    scratch = f'[seal]\nscratch_root = "{prefix}/scratch"\n'
    cfg.write_text(cfg.read_text().replace("[seal]\n", scratch))
    loaded = load_config(cfg)
    assert loaded.records_path == (isolated_home / "state" / "rec").resolve()
    assert loaded.scratch_path == (isolated_home / "scratch").resolve()
