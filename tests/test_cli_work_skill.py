"""`hive work skill install|remove|status` with a tmp HOME (never the real
~/.claude, ~/.copilot, ~/.codex or ~/.agents), no CLAUDE_CONFIG_DIR,
COPILOT_HOME or CODEX_HOME unless a test sets one, and a tmp /etc/codex.
`claude_home` makes ~/.claude, so Claude counts as detected."""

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
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setattr(work_skill, "SYSTEM_CODEX_DIR", tmp_path / "etc-codex")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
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
    (tmp_path / "other").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "other"))
    result = cli_runner.invoke(app, ["work", "skill", "install", "--profile", "work"])
    assert result.exit_code == 0, result.output
    landed = profiles.get_profiles_root() / "claude" / "work" / "skills"
    assert (landed / "hive-workflow" / "SKILL.md").is_file()
    assert not (claude_home / ".claude" / "skills").exists()
    assert not (tmp_path / "other" / "skills").exists()

    status = cli_runner.invoke(app, ["work", "skill", "status", "--profile", "work"])
    assert status.exit_code == 0, status.output

    (landed / "hive-workflow" / "SKILL.md").write_text("edited\n")
    refused = cli_runner.invoke(app, ["work", "skill", "install", "--profile", "work"])
    assert refused.exit_code == 1
    assert "--force --profile work" in refused.output


def test_install_honours_claude_config_dir(
    cli_runner, claude_home, monkeypatch, tmp_path
):
    (tmp_path / "cfg").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    result = cli_runner.invoke(app, ["work", "skill", "install"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "cfg" / "skills" / "hive-workflow" / "SKILL.md").is_file()
    assert not (claude_home / ".claude" / "skills").exists()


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


# --- --agent ------------------------------------------------------------------


def _shared(home):
    return home / ".agents" / "skills" / "hive-workflow"


def _run(cli_runner, *args):
    return cli_runner.invoke(app, ["work", "skill", *args])


_SKIP_COPILOT = "skipped copilot: not found (~/.copilot)\n"
_SKIP_CODEX = "skipped codex: not found (~/.codex)\n"


def test_default_with_only_claude_detected(cli_runner, claude_home):
    result = _run(cli_runner, "install")
    assert result.exit_code == 0, result.output
    assert result.output == (
        _SKIP_CODEX
        + _SKIP_COPILOT
        + f"Installed /hive-workflow into {_target(claude_home)}.\n"
    )
    assert not (claude_home / ".agents").exists()


def test_default_covers_every_detected_agent(cli_runner, claude_home):
    (claude_home / ".codex").mkdir()
    (claude_home / ".copilot").mkdir()
    claude, shared = _target(claude_home), _shared(claude_home)
    result = _run(cli_runner, "install")
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"claude: Installed /hive-workflow into {claude}.\n"
        f"codex, copilot: Installed /hive-workflow into {shared}.\n"
    )
    status = _run(cli_runner, "status")
    assert status.exit_code == 0
    gone = _run(cli_runner, "remove")
    assert gone.exit_code == 0
    assert not claude.exists() and not shared.exists()


def test_default_detects_through_env_and_etc(
    cli_runner, claude_home, monkeypatch, tmp_path
):
    copilot = tmp_path / "copilot-home"
    copilot.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(copilot))
    monkeypatch.setenv("CODEX_HOME", "")  # empty: falls back to ~/.codex
    result = _run(cli_runner, "install")
    assert _SKIP_CODEX in result.output
    assert f"copilot: Installed /hive-workflow into {_shared(claude_home)}." in (
        result.output
    )
    assert not (copilot / "skills").exists()

    (tmp_path / "etc-codex").mkdir()
    again = _run(cli_runner, "install")
    assert "skipped" not in again.output
    assert "codex, copilot: /hive-workflow is already installed" in again.output


def test_default_codex_home_not_found_names_it(
    cli_runner, claude_home, monkeypatch, tmp_path
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "nope"))
    result = _run(cli_runner, "status")
    assert f"skipped codex: not found ($CODEX_HOME={tmp_path / 'nope'})" in (
        result.output
    )


def test_default_with_nothing_detected(cli_runner, claude_home):
    (claude_home / ".claude").rmdir()
    install = _run(cli_runner, "install")
    assert install.exit_code == 0, install.output
    assert "skipped claude: not found (~/.claude)" in install.output
    assert _SKIP_CODEX in install.output and _SKIP_COPILOT in install.output
    assert "No supported agent found; nothing installed." in install.output
    assert list(claude_home.iterdir()) == []

    status = _run(cli_runner, "status")
    assert status.exit_code == 1
    assert "No supported agent found." in status.output

    remove = _run(cli_runner, "remove")
    assert remove.exit_code == 0
    assert "nothing removed" in remove.output


def test_default_profile_skips_codex(cli_runner, claude_home):
    (claude_home / ".codex").mkdir()
    (claude_home / ".copilot").mkdir()
    result = _run(cli_runner, "install", "--profile", "work")
    assert result.exit_code == 0, result.output
    assert "skipped codex: Codex has no per-profile skills folder" in result.output
    root = profiles.get_profiles_root()
    for agent in ("claude", "copilot"):
        assert (root / agent / "work" / "skills" / "hive-workflow").is_dir()
    assert not (claude_home / ".agents").exists()
    assert _run(cli_runner, "status", "--profile", "work").exit_code == 0


def test_explicit_agent_installs_when_not_detected(cli_runner, claude_home):
    result = _run(cli_runner, "install", "--agent", "codex")
    assert result.exit_code == 0, result.output
    assert "skipped" not in result.output
    assert (_shared(claude_home) / "SKILL.md").is_file()


@pytest.mark.parametrize("agent", ["codex", "copilot"])
def test_agent_install_status_remove(cli_runner, claude_home, agent, monkeypatch):
    monkeypatch.setenv("COPILOT_HOME", str(claude_home / "copilot-home"))
    shared = _shared(claude_home)
    missing = _run(cli_runner, "status", "--agent", agent)
    assert missing.exit_code == 1
    assert f"Fix: hive work skill install --agent {agent}" in missing.output

    result = _run(cli_runner, "install", "--agent", agent)
    assert result.exit_code == 0, result.output
    assert result.output == f"Installed /hive-workflow into {shared}.\n"
    assert (shared / "SKILL.md").is_file()
    assert not (claude_home / ".claude" / "skills").exists()
    assert not (claude_home / "copilot-home").exists()

    current = _run(cli_runner, "status", "--agent", agent)
    assert current.exit_code == 0
    assert current.output == f"current: {shared}\n"

    gone = _run(cli_runner, "remove", "--agent", agent)
    assert gone.output == f"Removed /hive-workflow from {shared}.\n"
    assert not shared.exists()


def test_agent_all_one_shared_copy(cli_runner, claude_home):
    claude, shared = _target(claude_home), _shared(claude_home)
    result = _run(cli_runner, "install", "--agent", "all")
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"claude: Installed /hive-workflow into {claude}.\n"
        f"codex, copilot: Installed /hive-workflow into {shared}.\n"
    )
    assert (claude / "SKILL.md").is_file() and (shared / "SKILL.md").is_file()

    same = _run(cli_runner, "install", "--agent", "codex", "--agent", "copilot")
    assert same.output.startswith("codex, copilot: /hive-workflow is already")
    assert same.output.count("\n") == 1

    status = _run(cli_runner, "status", "--agent", "all")
    assert status.exit_code == 0
    assert (
        status.output
        == f"claude: current: {claude}\ncodex, copilot: current: {shared}\n"
    )

    gone = _run(cli_runner, "remove", "--agent", "all")
    assert gone.output == (
        f"claude: Removed /hive-workflow from {claude}.\n"
        f"codex, copilot: Removed /hive-workflow from {shared}.\n"
    )


def test_status_mixed_states_exits_1(cli_runner, claude_home):
    _run(cli_runner, "install")
    result = _run(cli_runner, "status", "--agent", "all")
    assert result.exit_code == 1
    assert f"claude: current: {_target(claude_home)}" in result.output
    assert f"codex, copilot: missing: {_shared(claude_home)}" in result.output
    assert "  Fix: hive work skill install --agent codex" in result.output
    assert "Fix: hive work skill install\n" not in result.output


def test_agent_all_refuses_foreign_before_writing(cli_runner, claude_home):
    shared = _shared(claude_home)
    shared.mkdir(parents=True)
    (shared / "SKILL.md").write_text("mine\n")
    result = _run(cli_runner, "install", "--agent", "all")
    assert result.exit_code == 1
    assert "hive work skill install --force --agent all" in result.output
    assert not _target(claude_home).exists()
    assert (shared / "SKILL.md").read_text() == "mine\n"


def test_copilot_profile(cli_runner, claude_home, monkeypatch, tmp_path):
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "copilot-home"))
    args = ("--agent", "copilot", "--profile", "work")
    result = _run(cli_runner, "install", *args)
    assert result.exit_code == 0, result.output
    landed = profiles.get_profiles_root() / "copilot" / "work" / "skills"
    assert (landed / "hive-workflow" / "SKILL.md").is_file()
    assert not (claude_home / ".agents").exists()
    assert not (tmp_path / "copilot-home").exists()
    assert _run(cli_runner, "status", *args).exit_code == 0

    (landed / "hive-workflow" / "SKILL.md").write_text("edited\n")
    refused = _run(cli_runner, "install", *args)
    assert refused.exit_code == 1
    assert "--force --agent copilot --profile work" in refused.output
    status = _run(cli_runner, "status", *args)
    assert "Fix: hive work skill install --force --agent copilot --profile work" in (
        status.output
    )


@pytest.mark.parametrize("agent", ["codex", "all"])
def test_codex_profile_refuses(cli_runner, claude_home, agent):
    result = _run(cli_runner, "install", "--agent", agent, "--profile", "work")
    assert result.exit_code == 1
    assert result.exception is None
    assert "~/.agents/skills" in result.output
    assert not profiles.get_profiles_root().exists() or not any(
        profiles.get_profiles_root().rglob("skills")
    )
    assert not (claude_home / ".agents").exists()


def test_unknown_agent_is_rejected(cli_runner, claude_home):
    result = _run(cli_runner, "install", "--agent", "gemini")
    assert result.exit_code != 0
    assert not (claude_home / ".claude" / "skills").exists()
