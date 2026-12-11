"""Step fingerprints change when, and only when, a step's definition does."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hive_cli.work.fingerprint import fingerprints
from hive_cli.work.models import Workflow

FLOW = """
defaults: {agent: claude, model: opus}
steps:
  - {name: implement, prompt_file: prompts/implement.md}
  - name: verify
    loop:
      max: 2
      fix: {resume: implement, prompt: fix it}
    steps:
      - {name: lint, shell: ruff check .}
      - name: review
        agent: codex
        model: gpt
        prompt: '{% include "partials/r.md" %}'
  - {name: notes, prompt: "/notes now"}
"""


@pytest.fixture
def folder(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    (tmp_path / "prompts").mkdir()
    (tmp_path / "partials").mkdir()
    (tmp_path / "skills" / "notes").mkdir(parents=True)
    (tmp_path / "prompts" / "implement.md").write_text("build {{ ticket.title }}")
    (tmp_path / "partials" / "r.md").write_text('review {% include "partials/s.md" %}')
    (tmp_path / "partials" / "s.md").write_text("rules")
    (tmp_path / "skills" / "notes" / "SKILL.md").write_text("write notes")
    return tmp_path


def prints(folder: Path, text: str = FLOW) -> dict[str, str]:
    return fingerprints(Workflow.model_validate(yaml.safe_load(text)), folder)


def changed(before: dict[str, str], after: dict[str, str]) -> set[str]:
    return {path for path in before if before[path] != after.get(path)}


def test_every_leaf_and_fixer_has_one(folder):
    assert set(prints(folder)) == {
        "implement",
        "verify/lint",
        "verify/review",
        "verify/fix",
        "notes",
    }


def test_same_definition_same_fingerprint(folder):
    assert prints(folder) == prints(folder)


def test_shell_command_change_touches_only_that_step(folder):
    before = prints(folder)
    after = prints(folder, FLOW.replace("ruff check .", "ruff check src"))
    assert changed(before, after) == {"verify/lint"}


def test_prompt_file_change(folder):
    before = prints(folder)
    (folder / "prompts" / "implement.md").write_text("build it well")
    assert changed(before, prints(folder)) == {"implement"}


def test_nested_partial_change(folder):
    before = prints(folder)
    (folder / "partials" / "s.md").write_text("new rules")
    assert changed(before, prints(folder)) == {"verify/review"}


def test_skill_file_change(folder):
    before = prints(folder)
    (folder / "skills" / "notes" / "SKILL.md").write_text("better notes")
    assert changed(before, prints(folder)) == {"notes"}


def test_preamble_change_touches_agent_steps_only(folder):
    before = prints(folder)
    (folder / "preamble.md").write_text("be brief")
    assert changed(before, prints(folder)) == {
        "implement",
        "verify/review",
        "verify/fix",
        "notes",
    }


def test_default_model_change_touches_agent_steps(folder):
    before = prints(folder)
    after = prints(folder, FLOW.replace("model: opus", "model: sonnet"))
    assert "verify/lint" not in changed(before, after)
    assert "implement" in changed(before, after)
