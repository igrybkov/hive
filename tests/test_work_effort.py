"""`effort:` on workflow steps: the model, the per-round rule, validation.

The runner flags live in test_agents_runners.py (TestEffort); the looped
end-to-end case lives in test_work_run.py.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hive_cli.work import render
from hive_cli.work.models import (
    AgentStep,
    Defaults,
    Fix,
    Workflow,
    effort_of,
    effort_sent,
)
from hive_cli.work.validate import load_workflow, source_from_path


def step(**kw) -> AgentStep:
    return AgentStep(name="s", prompt="x", **kw)


class TestModel:
    def test_one_level_is_a_list_of_one(self):
        assert step(effort="high").effort == ["high"]
        assert step(effort=["xhigh", "medium"]).effort == ["xhigh", "medium"]
        assert step().effort is None

    @pytest.mark.parametrize("bad", ["hihg", ["high", "mdium"], [], 3])
    def test_bad_values_are_rejected(self, bad):
        with pytest.raises(ValidationError):
            step(effort=bad)

    def test_defaults_take_effort(self):
        assert Defaults(effort="low").effort == ["low"]

    def test_a_resumed_fixer_may_set_effort(self):
        fix = Fix(resume="implement", effort="low", prompt="fix")
        assert fix.effort == ["low"]

    def test_a_resumed_fixer_still_may_not_set_model(self):
        with pytest.raises(ValidationError, match="agent and model"):
            Fix(resume="implement", model="m", prompt="fix")


class TestEffortOf:
    def test_by_round_and_the_last_repeats(self):
        s = step(effort=["xhigh", "medium"])
        got = [effort_of(s, Defaults(), r) for r in (1, 2, 3, 7)]
        assert got == ["xhigh", "medium", "medium", "medium"]

    def test_outside_a_loop_the_first_level(self):
        assert effort_of(step(effort=["xhigh", "low"]), Defaults(), None) == "xhigh"

    def test_own_wins_over_the_default(self):
        defaults = Defaults(effort="low")
        assert effort_of(step(effort="high"), defaults, None) == "high"

    def test_default_applies_to_every_agent(self):
        # Unlike `model`, which reaches only the default agent.
        defaults = Defaults(agent="claude", effort=["high", "low"])
        codex = step(agent="codex")
        assert effort_of(codex, defaults, 2) == "low"

    def test_none_set_leaves_it_to_the_agent(self):
        assert effort_of(step(), Defaults(), 1) == ""

    def test_a_fixer_has_its_own(self):
        fix = Fix(resume="implement", effort="medium", prompt="fix")
        assert effort_of(fix, Defaults(effort="max"), 1) == "medium"

    def test_codex_lacks_max(self):
        assert effort_sent("codex", "max") == "xhigh"
        assert effort_sent("claude", "max") == "max"
        assert effort_sent("codex", "high") == "high"


def test_preview_renders_step_effort(tmp_path):
    # `hive work config` renders every prompt; step.effort must exist there.
    loaded = _load(
        tmp_path,
        "defaults: {effort: low}\n"
        "steps:\n"
        "  - {name: a, prompt: 'at {{ step.effort }}', effort: [high, low]}\n"
        "  - {name: b, prompt: 'at {{ step.effort }}'}\n",
    )
    out = render.render_all(loaded.model, loaded.source, {})
    prompts = {r.step: r.text or r.error for r in out if r.field == "prompt"}
    assert prompts == {"a": "at high", "b": "at low"}


def _load(tmp_path, text: str):
    wf = tmp_path / "wf.yml"
    wf.write_text(text)
    return load_workflow(source_from_path(wf), repo_root=None, home=tmp_path)


class TestValidate:
    def test_bad_level_points_at_the_value(self, tmp_path):
        loaded = _load(
            tmp_path,
            "steps:\n"
            "  - {name: a, prompt: x, effort: hihg}\n"
            "  - {name: b, prompt: x, effort: [high, mdium]}\n",
        )
        a, b = loaded.issues
        assert (a.path, a.message, a.hint) == (
            "steps[0].effort",
            'unknown effort "hihg"',
            'did you mean "high"?',
        )
        assert a.allowed == ("low", "medium", "high", "xhigh", "max")
        assert (b.path, b.message) == ("steps[1].effort[1]", 'unknown effort "mdium"')
        assert (b.pos.line, b.pos.column) == (3, 41)

    def test_wrong_shape(self, tmp_path):
        loaded = _load(
            tmp_path,
            "steps:\n"
            "  - {name: a, prompt: x, effort: 3}\n"
            "  - {name: b, prompt: x, effort: []}\n",
        )
        assert [(i.path, i.message) for i in loaded.issues] == [
            (
                "steps[0].effort",
                "effort must be a level or a list of levels by loop round",
            ),
            ("steps[1].effort", "effort needs at least one level"),
        ]

    def test_a_valid_workflow_with_effort(self, tmp_path):
        loaded = _load(
            tmp_path,
            "defaults: {effort: high}\n"
            "steps:\n"
            "  - {name: implement, prompt: x}\n"
            "  - name: verify\n"
            "    loop: {max: 3, fix: {resume: implement, effort: low, prompt: f}}\n"
            "    steps:\n"
            "      - {name: review, agent: codex, prompt: r, effort: [xhigh, low]}\n",
        )
        assert loaded.ok and loaded.warnings == []
        assert isinstance(loaded.model, Workflow)

    def test_codex_max_warns_but_validates(self, tmp_path):
        loaded = _load(
            tmp_path,
            "steps:\n"
            "  - {name: a, agent: codex, prompt: x, effort: [max, low]}\n"
            "  - {name: b, agent: claude, prompt: x, effort: max}\n",
        )
        assert loaded.ok
        (warning,) = loaded.warnings
        assert warning.path == "steps[0].effort"
        assert warning.message == 'codex runs "max" effort as "xhigh"'

    def test_default_max_warns_at_each_codex_step(self, tmp_path):
        loaded = _load(
            tmp_path,
            "defaults: {effort: max}\n"
            "steps:\n"
            "  - {name: a, prompt: x}\n"
            "  - {name: b, agent: codex, prompt: x}\n",
        )
        (warning,) = loaded.warnings
        assert warning.path == "steps[1]"
        assert "from defaults.effort" in warning.message

    def test_a_fixer_resuming_codex_warns(self, tmp_path):
        loaded = _load(
            tmp_path,
            "steps:\n"
            "  - {name: implement, agent: codex, prompt: x}\n"
            "  - name: verify\n"
            "    loop: {max: 2, fix: {resume: implement, effort: max, prompt: f}}\n"
            "    steps:\n"
            "      - {name: test, shell: 'true'}\n",
        )
        (warning,) = loaded.warnings
        assert warning.path == "steps[1].loop.fix.effort"
