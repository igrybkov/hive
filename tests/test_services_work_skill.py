"""services/work_skill.py: install /hive-workflow as a copy, tell its state.

Every test runs with a tmp HOME and no CLAUDE_CONFIG_DIR (the `claude_home`
fixture); XDG dirs are tmp through conftest. The real SOURCE is never written:
stale cases point SOURCE at an edited tmp copy.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from hive_cli import __version__
from hive_cli.agents import profiles
from hive_cli.config import reset_settings
from hive_cli.core.errors import HiveError
from hive_cli.services import work_chat, work_skill
from hive_cli.services.work_skill import State

REAL_SOURCE = work_skill.SOURCE


@pytest.fixture
def claude_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(work_skill, "SYSTEM_CODEX_DIR", tmp_path / "etc-codex")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    return home


@pytest.fixture
def fake_source(monkeypatch, tmp_path):
    """A tmp copy of the shipped skill at a path ending in
    work/plugin/skills/hive-workflow, set as SOURCE."""
    src = tmp_path / "pkg" / "work" / "plugin" / "skills" / "hive-workflow"
    shutil.copytree(REAL_SOURCE, src)
    monkeypatch.setattr(work_skill, "SOURCE", src)
    return src


def _edit(path: Path) -> None:
    skill = path / "SKILL.md"
    skill.write_text(skill.read_text() + "\nchanged\n")


def _target(home: Path) -> Path:
    return home / ".claude" / "skills" / "hive-workflow"


# --- skills_dir ------------------------------------------------------------


def test_skills_dir_defaults_to_home_claude(claude_home, monkeypatch):
    assert work_skill.skills_dir() == claude_home / ".claude" / "skills"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    assert work_skill.skills_dir() == claude_home / ".claude" / "skills"


def test_skills_dir_uses_claude_config_dir(claude_home, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert work_skill.skills_dir() == tmp_path / "cfg" / "skills"


def test_skills_dir_profile_create_matches_hive_run(claude_home):
    got = work_skill.skills_dir("work", create_profile=True)
    env = profiles.resolve_profile_env("claude", "work")
    assert got == Path(env["CLAUDE_CONFIG_DIR"]) / "skills"
    assert got.parent.is_dir()


def test_skills_dir_profile_without_create_makes_nothing(
    claude_home, monkeypatch, tmp_path
):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "other"))
    got = work_skill.skills_dir("work")
    assert got == profiles.get_profiles_root() / "claude" / "work" / "skills"
    assert not got.parent.exists()
    assert work_skill.skills_dir("default") == work_skill.skills_dir(None)


def test_skills_dir_profile_needs_config_dir_env(claude_home, mocker):
    from hive_cli.config.schema import AgentConfig

    mocker.patch.object(
        work_skill.config,
        "get_agent_config",
        return_value=AgentConfig.model_construct(),
    )
    with pytest.raises(HiveError, match="config_dir_env"):
        work_skill.skills_dir("work")
    reset_settings()


def test_source_is_the_shipped_plugin_skill():
    assert REAL_SOURCE == work_chat.plugin_dir() / "skills" / "hive-workflow"
    assert (REAL_SOURCE / "SKILL.md").is_file()


# --- install ---------------------------------------------------------------


def test_install_into_missing_target(claude_home):
    t = work_skill.target()
    done = work_skill.install(t)
    assert done.action == "installed"
    assert (t / "SKILL.md").read_bytes() == (REAL_SOURCE / "SKILL.md").read_bytes()
    marker = json.loads((t / work_skill.MARKER).read_text())
    assert marker == {
        "version": __version__,
        "digest": work_skill.tree_digest(REAL_SOURCE),
    }
    assert work_skill.check(t).state is State.CURRENT


def test_reinstall_changes_nothing(claude_home):
    t = work_skill.target()
    work_skill.install(t)
    before = [(p.stat().st_mtime_ns, p.stat().st_ino) for p in sorted(t.iterdir())]
    done = work_skill.install(t)
    assert done.action == "unchanged"
    after = [(p.stat().st_mtime_ns, p.stat().st_ino) for p in sorted(t.iterdir())]
    assert before == after


def _foreign_folder(t: Path) -> None:
    t.mkdir(parents=True)
    (t / "SKILL.md").write_text("mine\n")


def _foreign_file(t: Path) -> None:
    t.parent.mkdir(parents=True)
    t.write_text("mine\n")


@pytest.mark.parametrize("make", [_foreign_folder, _foreign_file])
def test_install_refuses_foreign_without_force(claude_home, make):
    t = _target(claude_home)
    make(t)
    with pytest.raises(HiveError) as info:
        work_skill.install(t)
    assert "--force" in (info.value.hint or "")
    content = (t / "SKILL.md") if t.is_dir() else t
    assert content.read_text() == "mine\n"


def test_install_refuses_unrelated_symlink(claude_home, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "SKILL.md").write_text("mine\n")
    t = _target(claude_home)
    t.parent.mkdir(parents=True)
    os.symlink(other, t)
    assert work_skill.check(t).state is State.FOREIGN
    with pytest.raises(HiveError):
        work_skill.install(t)
    assert t.is_symlink()


def test_force_replaces_foreign_folder(claude_home):
    t = _target(claude_home)
    _foreign_folder(t)
    done = work_skill.install(t, force=True)
    assert done.action == "replaced"
    assert work_skill.check(t).state is State.CURRENT


def test_force_over_symlink_keeps_the_linked_dir(claude_home, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "SKILL.md").write_text("mine\n")
    t = _target(claude_home)
    t.parent.mkdir(parents=True)
    os.symlink(other, t)
    work_skill.install(t, force=True)
    assert not t.is_symlink() and t.is_dir()
    assert (other / "SKILL.md").read_text() == "mine\n"
    assert work_skill.check(t).state is State.CURRENT


def test_stale_copy_updates_without_force(claude_home, fake_source):
    t = work_skill.target()
    work_skill.install(t)
    _edit(fake_source)
    status = work_skill.check(t)
    assert status.state is State.STALE
    assert __version__ in status.detail
    done = work_skill.install(t)
    assert done.action == "updated"
    assert "changed" in (t / "SKILL.md").read_text()
    assert work_skill.check(t).state is State.CURRENT


def test_modified_copy_needs_force(claude_home):
    t = work_skill.target()
    work_skill.install(t)
    _edit(t)
    assert work_skill.check(t).state is State.MODIFIED
    with pytest.raises(HiveError):
        work_skill.install(t)
    work_skill.install(t, force=True)
    assert work_skill.check(t).state is State.CURRENT


def test_bad_marker_counts_as_modified(claude_home):
    t = work_skill.target()
    work_skill.install(t)
    (t / work_skill.MARKER).write_text("{nope")
    assert work_skill.check(t).state is State.MODIFIED


def test_legacy_link_is_replaced_and_source_kept(claude_home, fake_source):
    t = _target(claude_home)
    t.parent.mkdir(parents=True)
    os.symlink(fake_source, t)
    assert work_skill.check(t).state is State.LEGACY_LINK
    done = work_skill.install(t)
    assert done.action == "updated"
    assert t.is_dir() and not t.is_symlink()
    assert (fake_source / "SKILL.md").is_file()
    assert work_skill.check(t).state is State.CURRENT


def test_broken_legacy_link_installs_without_force(claude_home, tmp_path):
    gone = tmp_path / "old" / "work" / "plugin" / "skills" / "hive-workflow"
    t = _target(claude_home)
    t.parent.mkdir(parents=True)
    os.symlink(gone, t)
    status = work_skill.check(t)
    assert status.state is State.BROKEN_LINK
    assert work_skill.install(t).action == "updated"
    assert work_skill.check(t).state is State.CURRENT


def test_broken_other_link_is_foreign(claude_home, tmp_path):
    t = _target(claude_home)
    t.parent.mkdir(parents=True)
    os.symlink(tmp_path / "nowhere", t)
    status = work_skill.check(t)
    assert status.state is State.FOREIGN
    assert "broken" in status.detail


def test_dot_files_do_not_mark_modified(claude_home):
    t = work_skill.target()
    work_skill.install(t)
    (t / ".DS_Store").write_bytes(b"\0\1")
    assert work_skill.check(t).state is State.CURRENT


# --- remove ----------------------------------------------------------------


def test_remove_installed_and_missing(claude_home):
    t = work_skill.target()
    work_skill.install(t)
    removed = work_skill.remove(t)
    assert removed is not None and removed.state is State.CURRENT
    assert not t.exists()
    assert work_skill.remove(t) is None


def test_remove_foreign_needs_force(claude_home):
    t = _target(claude_home)
    _foreign_folder(t)
    with pytest.raises(HiveError) as info:
        work_skill.remove(t)
    assert "--force" in (info.value.hint or "")
    assert (t / "SKILL.md").read_text() == "mine\n"
    work_skill.remove(t, force=True)
    assert not t.exists()


def test_forced_remove_of_symlink_keeps_linked_dir(claude_home, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "SKILL.md").write_text("mine\n")
    t = _target(claude_home)
    t.parent.mkdir(parents=True)
    os.symlink(other, t)
    work_skill.remove(t, force=True)
    assert not t.is_symlink() and not t.exists()
    assert (other / "SKILL.md").read_text() == "mine\n"


# --- fix_command -----------------------------------------------------------


def _status(state: State) -> work_skill.SkillStatus:
    return work_skill.SkillStatus(Path("/x"), state, "")


def test_fix_command():
    fix = work_skill.fix_command
    install = "hive work skill install"
    assert fix(_status(State.CURRENT)) is None
    assert fix(_status(State.MISSING)) == f"{install} --agent claude"
    assert fix(_status(State.STALE)) == f"{install} --agent claude"
    assert fix(_status(State.BROKEN_LINK)) == f"{install} --agent claude"
    assert fix(_status(State.FOREIGN)) == f"{install} --force --agent claude"
    assert fix(_status(State.MODIFIED)) == f"{install} --force --agent claude"
    assert (
        fix(_status(State.MISSING), "work")
        == f"{install} --agent claude --profile work"
    )
    assert fix(_status(State.MISSING), "default") == f"{install} --agent claude"


# --- review round 1 ----------------------------------------------------------


def test_install_leaves_a_users_sibling_folder_alone(claude_home):
    t = work_skill.target()
    backup = t.with_name(f".{t.name}.hive-tmp")
    backup.mkdir(parents=True)
    (backup / "keep.txt").write_text("backup\n")
    work_skill.install(t)
    assert (backup / "keep.txt").read_text() == "backup\n"
    assert sorted(p.name for p in t.parent.iterdir()) == sorted(
        [t.name, backup.name]
    )  # no staging dir left behind


def test_user_hidden_file_marks_modified_and_survives(claude_home, fake_source):
    t = work_skill.target()
    work_skill.install(t)
    (t / ".notes").write_text("mine\n")
    assert work_skill.check(t).state is State.MODIFIED
    _edit(fake_source)  # a newer hive: still not "stale", the user added a file
    with pytest.raises(HiveError):
        work_skill.install(t)
    with pytest.raises(HiveError):
        work_skill.remove(t)
    assert (t / ".notes").read_text() == "mine\n"


def test_profile_extra_env_override_is_the_same_dir_everywhere(
    claude_home, mocker, tmp_path
):
    from hive_cli.config.schema import AgentProfileConfig

    cfg = work_skill.config.get_agent_config("claude").model_copy()
    custom = tmp_path / "custom-claude"
    cfg.profile = AgentProfileConfig(
        config_dir_env="CLAUDE_CONFIG_DIR", extra_env={"CLAUDE_CONFIG_DIR": str(custom)}
    )
    mocker.patch.object(work_skill.config, "get_agent_config", return_value=cfg)
    mocker.patch.object(profiles, "get_agent_config", return_value=cfg)
    pure = work_skill.skills_dir("work")
    assert pure == custom / "skills"
    assert work_skill.skills_dir("work", create_profile=True) == pure
    work_skill.install(work_skill.target("work", create_profile=True))
    assert work_skill.check(work_skill.target("work")).state is State.CURRENT
    assert work_skill.remove(work_skill.target("work")) is not None
    assert not (custom / "skills" / "hive-workflow").exists()


def test_unreadable_file_is_a_hive_error(claude_home):
    t = work_skill.target()
    work_skill.install(t)
    skill = t / "SKILL.md"
    skill.chmod(0)
    try:
        with pytest.raises(HiveError, match="SKILL.md"):
            work_skill.check(t)
        assert work_skill.doctor_value().startswith("error: ")
    finally:
        skill.chmod(0o644)


def test_failed_swap_keeps_the_previous_install(claude_home, fake_source, mocker):
    t = work_skill.target()
    work_skill.install(t)
    _edit(fake_source)
    real = os.replace
    calls = []

    def flaky(src, dst):
        calls.append((src, dst))
        if len(calls) == 2:  # the publish step
            raise OSError("disk full")
        return real(src, dst)

    mocker.patch.object(work_skill.os, "replace", side_effect=flaky)
    with pytest.raises(HiveError, match="cannot install"):
        work_skill.install(t)
    assert work_skill.check(t).state is State.STALE
    assert [p.name for p in t.parent.iterdir()] == [t.name]


# --- review round 2 ----------------------------------------------------------


def test_profile_tilde_override_is_the_same_dir_everywhere(claude_home, mocker):
    from hive_cli.config.schema import AgentProfileConfig

    cfg = work_skill.config.get_agent_config("claude").model_copy()
    cfg.profile = AgentProfileConfig(
        config_dir_env="CLAUDE_CONFIG_DIR",
        extra_env={"CLAUDE_CONFIG_DIR": "~/claude-work"},
    )
    mocker.patch.object(work_skill.config, "get_agent_config", return_value=cfg)
    mocker.patch.object(profiles, "get_agent_config", return_value=cfg)
    want = claude_home / "claude-work" / "skills"
    assert work_skill.skills_dir("work", create_profile=True) == want
    assert work_skill.skills_dir("work") == want
    work_skill.install(work_skill.target("work", create_profile=True))
    assert work_skill.check(work_skill.target("work")).state is State.CURRENT
    assert work_skill.remove(work_skill.target("work")) is not None
    assert not (want / "hive-workflow").exists()


def test_install_into_unwritable_place_is_a_hive_error(
    claude_home, monkeypatch, tmp_path
):
    not_a_dir = tmp_path / "cfg-file"
    not_a_dir.write_text("x")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(not_a_dir))
    with pytest.raises(HiveError, match="cannot install"):
        work_skill.install(work_skill.target())


def test_remove_failure_is_a_hive_error(claude_home, mocker):
    t = work_skill.target()
    work_skill.install(t)
    mocker.patch.object(
        work_skill.shutil, "rmtree", side_effect=PermissionError(13, "denied", str(t))
    )
    with pytest.raises(HiveError, match="cannot remove"):
        work_skill.remove(t)


def test_failed_rollback_keeps_the_old_copy_and_says_where(
    claude_home, fake_source, mocker
):
    t = work_skill.target()
    work_skill.install(t)
    _edit(fake_source)
    real = os.replace
    calls = []

    def flaky(src, dst):
        calls.append((src, dst))
        if len(calls) >= 2:  # publish fails, then the rollback fails too
            raise OSError("disk full")
        return real(src, dst)

    mocker.patch.object(work_skill.os, "replace", side_effect=flaky)
    with pytest.raises(HiveError) as info:
        work_skill.install(t)
    old = Path(calls[0][1])
    assert str(old) in (info.value.hint or "")
    assert (old / "SKILL.md").is_file() and (old / work_skill.MARKER).is_file()


# --- agents: claude, copilot, codex -------------------------------------------


def _shared(home: Path) -> Path:
    return home / ".agents" / "skills" / "hive-workflow"


def test_select_agents():
    sel = work_skill.select_agents
    assert sel(None) is None
    assert sel([]) is None
    assert sel(["copilot", "codex", "copilot"]) == ("codex", "copilot")
    assert sel(["claude", "all"]) == ("claude", "codex", "copilot")
    with pytest.raises(HiveError, match="gemini"):
        sel(["gemini"])


def test_agent_flags():
    assert work_skill.agent_flags(None) == ""
    assert work_skill.agent_flags(("claude",)) == " --agent claude"
    assert work_skill.agent_flags(("codex",)) == " --agent codex"
    assert (
        work_skill.agent_flags(("claude", "copilot"))
        == " --agent claude --agent copilot"
    )
    assert work_skill.agent_flags(work_skill.AGENTS) == " --agent all"


def test_targets_default_is_claude_only(claude_home):
    got = work_skill.targets(("claude",))
    assert got == [work_skill.Target(_target(claude_home), ("claude",))]


def test_targets_codex_and_copilot_share_one_copy(claude_home, monkeypatch, tmp_path):
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "copilot"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    got = work_skill.targets(work_skill.AGENTS)
    assert got == [
        work_skill.Target(_target(claude_home), ("claude",)),
        work_skill.Target(_shared(claude_home), ("codex", "copilot")),
    ]
    assert work_skill.targets(("copilot",)) == [
        work_skill.Target(_shared(claude_home), ("copilot",))
    ]


def test_targets_copilot_profile_matches_hive_run(claude_home):
    got = work_skill.targets(("copilot",), "work", create_profile=True)
    env = profiles.resolve_profile_env("copilot", "work")
    want = Path(env["COPILOT_HOME"]) / "skills" / "hive-workflow"
    assert got == [work_skill.Target(want, ("copilot",))]
    assert want.parent.parent.is_dir()
    assert not (claude_home / ".agents").exists()


def test_targets_copilot_profile_without_create_makes_nothing(claude_home):
    (got,) = work_skill.targets(("copilot",), "work")
    root = profiles.get_profiles_root() / "copilot" / "work"
    assert got.path == root / "skills" / "hive-workflow"
    assert not root.exists()


@pytest.mark.parametrize(
    "agents", [("codex",), ("claude", "codex", "copilot")], ids=["codex", "all"]
)
def test_targets_codex_profile_refuses_before_creating(claude_home, agents):
    with pytest.raises(HiveError, match=r"~/\.agents/skills"):
        work_skill.targets(agents, "work", create_profile=True)
    root = profiles.get_profiles_root()
    assert not (root / "claude" / "work").exists()
    assert not (root / "copilot" / "work").exists()
    assert not (claude_home / ".agents").exists()


def test_targets_codex_default_profile_is_the_shared_copy(claude_home):
    assert work_skill.targets(("codex",), "default") == [
        work_skill.Target(_shared(claude_home), ("codex",))
    ]


def test_install_many_refuses_before_writing(claude_home):
    ts = work_skill.targets(work_skill.AGENTS)
    _foreign_folder(_shared(claude_home))
    with pytest.raises(HiveError) as info:
        list(work_skill.install_many(ts))
    assert "--force" in (info.value.hint or "")
    assert not _target(claude_home).exists()
    done = list(work_skill.install_many(ts, force=True))
    assert [(t.agents, d.action) for t, d in done] == [
        (("claude",), "installed"),
        (("codex", "copilot"), "replaced"),
    ]


def test_remove_many_refuses_before_deleting(claude_home):
    ts = work_skill.targets(work_skill.AGENTS)
    list(work_skill.install_many(ts))
    _edit(_shared(claude_home))
    with pytest.raises(HiveError):
        list(work_skill.remove_many(ts))
    assert (_target(claude_home) / "SKILL.md").is_file()
    gone = list(work_skill.remove_many(ts, force=True))
    assert [s.state for _t, s in gone] == [State.CURRENT, State.MODIFIED]
    assert not _target(claude_home).exists() and not _shared(claude_home).exists()


def test_fix_command_names_the_agent():
    fix = work_skill.fix_command
    shared = ("codex", "copilot")
    assert fix(_status(State.MISSING), agents=shared) == (
        "hive work skill install --agent codex"
    )
    assert fix(_status(State.FOREIGN), "work", agents=("copilot",)) == (
        "hive work skill install --force --agent copilot --profile work"
    )
    assert fix(_status(State.MISSING), agents=("claude",)) == (
        "hive work skill install --agent claude"
    )


def test_detect(claude_home, monkeypatch, tmp_path):
    detect = work_skill.detect
    assert detect("claude") == (False, "~/.claude")
    (claude_home / ".claude").mkdir()
    assert detect("claude") == (True, "~/.claude")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert detect("claude") == (False, f"$CLAUDE_CONFIG_DIR={tmp_path / 'cfg'}")
    assert detect("codex") == (False, "~/.codex")
    (tmp_path / "etc-codex").mkdir()
    assert detect("codex")[0]
    monkeypatch.setenv("COPILOT_HOME", "")
    assert detect("copilot") == (False, "~/.copilot")
    (claude_home / ".copilot").mkdir()
    assert detect("copilot")[0]


def test_select_auto_skips_undetected(claude_home):
    (claude_home / ".copilot").mkdir()
    got = work_skill.select(None)
    assert got.targets == [work_skill.Target(_shared(claude_home), ("copilot",))]
    assert got.skipped == [
        ("claude", "not found (~/.claude)"),
        ("codex", "not found (~/.codex)"),
    ]
    explicit = work_skill.select(["claude"])
    assert explicit.skipped == []
    assert explicit.targets == [work_skill.Target(_target(claude_home), ("claude",))]


def test_select_auto_profile_skips_codex(claude_home):
    for name in (".claude", ".codex", ".copilot"):
        (claude_home / name).mkdir()
    got = work_skill.select(None, "work")
    assert [t.agents for t in got.targets] == [("claude",), ("copilot",)]
    assert got.skipped == [("codex", "Codex has no per-profile skills folder")]
    with pytest.raises(HiveError, match="Codex reads"):
        work_skill.select(["codex"], "work")


def test_doctor_value_for_the_shared_copy(claude_home, fake_source):
    shared = ("codex", "copilot")
    value = work_skill.doctor_value(shared)
    assert value == "not installed (codex, copilot not found)"
    (claude_home / ".codex").mkdir()
    value = work_skill.doctor_value(shared)
    assert value == "not installed (hive work skill install --agent codex)"
    list(work_skill.install_many(work_skill.targets(shared)))
    assert work_skill.doctor_value(shared) == f"current ({_shared(claude_home)})"
    assert "not installed" in work_skill.doctor_value()  # claude is separate
    _edit(fake_source)
    value = work_skill.doctor_value(shared)
    assert value.startswith("stale: ")
    assert value.endswith("fix: hive work skill install --agent codex")
