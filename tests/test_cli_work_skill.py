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
    assert "is a file, not a folder" in result.output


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


# --- a file where the profiles folder should be --------------------------------


@pytest.mark.parametrize("command", ["install", "status", "remove"])
def test_profile_under_a_file_prints_an_error(cli_runner, claude_home, command):
    root = profiles.get_profiles_root()
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_text("x")
    result = _run(cli_runner, command, "--agent", "claude", "-p", "work")
    assert result.exit_code == 1
    assert result.exception is None
    assert f"{root} is a file, not a folder" in result.output
    assert "--agent claude" not in result.output  # no hint with flags glued on
    assert "missing:" not in result.output
    assert root.read_text() == "x"


# --- leftovers of an interrupted install ----------------------------------------


def _set_aside(t, *, published=False):
    """Move the copy at `t` into a staging dir, as Ctrl+C mid-swap leaves it:
    the staged new copy is still there unless it was `published`."""
    staging = t.with_name(f".{t.name}.abcd1234")
    staging.mkdir()
    if not published:
        work_skill.install(staging / "new")
    os.replace(t, staging / "old")
    return staging


def _deletable(t):
    """A leftover of a finished swap, next to the copy at `t`."""
    staging = _set_aside(t, published=True)
    shutil.copytree(staging / "old", t)
    return staging


def _unproven_backup(t):
    """A user's folder with a staging dir's name."""
    backup = t.with_name(f".{t.name}.20261223")
    shutil.copytree(t, backup / "new")
    (backup / "new" / "SKILL.md").write_text("my edit\n")
    (backup / "old").write_text("my draft\n")
    return backup


def _restored(t, staging):
    return f"Restored the copy an interrupted install left in {staging} to {t}.\n"


def test_install_after_interrupt_restores_and_says_so(
    cli_runner, claude_home, monkeypatch, tmp_path
):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    src = tmp_path / "pkg" / "work" / "plugin" / "skills" / "hive-workflow"
    shutil.copytree(work_skill.SOURCE, src)
    (src / "SKILL.md").write_text("new\n")
    monkeypatch.setattr(work_skill, "SOURCE", src)
    staging = _set_aside(t)
    result = _run(cli_runner, "install", "--agent", "claude")
    assert result.exit_code == 0, result.output
    assert result.output.startswith(
        _restored(t, staging) + f"Updated /hive-workflow at {t}"
    )
    assert (t / "SKILL.md").read_text() == "new\n"
    assert [p.name for p in t.parent.iterdir()] == [t.name]


def test_restored_edited_copy_still_needs_force(cli_runner, claude_home):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    (t / "SKILL.md").write_text("edited\n")
    staging = _set_aside(t)
    result = _run(cli_runner, "install", "--agent", "claude")
    assert result.exit_code == 1
    assert _restored(t, staging) in result.output
    assert "not replacing it" in result.output
    assert "hive work skill install --force --agent claude" in result.output
    assert (t / "SKILL.md").read_text() == "edited\n"


def test_restored_edited_copy_blocks_other_targets(cli_runner, claude_home):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    (t / "SKILL.md").write_text("edited\n")
    staging = _set_aside(t)
    result = _run(cli_runner, "install", "--agent", "all")
    assert result.exit_code == 1
    assert "claude: " + _restored(t, staging) in result.output
    assert not _shared(claude_home).exists()


def test_install_after_interrupt_with_copy_in_place_deletes_and_says_so(
    cli_runner, claude_home
):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    staging = _set_aside(t, published=True)
    shutil.copytree(staging / "old", t)
    result = _run(cli_runner, "install", "--agent", "claude")
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"Deleted {staging}, left by an interrupted install.\n"
        f"/hive-workflow is already installed and current at {t}. Nothing changed.\n"
    )
    assert not staging.exists()


def test_install_leaves_an_unproven_folder_and_says_so(cli_runner, claude_home):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    backup = _unproven_backup(t)
    result = _run(cli_runner, "install", "--agent", "claude")
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"Left {backup} alone: hive cannot prove that an interrupted install "
        "made it.\n"
        f"/hive-workflow is already installed and current at {t}. Nothing changed.\n"
    )
    assert (backup / "new" / "SKILL.md").read_text() == "my edit\n"
    assert (backup / "old").read_text() == "my draft\n"


def _kept(staging):
    return f"Left {staging} alone: hive cannot prove that it wrote every file in it.\n"


def test_status_names_a_leftover_install_would_restore(cli_runner, claude_home):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    staging = _set_aside(t)
    result = _run(cli_runner, "status", "--agent", "claude")
    assert result.exit_code == 1
    assert result.output == (
        f"missing: {t}\n"
        f"  leftover: {staging}; the next install puts its copy back\n"
        "Fix: hive work skill install --agent claude\n"
    )
    assert staging.is_dir() and not t.exists()


def test_status_names_a_leftover_install_would_delete(cli_runner, claude_home):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    staging = _deletable(t)
    result = _run(cli_runner, "status", "--agent", "claude")
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"current: {t}\n  leftover: {staging}; the next install deletes it\n"
    )
    assert staging.is_dir()


def test_status_names_a_leftover_install_would_leave(cli_runner, claude_home):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    backup = _unproven_backup(t)
    result = _run(cli_runner, "status", "--agent", "claude")
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"current: {t}\n  leftover: {backup}; the next install leaves it alone\n"
    )


def test_status_leftover_with_several_targets(cli_runner, claude_home):
    claude, shared = _target(claude_home), _shared(claude_home)
    _run(cli_runner, "install", "--agent", "all")
    staging = _deletable(claude)
    result = _run(cli_runner, "status", "--agent", "all")
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"claude: current: {claude}\n"
        f"  leftover: {staging}; the next install deletes it\n"
        f"codex, copilot: current: {shared}\n"
    )


def test_remove_deletes_a_proven_leftover(cli_runner, claude_home):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    staging = _deletable(t)
    result = _run(cli_runner, "remove", "--agent", "claude")
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"Removed /hive-workflow from {t}.\n"
        f"Deleted {staging}, left by an interrupted install.\n"
    )
    assert list(t.parent.iterdir()) == []


def test_remove_leftover_with_several_targets(cli_runner, claude_home):
    claude, shared = _target(claude_home), _shared(claude_home)
    _run(cli_runner, "install", "--agent", "all")
    staging = _deletable(shared)
    result = _run(cli_runner, "remove", "--agent", "all")
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"claude: Removed /hive-workflow from {claude}.\n"
        f"codex, copilot: Removed /hive-workflow from {shared}.\n"
        f"codex, copilot: Deleted {staging}, left by an interrupted install.\n"
    )


def test_remove_with_the_target_missing_never_restores(cli_runner, claude_home):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    staging = _set_aside(t)
    result = _run(cli_runner, "remove", "--agent", "claude")
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"/hive-workflow is not installed at {t}.\n"
        f"Deleted {staging}, left by an interrupted install.\n"
    )
    assert list(t.parent.iterdir()) == []


def test_remove_names_an_edited_leftover_and_keeps_it(cli_runner, claude_home):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    (t / "SKILL.md").write_text("edited\n")
    staging = _set_aside(t)
    result = _run(cli_runner, "remove", "--agent", "claude")
    assert result.exit_code == 0, result.output
    assert _kept(staging) in result.output
    assert (staging / "old" / "SKILL.md").read_text() == "edited\n"
    assert not t.exists()


def test_remove_refusal_keeps_leftovers(cli_runner, claude_home):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    staging = _deletable(t)
    (t / "SKILL.md").write_text("edited\n")
    result = _run(cli_runner, "remove", "--agent", "claude")
    assert result.exit_code == 1
    assert "hive work skill remove --force --agent claude" in result.output
    assert (t / "SKILL.md").read_text() == "edited\n"
    assert (staging / "old" / "SKILL.md").is_file()


def test_forced_remove_keeps_an_unproven_leftover(cli_runner, claude_home):
    t = _target(claude_home)
    _run(cli_runner, "install", "--agent", "claude")
    backup = _unproven_backup(t)
    (t / "SKILL.md").write_text("edited\n")
    result = _run(cli_runner, "remove", "--agent", "claude", "--force")
    assert result.exit_code == 0, result.output
    assert _kept(backup) in result.output
    assert not t.exists()
    assert (backup / "new" / "SKILL.md").read_text() == "my edit\n"
    assert (backup / "old").read_text() == "my draft\n"
