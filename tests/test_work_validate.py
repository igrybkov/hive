"""Workflow validation: golden error output per error class, all in one pass.

Regenerate the goldens with HIVE_UPDATE_GOLDEN=1 and review the diff.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hive_cli.work.validate import load_workflow, source_from_path

INVALID = Path(__file__).parent / "fixtures" / "work" / "invalid"
EXAMPLE = Path(__file__).parent / "fixtures" / "work" / "example"
SKILLS_HOME = INVALID / "skills_home"
CASES = sorted(p.stem for p in INVALID.glob("*.yml"))


def _report(path: Path) -> str:
    loaded = load_workflow(source_from_path(path), repo_root=None, home=SKILLS_HOME)
    return "\n".join(i.format(i.file.name) for i in loaded.issues) + "\n"


@pytest.mark.parametrize("case", CASES)
def test_golden(case):
    actual = _report(INVALID / f"{case}.yml")
    golden = INVALID / f"{case}.txt"
    if os.environ.get("HIVE_UPDATE_GOLDEN"):
        golden.write_text(actual)
    assert actual == golden.read_text()
    assert actual.strip(), "every invalid fixture must report at least one issue"


def test_all_errors_in_one_pass():
    text = _report(INVALID / "all_at_once.yml")
    heads = [line for line in text.splitlines() if not line.startswith("  ")]
    assert len(heads) >= 9


def test_example_workflow_is_valid():
    loaded = load_workflow(source_from_path(EXAMPLE), repo_root=None)
    assert loaded.issues == []
    assert loaded.ok


def test_skill_resolves_from_agent_dir(tmp_path):
    wf = tmp_path / "skill_ok.yml"
    wf.write_text("steps:\n  - {name: a, agent: codex, prompt: /plan-ticket now}\n")
    loaded = load_workflow(source_from_path(wf), repo_root=None, home=SKILLS_HOME)
    assert loaded.issues == []


@pytest.mark.parametrize(
    "text",
    [
        # directly in a loop body, with step.resumed in the prompt
        "steps:\n  - name: v\n    loop: {max: 2}\n    steps:\n"
        "      - {name: r, prompt: '{{ step.resumed }}', resume: self}\n",
        # nested in a parallel block inside a loop
        "steps:\n  - name: v\n    loop: {max: 2}\n    steps:\n"
        "      - name: p\n        parallel:\n"
        "          - {name: r, prompt: x, resume: self}\n",
        # a workflow-level loop
        "loop: {max: 2}\nsteps:\n  - {name: r, prompt: x, resume: self}\n",
    ],
)
def test_resume_self_inside_a_loop_is_valid(tmp_path, text):
    wf = tmp_path / "wf.yml"
    wf.write_text(text)
    loaded = load_workflow(source_from_path(wf), repo_root=None, home=tmp_path)
    assert loaded.issues == []


@pytest.mark.parametrize(
    "step",
    ["{name: s, shell: make, resume: self}", "{name: a, prompt: x, resume: other}"],
)
def test_resume_takes_only_self_and_only_on_agent_steps(tmp_path, step):
    wf = tmp_path / "wf.yml"
    wf.write_text(f"loop: {{max: 2}}\nsteps:\n  - {step}\n")
    loaded = load_workflow(source_from_path(wf), repo_root=None, home=tmp_path)
    assert loaded.issues


def test_codex_does_not_see_claude_skills(tmp_path):
    (tmp_path / ".claude" / "skills" / "only-claude").mkdir(parents=True)
    (tmp_path / ".claude" / "skills" / "only-claude" / "SKILL.md").write_text("x")
    wf = tmp_path / "wf.yml"
    wf.write_text(
        "steps:\n  - {name: a, agent: claude, prompt: /only-claude}\n"
        "  - {name: b, agent: codex, prompt: /only-claude}\n"
    )
    loaded = load_workflow(source_from_path(wf), repo_root=tmp_path, home=tmp_path)
    assert [i.path for i in loaded.issues] == ["steps[1].prompt"]


def test_workflow_folder_skill_visible_to_every_agent(tmp_path):
    (tmp_path / "skills" / "wf-skill").mkdir(parents=True)
    (tmp_path / "skills" / "wf-skill" / "SKILL.md").write_text("x")
    (tmp_path / "workflow.yml").write_text(
        "steps:\n  - {name: a, agent: codex, prompt: /wf-skill}\n"
    )
    loaded = load_workflow(source_from_path(tmp_path), repo_root=None, home=tmp_path)
    assert loaded.issues == []


def test_prompt_file_template_issue_points_into_that_file(tmp_path):
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "p.md").write_text("line one\n{{ ticket.nme }}\n")
    (tmp_path / "workflow.yml").write_text(
        "steps:\n  - {name: a, prompt_file: prompts/p.md}\n"
    )
    loaded = load_workflow(source_from_path(tmp_path), repo_root=None, home=tmp_path)
    (issue,) = loaded.issues
    assert issue.file == tmp_path / "prompts" / "p.md"
    assert (issue.pos.line, issue.path) == (2, "steps[0].prompt_file")


def test_preamble_md_is_checked(tmp_path):
    (tmp_path / "preamble.md").write_text("{{ ticket.ref }} {{ stepp.name }}")
    (tmp_path / "workflow.yml").write_text("steps:\n  - {name: a, prompt: x}\n")
    loaded = load_workflow(source_from_path(tmp_path), repo_root=None, home=tmp_path)
    (issue,) = loaded.issues
    assert issue.file.name == "preamble.md"
    assert issue.hint == 'did you mean "step"?'


WARNINGS = Path(__file__).parent / "fixtures" / "work" / "warnings"


def test_parallel_agent_steps_warn_but_validate():
    loaded = load_workflow(
        source_from_path(WARNINGS / "parallel_editors.yml"), repo_root=None
    )
    assert loaded.ok  # a warning never fails validation
    text = "\n".join(w.format(w.file.name, warning=True) for w in loaded.warnings)
    golden = WARNINGS / "parallel_editors.txt"
    if os.environ.get("HIVE_UPDATE_GOLDEN"):
        golden.write_text(text + "\n")
    assert text + "\n" == golden.read_text()
