"""The state engine: table tests for next_state, visit keys, state pipelines."""

from __future__ import annotations

import pytest
import yaml
from pydantic import ValidationError

from hive_cli.work import states
from hive_cli.work.artifacts import ArtifactMeta
from hive_cli.work.engine import advance
from hive_cli.work.models import (
    AgentStep,
    HumanState,
    IssueLabel,
    ParallelBlock,
    PrLabel,
    ProjectField,
    PrReview,
    ShellStep,
    Workflow,
)
from hive_cli.work.yamlpos import load

BOARD = load(
    """
states:
  triage:
    prompt: "/triage {{ ticket.title }}"
    moves: [planning, development, wontfix]
  planning:
    agent: claude
    mode: interactive
    prompt: plan it
    next: arch-review
  arch-review:
    human: true
    moves: [planning, ready-for-dev]
  ready-for-dev:
    next: development
  development:
    steps:
      - {name: implement, prompt: do it}
      - {name: lint, shell: make lint}
    next: code-review
  code-review:
    agent: codex
    prompt: review it
    on: {pass: qa, fail: development}
  security:
    prompt: check it
    on: {pass: qa}
    max_visits: 2
    on_cap: arch-review
  qa:
    human: true
    moves: [development, done]
    on:
      done: {type: pr_review, state: approved}
  wontfix:
    human: true
    moves: [triage]
"""
).data
PLAIN = Workflow.model_validate({"steps": [{"name": "a", "prompt": "x"}]})


def board(**root) -> Workflow:
    return Workflow.model_validate({**BOARD, **root})


# (current, outcome, move, visits) -> (kind, state)
NEXT_TABLE = [
    # next:
    ("planning", "pass", None, {}, "move", "arch-review"),
    ("development", "pass", None, {}, "move", "code-review"),
    ("development", "fail", None, {}, "move", "needs-human"),
    # a state with no work moves on at once
    ("ready-for-dev", "pass", None, {}, "move", "development"),
    # on: pass/fail
    ("code-review", "pass", None, {}, "move", "qa"),
    ("code-review", "fail", None, {}, "move", "development"),
    ("security", "fail", None, {}, "move", "needs-human"),  # no on.fail
    # the pipeline itself needs a human
    ("code-review", "needs-human", None, {}, "move", "needs-human"),
    # moves: the agent picks
    ("triage", "pass", "development", {}, "move", "development"),
    ("triage", "pass", "wontfix", {}, "move", "wontfix"),
    ("triage", "pass", None, {}, "move", "needs-human"),
    ("triage", "pass", "qa", {}, "move", "needs-human"),  # not in moves
    ("triage", "fail", "planning", {}, "move", "needs-human"),
    # human states wait
    ("arch-review", None, None, {}, "wait", "arch-review"),
    ("qa", "pass", None, {}, "wait", "qa"),
    ("needs-human", None, None, {}, "wait", "needs-human"),
    ("done", None, None, {}, "done", "done"),
    # the cap: agent -> agent only, counted on the target
    ("code-review", "fail", None, {"development": 2}, "move", "development"),
    ("code-review", "fail", None, {"development": 3}, "move", "needs-human"),
    ("code-review", "fail", None, {"development": 9}, "move", "needs-human"),
    ("development", "pass", None, {"code-review": 3}, "move", "needs-human"),
    # a state's own max_visits and on_cap
    ("triage", "pass", "planning", {"planning": 5}, "move", "needs-human"),
    # entering a human state never caps
    ("code-review", "pass", None, {"qa": 50}, "move", "qa"),
    ("planning", "pass", None, {"arch-review": 50}, "move", "arch-review"),
]


@pytest.mark.parametrize(
    ("current", "outcome", "move", "visits", "kind", "state"), NEXT_TABLE
)
def test_next_state(current, outcome, move, visits, kind, state):
    got = states.next_state(board(), current, outcome, visits=visits, move=move)
    assert (got.kind, got.state) == (kind, state)
    assert got.reason


def test_cap_reason_and_flag():
    got = states.next_state(board(), "code-review", "fail", visits={"development": 3})
    assert got.capped
    assert "development" in got.reason and "3" in got.reason
    assert not states.next_state(board(), "code-review", "fail").capped


def test_state_cap_settings_override_the_workflow():
    wf = board()
    wf.states["development"].max_visits = 2
    wf.states["development"].on_cap = "arch-review"
    got = states.next_state(wf, "code-review", "fail", visits={"development": 2})
    assert (got.state, got.capped) == ("arch-review", True)


def test_workflow_cap_settings():
    wf = board(max_visits=5, on_cap="arch-review")
    got = states.next_state(wf, "code-review", "fail", visits={"development": 4})
    assert got.state == "development"
    got = states.next_state(wf, "code-review", "fail", visits={"development": 5})
    assert (got.state, got.capped) == ("arch-review", True)


def test_cap_into_a_capped_target_goes_there_without_rechecking():
    # security's own cap sends it to arch-review, a human state
    wf = board()
    got = states.next_state(wf, "triage", "pass", visits={"security": 2})
    assert got.state == "needs-human"  # security is not a triage move
    wf.states["triage"].moves.append("security")
    got = states.next_state(
        wf, "triage", "pass", move="security", visits={"security": 2}
    )
    assert (got.state, got.capped) == ("arch-review", True)


def test_moving_to_done_finishes():
    wf = board()
    wf.states["code-review"].on.pass_ = "done"
    got = states.next_state(wf, "code-review", "pass")
    assert (got.kind, got.state) == ("done", "done")


def test_unknown_state_raises():
    with pytest.raises(ValueError, match='no state "nope"'):
        states.next_state(board(), "nope", "pass")


# A person (or a signal) moves a ticket out of a human state.
HUMAN_TABLE = [
    ("arch-review", "ready-for-dev", "move", "ready-for-dev"),
    ("arch-review", "planning", "move", "planning"),
    ("qa", "done", "done", "done"),  # in moves and a signal target
    ("wontfix", "triage", "move", "triage"),
    # needs-human may go anywhere
    ("needs-human", "development", "move", "development"),
    ("needs-human", "done", "done", "done"),
]


@pytest.mark.parametrize(("current", "move", "kind", "state"), HUMAN_TABLE)
def test_human_moves(current, move, kind, state):
    got = states.next_state(board(), current, None, move=move)
    assert (got.kind, got.state) == (kind, state)
    assert not got.capped


def test_a_signal_target_is_a_move():
    wf = board()
    wf.states["qa"].moves = ["development"]
    got = states.next_state(wf, "qa", None, move="done")
    assert got.state == "done"


def test_human_move_ignores_the_cap():
    got = states.next_state(
        board(), "arch-review", None, move="planning", visits={"planning": 99}
    )
    assert (got.state, got.capped) == ("planning", False)


@pytest.mark.parametrize(
    ("current", "move"),
    [("arch-review", "qa"), ("qa", "nope"), ("needs-human", "nope")],
)
def test_human_move_outside_the_list_raises(current, move):
    with pytest.raises(ValueError, match=f'"{move}" is not a move from {current}'):
        states.next_state(board(), current, None, move=move)


def test_an_agent_state_needs_an_outcome():
    with pytest.raises(ValueError, match="needs an outcome"):
        states.next_state(board(), "development", None)


# A plain `steps:` workflow is one implicit state; it maps to today's results.
PLAIN_TABLE = [
    ("pass", "done", "done"),
    ("fail", "failed", None),
    ("needs-human", "move", "needs-human"),
]


@pytest.mark.parametrize(("outcome", "kind", "state"), PLAIN_TABLE)
def test_plain_workflow_is_one_implicit_state(outcome, kind, state):
    assert states.start_state(PLAIN) == states.IMPLICIT_STATE
    got = states.next_state(PLAIN, states.IMPLICIT_STATE, outcome)
    assert (got.kind, got.state) == (kind, state)


@pytest.mark.parametrize(
    ("finished", "outcome"),
    [("done", "pass"), ("failed", "fail"), ("needs-human", "needs-human")],
)
def test_outcome_of_a_finished_pipeline(finished, outcome):
    assert states.outcome_of(finished) == outcome


def test_outcome_of_an_unfinished_pipeline_is_none():
    assert states.outcome_of(None) is None


# --- start -----------------------------------------------------------------


def test_start_is_the_first_state_or_start():
    assert states.start_state(board()) == "triage"
    assert states.start_state(board(start="planning")) == "planning"


def test_is_human():
    wf = board()
    assert states.is_human(wf, "qa")
    assert states.is_human(wf, "needs-human")
    assert not states.is_human(wf, "development")
    assert not states.is_human(wf, "done")
    assert not states.is_human(PLAIN, states.IMPLICIT_STATE)


# --- pipelines -------------------------------------------------------------


def test_plain_workflow_pipeline_is_itself():
    assert states.state_pipeline(PLAIN, states.IMPLICIT_STATE) is PLAIN


def test_steps_state_pipeline_keeps_its_steps_and_the_defaults():
    wf = board(defaults={"agent": "codex"})
    pipe = states.state_pipeline(wf, "development")
    assert [s.name for s in pipe.steps] == ["implement", "lint"]
    assert pipe.defaults.agent == "codex"
    assert pipe.states is None


def test_one_step_state_pipeline_is_that_step_named_after_the_state():
    pipe = states.state_pipeline(board(), "planning")
    (step,) = pipe.steps
    assert isinstance(step, AgentStep)
    assert (step.name, step.mode, step.prompt) == ("planning", "interactive", "plan it")
    assert "next" not in type(step).model_fields


def test_shell_and_parallel_state_pipelines():
    wf = Workflow.model_validate(
        {
            "states": {
                "check": {"shell": "make", "retry_flaky": 2, "next": "both"},
                "both": {
                    "parallel": [
                        {"name": "a", "prompt": "x"},
                        {"name": "b", "shell": "y"},
                    ],
                    "loop": {"max": 2},
                    "next": "done",
                },
            }
        }
    )
    (shell,) = states.state_pipeline(wf, "check").steps
    assert isinstance(shell, ShellStep) and shell.retry_flaky == 2
    (block,) = states.state_pipeline(wf, "both").steps
    assert isinstance(block, ParallelBlock)
    assert (block.name, block.loop.max) == ("both", 2)


def test_a_steps_state_loop_becomes_the_pipeline_loop():
    wf = Workflow.model_validate(
        {
            "states": {
                "dev": {
                    "steps": [{"name": "a", "shell": "x"}],
                    "loop": {"max": 3},
                    "next": "done",
                }
            }
        }
    )
    assert states.state_pipeline(wf, "dev").loop.max == 3


@pytest.mark.parametrize(
    "name", ["arch-review", "ready-for-dev", "done", "needs-human"]
)
def test_states_without_work_have_no_pipeline(name):
    assert states.state_pipeline(board(), name) is None


def test_a_state_pipeline_runs_in_the_step_engine():
    pipe = states.state_pipeline(board(), "development")
    nxt = advance(pipe, [])
    assert [r.path for r in nxt.runs] == ["implement"]


# --- artifact keys ---------------------------------------------------------


def _meta(step: str, outcome: str = "pass", **kw) -> ArtifactMeta:
    return ArtifactMeta(
        ticket="1",
        workflow="w",
        step=step,
        kind="shell",
        round=1,
        attempt=1,
        outcome=outcome,
        **kw,
    )


def test_plain_workflow_keeps_todays_step_paths():
    assert states.artifact_step(PLAIN, states.IMPLICIT_STATE, 1, "verify/lint") == (
        "verify/lint"
    )


def test_states_workflow_prefixes_state_and_visit():
    assert states.artifact_step(board(), "development", 2, "implement") == (
        "development@2/implement"
    )


@pytest.mark.parametrize(
    ("step", "split"),
    [
        ("development@2/implement", ("development", 2, "implement")),
        ("dev@10/verify/fix", ("dev", 10, "verify/fix")),
        ("dev@1/@restart", ("dev", 1, "@restart")),
        ("implement", None),
        ("verify/lint", None),
        ("@restart", None),
        ("dev@x/a", None),
        ("dev@0/a", None),
    ],
)
def test_split_artifact_step(step, split):
    assert states.split_artifact_step(step) == split


def test_visit_artifacts_select_one_visit_and_strip_its_prefix():
    metas = [
        _meta("development@1/implement", "pass"),
        _meta("development@1/lint", "fail"),
        _meta("development@2/implement", "pass"),
        _meta("code-review@1/code-review", "fail"),
        _meta("implement"),
    ]
    got = states.visit_artifacts(board(), metas, "development", 2)
    assert [m.step for m in got] == ["implement"]
    pipe = states.state_pipeline(board(), "development")
    assert [r.path for r in advance(pipe, got).runs] == ["lint"]


def test_visit_artifacts_of_a_plain_workflow_are_all_of_them():
    metas = [_meta("implement"), _meta("verify/lint")]
    assert states.visit_artifacts(PLAIN, metas, states.IMPLICIT_STATE, 1) == metas


def test_visits_from_artifacts():
    metas = [
        _meta("development@1/implement"),
        _meta("development@3/implement"),
        _meta("code-review@1/code-review"),
        _meta("implement"),
    ]
    assert states.last_visits(metas) == {"development": 3, "code-review": 1}


# --- signals ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "model"),
    [
        ({"type": "issue_label", "label": "hive:qa"}, IssueLabel),
        ({"type": "pr_label", "label": "ready"}, PrLabel),
        ({"type": "pr_review", "state": "approved"}, PrReview),
        ({"type": "pr_review", "state": "changes_requested"}, PrReview),
        ({"type": "project_field", "field": "Status", "value": "QA"}, ProjectField),
    ],
)
def test_signals_parse_by_type(raw, model):
    state = HumanState.model_validate({"human": True, "on": {"qa": raw}})
    assert isinstance(state.on["qa"], model)


@pytest.mark.parametrize(
    "raw",
    [
        {"type": "pr_review", "state": "commented"},
        {"type": "issue_label"},
        {"type": "pr_label", "label": "x", "entity": "pr"},
        {"type": "nope"},
        {"label": "x"},
    ],
)
def test_bad_signals_fail(raw):
    with pytest.raises(ValidationError):
        HumanState.model_validate({"human": True, "on": {"qa": raw}})


# --- the model -------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({}, "exactly one of: steps, states"),
        ({"steps": []}, "at least 1 item"),
        ({"states": {}}, "at least 1 item"),
        ({"states": {"a": {"shell": "x", "on": {"pass_": "done"}}}}, "pass_"),
        (
            {"steps": [{"name": "a", "shell": "x"}], "states": {"a": {"next": "done"}}},
            "exactly one of: steps, states",
        ),
        (
            {"states": {"a": {"next": "done"}}, "loop": {"max": 2}},
            "loop: goes inside a state",
        ),
        (
            {"steps": [{"name": "a", "shell": "x"}], "start": "a"},
            "start only works with states:",
        ),
        ({"states": {"a": {"shell": "x"}}}, "exactly one of: next, on, moves"),
        (
            {"states": {"a": {"shell": "x", "next": "done", "on": {"pass": "done"}}}},
            "exactly one of: next, on, moves",
        ),
        ({"states": {"a": {"human": True}}}, "needs moves or on signals"),
        ({"states": {"a": {"action": "open_pr", "next": "done"}}}, "a state needs"),
        (
            {"states": {"a": {"name": "a", "shell": "x", "next": "done"}}},
            "takes its name from its key",
        ),
        ({"states": {"a": {"shell": "x", "on": {"fail": "done"}}}}, "pass"),
    ],
)
def test_model_rejects(raw, message):
    with pytest.raises(ValidationError, match=message):
        Workflow.model_validate(raw)


# --- YAML ------------------------------------------------------------------


def test_on_key_stays_a_string_in_workflow_yaml():
    # YAML 1.1 reads a plain `on` as true; a workflow key is always a name.
    data = load("on: {pass: a}\nyes: 1\nflag: on\n").data
    assert data == {"on": {"pass": "a"}, "yes": 1, "flag": True}


# --- review round 1 ----------------------------------------------------------

RECOVER = {
    "on_cap": "recover",
    "states": {
        "build": {"shell": "make", "next": "review"},
        "review": {"prompt": "r", "on": {"pass": "done", "fail": "build"}},
        "recover": {"prompt": "fix it", "next": "build"},
    },
}


def test_a_cap_target_that_is_capped_itself_goes_to_needs_human():
    wf = Workflow.model_validate(RECOVER)
    got = states.next_state(wf, "review", "fail", visits={"build": 3})
    assert (got.state, got.capped) == ("recover", True)
    # recover keeps sending the ticket back to a capped build: stop the cycle
    got = states.next_state(wf, "recover", "pass", visits={"build": 3, "recover": 3})
    assert (got.state, got.capped) == ("needs-human", True)
    assert "recover" in got.reason


@pytest.mark.parametrize("prompt", [None, ""])
def test_a_one_step_agent_state_needs_a_prompt(prompt):
    raw = {"states": {"a": {"prompt": prompt, "next": "done"}}}
    if prompt == "":
        # an empty prompt is a prompt; the pipeline builds
        wf = Workflow.model_validate(raw)
        assert states.state_pipeline(wf, "a").steps[0].prompt == ""
        return
    with pytest.raises(ValidationError, match="prompt"):
        Workflow.model_validate(raw)


def test_pickable_takes_headless_agent_states_only():
    wf = board()
    assert states.pickable(wf, "development")
    assert states.pickable(wf, "code-review")
    assert states.pickable(wf, "ready-for-dev")  # no work: hive moves it on
    for name in ("planning", "arch-review", "qa", "done", "needs-human"):
        assert not states.pickable(wf, name), name


def test_fix_threads_only_for_the_first_visit():
    from dataclasses import asdict

    from hive_cli.services import work_states_vars
    from hive_cli.work import review

    thread = review.ThreadVars(1, "a.py", 2, "alice", False, "x")
    req = review.FixRequest((thread,), "")
    assert work_states_vars.fix_threads(None, True) == {}
    assert work_states_vars.fix_threads(req, False) == {}
    assert work_states_vars.fix_threads(req, True) == {"threads": [asdict(thread)]}


@pytest.mark.parametrize(
    ("state", "takes"),
    [
        ("{prompt: x, next: done}", True),
        ("{prompt: x, mode: interactive, next: done}", False),
        ("{shell: 'true', next: done}", False),
        ("{human: true, moves: [done]}", False),
        ("{steps: [{name: a, shell: x}, {name: b, prompt: x}], next: done}", True),
        (
            "{steps: [{name: a, prompt: x, mode: interactive},"
            " {name: b, prompt: x}], next: done}",
            False,  # it parks at a
        ),
        (
            "{parallel: [{name: a, prompt: x, mode: interactive},"
            " {name: b, prompt: x}], next: done}",
            True,  # b runs beside it
        ),
        (
            "{steps: [{name: a, shell: x}], next: done,"
            " loop: {max: 2, fix: {prompt: x}}}",
            False,  # a loop's fixer runs only after a failure
        ),
    ],
)
def test_starts_headless_agent(state, takes):
    text = f"defaults: {{agent: claude}}\nstates:\n  s: {state}\n"
    model = Workflow.model_validate(yaml.safe_load(text))
    assert states.starts_headless_agent(model, "s") is takes


@pytest.mark.parametrize(
    ("steps", "takes"),
    [
        ("steps: [{name: a, prompt: x, mode: headless}]", True),
        ("steps: [{name: a, shell: x}, {name: b, prompt: x, mode: headless}]", False),
        ("steps: [{name: a, action: open_pr}, {name: b, prompt: x, mode: headless}]",
         False),
        ("parallel: [{name: a, shell: x}, {name: b, prompt: x, mode: headless}]", True),
    ],
)  # fmt: skip
def test_steps_without_a_mode_park_under_an_interactive_default(steps, takes):
    text = (
        "defaults: {agent: claude, mode: interactive}\n"
        f"states:\n  s: {{{steps}, next: done}}\n"
    )
    model = Workflow.model_validate(yaml.safe_load(text))
    assert states.starts_headless_agent(model, "s") is takes


def test_no_builtin_state_starts_a_headless_agent():
    text = "defaults: {agent: claude}\nstates:\n  s: {prompt: x, next: done}\n"
    model = Workflow.model_validate(yaml.safe_load(text))
    assert not states.starts_headless_agent(model, "done")
    assert not states.starts_headless_agent(model, "needs-human")
