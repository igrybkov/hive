"""Workflow lookup: precedence, file vs folder, whole replacement, label choice."""

from __future__ import annotations

from pathlib import Path

import pytest

from hive_cli.work import lookup
from hive_cli.work.validate import load_workflow


@pytest.fixture
def roots(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".hive" / "workflows").mkdir(parents=True)
    xdg = tmp_path / "xdg"
    (xdg / "hive" / "workflows").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    return repo, repo / ".hive" / "workflows", xdg / "hive" / "workflows"


def _folder(parent: Path, name: str, body: str) -> Path:
    folder = parent / name
    folder.mkdir()
    (folder / "workflow.yml").write_text(body)
    return folder


def test_builtin_default_is_the_fallback(roots):
    repo, _, _ = roots
    found = lookup.find("default", repo)
    assert found.level == "builtin"
    assert found.file.name == "default.yml"


def test_precedence_local_repo_user_builtin(roots):
    repo, repo_dir, user_dir = roots
    (user_dir / "default.yml").write_text("steps: []\n")
    assert lookup.find("default", repo).level == "user"
    (repo_dir / "default.yml").write_text("steps: []\n")
    assert lookup.find("default", repo).level == "repo"
    _folder(repo_dir, "default.local", "steps: []\n")
    found = lookup.find("default", repo)
    assert (found.level, found.is_folder) == ("local", True)
    levels = [s.level for s in lookup.candidates("default", repo)]
    assert levels == ["local", "repo", "user", "builtin"]


def test_file_beats_folder_at_the_same_level(roots):
    repo, repo_dir, _ = roots
    _folder(repo_dir, "x", "steps: []\n")
    (repo_dir / "x.yml").write_text("steps: []\n")
    assert lookup.find("x", repo).path == repo_dir / "x.yml"


def test_folder_without_workflow_yml_is_ignored(roots):
    repo, repo_dir, _ = roots
    (repo_dir / "empty").mkdir()
    assert lookup.find("empty", repo) is None


def test_repo_workflow_replaces_global_whole(roots):
    """No keys leak from the shadowed workflow: it is never read."""
    repo, repo_dir, user_dir = roots
    (user_dir / "rev.yml").write_text(
        "defaults: {agent: codex, model: gpt-x, timeout: 1h}\n"
        "steps:\n  - {name: a, prompt: global}\n  - {name: b, shell: make}\n"
    )
    (repo_dir / "rev.yml").write_text("steps:\n  - {name: a, prompt: repo}\n")
    loaded = load_workflow(lookup.find("rev", repo), repo_root=repo, home=repo)
    model = loaded.model
    assert model.defaults.agent is None and model.defaults.timeout is None
    assert [s.name for s in model.steps] == ["a"]
    assert model.steps[0].prompt == "repo"


def test_list_all_groups_sources_and_skips_partials(roots):
    repo, repo_dir, user_dir = roots
    (repo_dir / "bugfix.yml").write_text("steps: []\n")
    (repo_dir / "bugfix.local.yml").write_text("steps: []\n")
    (user_dir / "bugfix.yml").write_text("steps: []\n")
    (user_dir / "_partials").mkdir()
    (repo_dir / "notes.txt").write_text("not a workflow")
    found = lookup.list_all(repo)
    assert list(found) == ["bugfix", "default"]
    assert [s.level for s in found["bugfix"]] == ["local", "repo", "user"]


class TestChoose:
    def test_explicit_wins(self):
        choice = lookup.choose("fast", ["bug"], {"bug": "bugfix"})
        assert choice == lookup.Choice("fast", "--workflow")

    def test_first_mapping_entry_that_matches(self):
        choice = lookup.choose(None, ["docs", "bug"], {"bug": "bugfix", "docs": "doc"})
        assert choice.name == "bugfix"
        assert "bug" in choice.reason

    def test_no_match_is_default(self):
        assert lookup.choose(None, ["x"], {"bug": "bugfix"}).name == "default"
