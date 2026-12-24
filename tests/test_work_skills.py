"""work/skills.py: which folders each agent's skills are looked up in."""

from __future__ import annotations

from pathlib import Path

import pytest

from hive_cli.work import skills


def _env(value: object) -> dict[str, str]:
    return {"CLAUDE_CONFIG_DIR": str(value)}


def _dirs(agent: str, home: Path, environ: dict[str, str]) -> list[Path]:
    return skills.search_dirs(
        agent, workflow_dir=None, repo_root=None, home=home, environ=environ
    )


def test_claude_config_dir_default_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    get = skills.claude_config_dir
    assert get({}, tmp_path) == tmp_path / ".claude"
    assert get(_env("  "), tmp_path) == tmp_path / ".claude"
    assert get(_env(tmp_path / "cfg"), tmp_path) == tmp_path / "cfg"
    assert get(_env("~/x"), tmp_path / "other") == tmp_path / "x"


def test_relative_config_dir_starts_at_the_repo(tmp_path):
    got = skills.search_dirs(
        "claude",
        workflow_dir=None,
        repo_root=tmp_path,
        home=tmp_path / "home",
        environ=_env(".claude-ci"),
    )
    assert tmp_path / ".claude-ci" / "skills" in got


def test_search_dirs_claude_follows_config_dir(tmp_path):
    home, cfg = tmp_path / "home", tmp_path / "cfg"
    assert _dirs("claude", home, _env(cfg)) == [cfg / "skills", cfg / "commands"]
    assert _dirs("claude", home, {}) == [
        home / ".claude" / "skills",
        home / ".claude" / "commands",
    ]


@pytest.mark.parametrize("agent", ["copilot", "codex"])
def test_search_dirs_other_agents_ignore_claude_config_dir(tmp_path, agent):
    got = _dirs(agent, tmp_path, _env(tmp_path / "cfg"))
    assert got and got == _dirs(agent, tmp_path, {})


def test_resolves_skill_under_claude_config_dir(tmp_path):
    folder = tmp_path / "cfg" / "skills" / "x"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("x")
    where = {"workflow_dir": None, "repo_root": None, "home": tmp_path / "home"}
    env = _env(tmp_path / "cfg")
    assert skills.resolves("x", "claude", **where, environ=env)
    assert not skills.resolves("x", "claude", **where, environ={})
    assert skills.known_names("claude", **where, environ=env) == ["x"]
    assert skills.known_names("claude", **where, environ={}) == []
