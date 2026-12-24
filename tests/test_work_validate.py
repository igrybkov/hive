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


def test_claude_skill_visible_through_claude_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    folder = tmp_path / "cfg" / "skills" / "only-cfg"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("x")
    wf = tmp_path / "wf.yml"
    wf.write_text("steps:\n  - {name: a, agent: claude, prompt: /only-cfg}\n")
    home = tmp_path / "home"
    loaded = load_workflow(source_from_path(wf), repo_root=None, home=home)
    assert loaded.issues == []


@pytest.mark.parametrize(
    ("value", "issues"),
    [("{cfg}", []), ("{cfg}-other", ["steps[0].prompt"]), ("{{{{ ticket.id }}}}", [])],
    ids=["literal", "elsewhere", "template"],
)
def test_a_steps_own_claude_config_dir_is_used(tmp_path, value, issues):
    cfg = tmp_path / "cfg"
    (cfg / "skills" / "only-cfg").mkdir(parents=True)
    (cfg / "skills" / "only-cfg" / "SKILL.md").write_text("x")
    wf = tmp_path / "wf.yml"
    wf.write_text(
        "steps:\n  - name: a\n    agent: claude\n    prompt: /only-cfg\n"
        f'    env: {{CLAUDE_CONFIG_DIR: "{value.format(cfg=cfg)}"}}\n'
    )
    home = tmp_path / "home"
    loaded = load_workflow(source_from_path(wf), repo_root=None, home=home)
    assert [i.path for i in loaded.issues] == issues


_NO_USER = "~nonexistent_hive_user_34/config"


@pytest.mark.parametrize(
    "prompt",
    ["prompt: /x", "prompt: /hive:hive-workflow", "prompt: do it", "prompt_file: p.md"],
    ids=["skill", "plugin", "plain", "file"],
)
def test_unexpandable_step_config_dir_is_an_issue_at_its_env_key(tmp_path, prompt):
    (tmp_path / "p.md").write_text("/x")
    wf = tmp_path / "wf.yml"
    wf.write_text(
        f"steps:\n  - name: a\n    agent: claude\n    {prompt}\n"
        f'    env: {{CLAUDE_CONFIG_DIR: "{_NO_USER}"}}\n'
    )
    loaded = load_workflow(source_from_path(wf), repo_root=None, home=tmp_path)
    (issue,) = loaded.issues
    assert issue.path == "steps[0].env.CLAUDE_CONFIG_DIR"
    assert f"cannot expand CLAUDE_CONFIG_DIR={_NO_USER}" in issue.message


def test_unexpandable_shell_config_dir_is_an_issue_at_the_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", _NO_USER)
    wf = tmp_path / "wf.yml"
    wf.write_text("steps:\n  - {name: a, agent: claude, prompt: /x}\n")
    loaded = load_workflow(source_from_path(wf), repo_root=None, home=tmp_path)
    (issue,) = loaded.issues
    assert issue.path == "steps[0].prompt"
    assert "cannot expand" in issue.message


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


STATES = Path(__file__).parent / "fixtures" / "work" / "states"


def test_states_board_is_valid():
    loaded = load_workflow(source_from_path(STATES / "board.yml"), repo_root=None)
    assert loaded.issues == []
    assert loaded.warnings == []
    assert loaded.ok


def _load_text(tmp_path, text):
    wf = tmp_path / "wf.yml"
    wf.write_text(text)
    return load_workflow(source_from_path(wf), repo_root=None, home=tmp_path)


def test_unreachable_state_warns_but_validates(tmp_path):
    loaded = _load_text(
        tmp_path,
        "states:\n"
        "  a: {shell: make, next: done}\n"
        "  lost: {shell: make, next: a}\n"
        "  qa: {human: true, moves: [lost]}\n",
    )
    assert loaded.ok
    text = "\n".join(w.format(w.file.name, warning=True) for w in loaded.warnings)
    assert text == (
        "wf.yml:3:3: warning: states.lost\n"
        '  state "lost" is never reached from "a"\n'
        "  add a next, on or moves that leads to it, or remove it\n"
        "wf.yml:4:3: warning: states.qa\n"
        '  state "qa" is never reached from "a"\n'
        "  add a next, on or moves that leads to it, or remove it"
    )


def test_start_picks_the_first_state_for_reachability(tmp_path):
    loaded = _load_text(
        tmp_path,
        "start: b\nstates:\n  a: {shell: make, next: done}\n"
        "  b: {shell: make, next: a}\n",
    )
    assert loaded.ok and loaded.warnings == []


def test_on_cap_target_counts_as_reached(tmp_path):
    loaded = _load_text(
        tmp_path,
        "on_cap: stuck\nstates:\n  a: {shell: make, next: a}\n"
        "  stuck: {human: true, moves: [a]}\n",
    )
    assert loaded.ok and loaded.warnings == []


def test_a_state_may_lead_to_the_built_in_states(tmp_path):
    loaded = _load_text(
        tmp_path,
        "states:\n  a: {shell: make, on: {pass: done, fail: needs-human}}\n",
    )
    assert loaded.ok


def test_a_steps_state_is_its_own_root_for_fix_resume(tmp_path):
    loaded = _load_text(
        tmp_path,
        "states:\n"
        "  dev:\n"
        "    steps:\n"
        "      - {name: implement, prompt: x}\n"
        "      - name: verify\n"
        "        loop: {max: 2, fix: {resume: implement, prompt: fix}}\n"
        "        steps: [{name: r, prompt: y, resume: self}]\n"
        "    next: done\n",
    )
    assert loaded.issues == []


def test_a_one_step_state_runs_under_its_name(tmp_path):
    # Two states may reuse step names: each state is its own pipeline.
    loaded = _load_text(
        tmp_path,
        "states:\n"
        "  a: {steps: [{name: x, shell: make}], next: b}\n"
        "  b: {steps: [{name: x, shell: make}], next: done}\n",
    )
    assert loaded.issues == []


def test_a_standalone_action_state_reports_instead_of_crashing(tmp_path):
    loaded = _load_text(tmp_path, "states:\n  dev: {action: [open_pr], next: done}\n")
    assert [i.path for i in loaded.issues] == ["states.dev"]


def test_an_action_list_in_steps_reports_instead_of_crashing(tmp_path):
    loaded = _load_text(tmp_path, "steps:\n  - {name: a, action: [open_pr]}\n")
    assert loaded.issues


def test_on_cap_does_not_reach_states_when_nothing_can_cap(tmp_path):
    # build -> done has no agent cycle, so recovery can never be entered
    loaded = _load_text(
        tmp_path,
        "on_cap: recovery\nstates:\n"
        "  build: {shell: make, next: done}\n"
        "  recovery: {shell: make, next: after}\n"
        "  after: {shell: make, next: done}\n",
    )
    assert [w.path for w in loaded.warnings] == ["states.recovery", "states.after"]


def test_on_cap_reaches_its_target_when_an_agent_cycle_can_cap(tmp_path):
    loaded = _load_text(
        tmp_path,
        "states:\n"
        "  build: {shell: make, next: check}\n"
        "  check: {shell: make, on: {pass: done, fail: build}}\n"
        "  stuck: {human: true, moves: [build]}\n"
        "  quiet: {shell: x, next: done, on_cap: stuck2}\n"
        "  stuck2: {human: true, moves: [build]}\n",
    )
    # build sits on a cycle, but has no on_cap of its own: needs-human.
    # quiet is never reached, so neither is its on_cap target.
    assert [w.path for w in loaded.warnings] == [
        "states.stuck",
        "states.quiet",
        "states.stuck2",
    ]


def test_state_on_cap_is_reached_when_its_state_is_on_a_cycle(tmp_path):
    loaded = _load_text(
        tmp_path,
        "states:\n"
        "  build: {shell: make, next: check, on_cap: stuck}\n"
        "  check: {shell: make, on: {pass: done, fail: build}}\n"
        "  stuck: {human: true, moves: [build]}\n",
    )
    assert loaded.ok and loaded.warnings == []


def test_threads_is_a_known_template_variable(tmp_path):
    """`hive work fix` gives the fixer `threads`: a fix prompt and a folder's
    preamble.md may use it without failing load-time checks."""
    folder = tmp_path / "wf"
    folder.mkdir()
    (folder / "workflow.yml").write_text(
        "steps:\n"
        "  - {name: implement, prompt: do it}\n"
        "  - name: verify\n"
        "    loop:\n"
        "      max: 2\n"
        '      fix: {resume: implement, prompt: "{% for t in threads %}'
        '{{ t.text }}{% endfor %}"}\n'
        "    steps:\n"
        "      - {name: test, shell: 'true'}\n"
    )
    (folder / "preamble.md").write_text(
        "{% for t in threads %}[{{ t.number }}] {{ t.text }}{% endfor %}\n"
    )
    loaded = load_workflow(source_from_path(folder), repo_root=None, home=tmp_path)
    assert loaded.ok, [i.format() for i in loaded.issues]
