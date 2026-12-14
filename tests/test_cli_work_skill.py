"""`hive work skill install|remove|status` with a tmp HOME (never the real
~/.claude) and no CLAUDE_CONFIG_DIR unless a test sets one."""

from __future__ import annotations

import os
import shutil

import pytest

from hive_cli.agents import profiles
from hive_cli.app import app
from hive_cli.services import work_skill


@pytest.fixture
def claude_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return home


def _target(home):
    return home / ".claude" / "skills" / "hive-workflow"


def test_install_and_reinstall(cli_runner, claude_home):
    result = cli_runner.invoke(app, ["work", "skill", "install"])
    assert result.exit_code == 0, result.output
    assert str(_target(claude_home)) in result.output
    assert (_target(claude_home) / "SKILL.md").is_file()

    again = cli_runner.invoke(app, ["work", "skill", "install"])
    assert again.exit_code == 0
    assert "already installed" in again.output and "Nothing changed" in again.output


def test_install_refuses_foreign_then_force(cli_runner, claude_home):
    t = _target(claude_home)
    t.mkdir(parents=True)
    (t / "SKILL.md").write_text("mine\n")
    result = cli_runner.invoke(app, ["work", "skill", "install"])
    assert result.exit_code == 1
    assert "--force" in result.output
    assert (t / "SKILL.md").read_text() == "mine\n"

    forced = cli_runner.invoke(app, ["work", "skill", "install", "--force"])
    assert forced.exit_code == 0, forced.output
    assert "Replaced" in forced.output


def test_status_states(cli_runner, claude_home, monkeypatch, tmp_path):
    missing = cli_runner.invoke(app, ["work", "skill", "status"])
    assert missing.exit_code == 1
    assert "hive work skill install" in missing.output

    cli_runner.invoke(app, ["work", "skill", "install"])
    current = cli_runner.invoke(app, ["work", "skill", "status"])
    assert current.exit_code == 0
    assert "current" in current.output

    src = tmp_path / "pkg" / "work" / "plugin" / "skills" / "hive-workflow"
    shutil.copytree(work_skill.SOURCE, src)
    (src / "SKILL.md").write_text("new\n")
    monkeypatch.setattr(work_skill, "SOURCE", src)
    stale = cli_runner.invoke(app, ["work", "skill", "status"])
    assert stale.exit_code == 1
    assert "stale" in stale.output
    assert "Fix: hive work skill install" in stale.output


def test_status_broken_foreign_symlink(cli_runner, claude_home, tmp_path):
    t = _target(claude_home)
    t.parent.mkdir(parents=True)
    os.symlink(tmp_path / "nowhere", t)
    result = cli_runner.invoke(app, ["work", "skill", "status"])
    assert result.exit_code == 1
    assert "broken" in result.output and "--force" in result.output


def test_remove(cli_runner, claude_home):
    cli_runner.invoke(app, ["work", "skill", "install"])
    result = cli_runner.invoke(app, ["work", "skill", "remove"])
    assert result.exit_code == 0
    assert not _target(claude_home).exists()
    again = cli_runner.invoke(app, ["work", "skill", "remove"])
    assert again.exit_code == 0
    assert "not installed" in again.output


def test_profile(cli_runner, claude_home, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "other"))
    result = cli_runner.invoke(app, ["work", "skill", "install", "--profile", "work"])
    assert result.exit_code == 0, result.output
    landed = profiles.get_profiles_root() / "claude" / "work" / "skills"
    assert (landed / "hive-workflow" / "SKILL.md").is_file()
    assert not (claude_home / ".claude" / "skills").exists()
    assert not (tmp_path / "other").exists()

    status = cli_runner.invoke(app, ["work", "skill", "status", "--profile", "work"])
    assert status.exit_code == 0, status.output

    (landed / "hive-workflow" / "SKILL.md").write_text("edited\n")
    refused = cli_runner.invoke(app, ["work", "skill", "install", "--profile", "work"])
    assert refused.exit_code == 1
    assert "--force --profile work" in refused.output


def test_install_honours_claude_config_dir(
    cli_runner, claude_home, monkeypatch, tmp_path
):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    result = cli_runner.invoke(app, ["work", "skill", "install"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "cfg" / "skills" / "hive-workflow" / "SKILL.md").is_file()
    assert not (claude_home / ".claude").exists()


def test_install_into_a_file_prints_an_error(
    cli_runner, claude_home, monkeypatch, tmp_path
):
    not_a_dir = tmp_path / "cfg-file"
    not_a_dir.write_text("x")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(not_a_dir))
    result = cli_runner.invoke(app, ["work", "skill", "install"])
    assert result.exit_code == 1
    assert result.exception is None
    assert "cannot install" in result.output
