"""The state engine: which state a ticket goes to next. Pure.

A `states:` workflow is a set of states, and a ticket is in one at a time.
An agent state runs a step pipeline (`state_pipeline`, run by
`engine.advance` like a `steps:` workflow), and the pipeline's outcome picks
the next state:

- `next:` goes there on pass. `on: {pass, fail}` picks by verdict. With
  `moves:` the agent names one (`hive work done --move`). A fail with no
  `on.fail`, a missing or unlisted move, and a pipeline that needs a human
  all go to `needs-human`.
- A human state (and the built-in `needs-human`) waits. A person, or one of
  its `on:` signals, moves the ticket to one of its moves. `needs-human`
  may move anywhere. `done` is the end.
- The visit cap: entering an agent state from another agent state when it
  was already entered `max_visits` times (default 3) goes to `on_cap`
  instead (default `needs-human`). The caller counts the visits and resets
  them when a person moves the ticket. A move into or out of a human state
  never caps.

A plain `steps:` workflow is one implicit state: its pipeline is the
workflow itself, its artifact keys have no prefix, and its outcome maps to
today's finish (done, failed, needs-human).

Artifact keys: a state can run many times (development after a failed
review). Each visit's artifacts use the step path `<state>@<visit>/<path>`.
`@` is not allowed in step or state names, so a key never collides.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from .artifacts import ArtifactMeta
from .models import (
    BUILTIN_STATES,
    DONE,
    NEEDS_HUMAN,
    AgentState,
    AgentStep,
    HumanState,
    ParallelBlock,
    ParallelState,
    PassState,
    ShellState,
    ShellStep,
    StepsBlock,
    StepsState,
    Workflow,
    agent_steps,
)

IMPLICIT_STATE = "steps"  # the one state of a plain `steps:` workflow
DEFAULT_MAX_VISITS = 3
_ROUTING = frozenset({"next", "on", "moves", "max_visits", "on_cap"})
_KEY = re.compile(
    r"^(?P<state>[A-Za-z0-9][A-Za-z0-9_.-]*)@(?P<visit>[1-9]\d*)/(?P<path>.+)$"
)

StateOutcome = Literal["pass", "fail", "needs-human"]
Kind = Literal["move", "wait", "done", "failed"]


@dataclass(frozen=True)
class Transition:
    """move: go to `state`. wait: a person (or a signal) moves the ticket
    out of `state`. done: the ticket is finished. failed: a plain `steps:`
    workflow failed (a `states:` workflow sends a failure to a state)."""

    kind: Kind
    state: str | None
    reason: str
    capped: bool = False


def start_state(workflow: Workflow) -> str:
    """Where a new ticket starts: `start:`, else the first state."""
    if workflow.states is None:
        return IMPLICIT_STATE
    return workflow.start or next(iter(workflow.states))


def _state(workflow: Workflow, name: str) -> Any:
    """The state model; None for a built-in state."""
    if name in BUILTIN_STATES:
        return None
    states = workflow.states if workflow.states is not None else {}
    if name not in states:
        raise ValueError(f'no state "{name}" in this workflow')
    return states[name]


def is_human(workflow: Workflow, name: str) -> bool:
    """True where hive does nothing and waits for a person."""
    if workflow.states is None:
        return False
    return name == NEEDS_HUMAN or isinstance(_state(workflow, name), HumanState)


def _is_agent(workflow: Workflow, name: str) -> bool:
    return name not in BUILTIN_STATES and not is_human(workflow, name)


def pickable(workflow: Workflow, name: str) -> bool:
    """A headless worker takes a ticket here: an agent state that is not
    interactive."""
    return _is_agent(workflow, name) and not is_interactive(workflow, name)


def outcome_of(finished: str | None) -> StateOutcome | None:
    """A pipeline's outcome from `engine.advance(...).finished`; None while
    it still runs."""
    return {"done": "pass", "failed": "fail", "needs-human": NEEDS_HUMAN}.get(
        finished or ""
    )  # type: ignore[return-value]


def next_state(
    workflow: Workflow,
    current: str,
    outcome: StateOutcome | None,
    *,
    visits: Mapping[str, int] | None = None,
    move: str | None = None,
) -> Transition:
    """Where the ticket goes from `current`. `outcome` is the outcome of the
    state's pipeline (agent states); `move` is the agent's choice (`moves:`)
    or, in a human state, the person's move or a signal's target. `visits`
    maps a state to how often it was entered since a person last moved the
    ticket. Raises ValueError for an unknown state, a human move that is not
    allowed, or an agent state with no outcome."""
    if workflow.states is None:
        return _plain(outcome)
    if current == DONE:
        return Transition("done", DONE, "the ticket is done")
    state = _state(workflow, current)
    if current == NEEDS_HUMAN or isinstance(state, HumanState):
        return _human(workflow, current, move)
    if outcome is None and not isinstance(state, PassState):
        raise ValueError(f"state {current} needs an outcome")
    target, reason = _route(state, outcome, move)
    return _enter(workflow, current, target, reason, visits or {})


def _plain(outcome: StateOutcome | None) -> Transition:
    if outcome == "pass":
        return Transition("done", DONE, "every step passed")
    if outcome == "fail":
        return Transition("failed", None, "a step failed")
    if outcome == NEEDS_HUMAN:
        return Transition("move", NEEDS_HUMAN, "the steps need a person")
    raise ValueError(f"state {IMPLICIT_STATE} needs an outcome")


def _human(workflow: Workflow, current: str, move: str | None) -> Transition:
    if move is None:
        return Transition("wait", current, f"{current} waits for a person")
    if move not in allowed_moves(workflow, current):
        raise ValueError(f'"{move}" is not a move from {current}')
    return _arrive(move, f"moved from {current}")


def allowed_moves(workflow: Workflow, current: str) -> list[str]:
    """Where a move may take a ticket from `current`: a human state's moves
    and signal targets, anywhere from needs-human, an agent state's
    `moves:`. Nothing from done, nor from an agent state without moves."""
    if current == DONE:
        return []
    if current == NEEDS_HUMAN:
        return [*(workflow.states or {}), DONE]
    state = _state(workflow, current)
    if isinstance(state, HumanState):
        return [*state.moves, *state.on]
    return list(getattr(state, "moves", None) or [])


def is_interactive(workflow: Workflow, name: str) -> bool:
    """A state with an interactive agent step: a headless run stops there."""
    pipeline = state_pipeline(workflow, name)
    if pipeline is None:
        return False
    steps = agent_steps(pipeline).values()
    return any((s.mode or pipeline.defaults.mode) == "interactive" for s in steps)


def _reaches_agent(steps: Iterable[Any], default: str) -> bool | None:
    """Running these steps in order: True once a headless agent runs, False
    where they park first, None when they end with neither."""
    results = (_step_reaches(step, default) for step in steps)
    return next((r for r in results if r is not None), None)


def _step_reaches(step: Any, default: str) -> bool | None:
    """_reaches_agent for one step. As in the runner
    (work_run.interactive_pending), any step without a mode of its own has
    the default one, a shell step or an action too. A loop's fixer does not
    count: it runs only after a failure."""
    if isinstance(step, StepsBlock):
        return _reaches_agent(step.steps, default)
    if isinstance(step, ParallelBlock):  # one that parks holds back no other
        sides = [_step_reaches(child, default) for child in step.parallel]
        return next((r for r in (True, False) if r in sides), None)
    if (getattr(step, "mode", None) or default) == "interactive":
        return False
    return True if isinstance(step, AgentStep) else None


def starts_headless_agent(workflow: Workflow, name: str) -> bool:
    """Does a visit of this state reach a headless agent step before it
    parks at a step that needs a pane?"""
    if name not in (workflow.states or {}):
        return False
    pipeline = state_pipeline(workflow, name)
    if pipeline is None:
        return False
    return bool(_reaches_agent(pipeline.steps or [], pipeline.defaults.mode))


def _route(
    state: Any, outcome: StateOutcome | None, move: str | None
) -> tuple[str, str]:
    """The target an agent state's outcome picks, and why."""
    if isinstance(state, PassState):
        return state.next, "no work in this state"
    if outcome == NEEDS_HUMAN:
        return NEEDS_HUMAN, "the state's steps need a person"
    if outcome == "fail":
        if state.on and state.on.fail:
            return state.on.fail, "the steps failed"
        return NEEDS_HUMAN, "the steps failed and the state has no on.fail"
    if state.next:
        return state.next, "the steps passed"
    if state.on:
        return state.on.pass_, "the steps passed"
    if move is None:
        return NEEDS_HUMAN, "the agent chose no move"
    if move not in state.moves:
        return NEEDS_HUMAN, f'the agent chose "{move}", which is not in moves'
    return move, f"the agent chose {move}"


def _cap(workflow: Workflow, name: str, visits: Mapping[str, int]) -> str | None:
    """Where the cap sends a ticket that enters agent state `name` now, or
    None when it may enter."""
    if not _is_agent(workflow, name):
        return None
    state = _state(workflow, name)
    cap = getattr(state, "max_visits", None) or workflow.max_visits
    if visits.get(name, 0) < (cap or DEFAULT_MAX_VISITS):
        return None
    return getattr(state, "on_cap", None) or workflow.on_cap or NEEDS_HUMAN


def _enter(
    workflow: Workflow,
    current: str,
    target: str,
    reason: str,
    visits: Mapping[str, int],
) -> Transition:
    """Go to `target`, unless the visit cap sends the ticket elsewhere. A cap
    target that is capped too goes to needs-human, so a cap never cycles."""
    to = _cap(workflow, target, visits)
    if to is None:
        return _arrive(target, f"{current}: {reason}")
    why = f"{target} was entered {visits[target]} times from agent states"
    if to != NEEDS_HUMAN and _cap(workflow, to, visits) is not None:
        why += f", and so was {to}, its on_cap"
        to = NEEDS_HUMAN
    return replace(_arrive(to, f"{why} (the visit cap)"), capped=True)


def _arrive(target: str, reason: str) -> Transition:
    if target == DONE:
        return Transition("done", DONE, reason)
    return Transition("move", target, reason)


# --- Pipelines ---------------------------------------------------------------


def state_pipeline(workflow: Workflow, name: str) -> Workflow | None:
    """The step pipeline a state runs, as a plain `steps:` workflow that
    `engine.advance` takes; None where hive runs nothing (human, pass and
    built-in states). A one-step state is that step, named after the
    state; a `parallel:` state is one parallel block named after it."""
    if workflow.states is None:
        return workflow
    state = _state(workflow, name)
    defaults = workflow.defaults
    if isinstance(state, StepsState):
        return Workflow(defaults=defaults, steps=state.steps, loop=state.loop)
    step: Any
    if isinstance(state, ParallelState):
        step = ParallelBlock(name=name, parallel=state.parallel, loop=state.loop)
    elif isinstance(state, AgentState | ShellState):
        model = AgentStep if isinstance(state, AgentState) else ShellStep
        fields = state.model_dump(exclude_unset=True, exclude=_ROUTING)
        step = model.model_validate({**fields, "name": name})
    else:
        return None
    return Workflow(defaults=defaults, steps=[step])


# --- Artifact keys -----------------------------------------------------------


def artifact_step(workflow: Workflow, state: str, visit: int, path: str) -> str:
    """The artifact step path of `path` in a state's `visit`-th run. A plain
    `steps:` workflow keeps today's paths."""
    if workflow.states is None:
        return path
    return f"{state}@{visit}/{path}"


def split_artifact_step(step: str) -> tuple[str, int, str] | None:
    """(state, visit, path) of a state artifact; None for a plain one."""
    match = _KEY.match(step)
    if not match:
        return None
    return match["state"], int(match["visit"]), match["path"]


def visit_artifacts(
    workflow: Workflow, metas: Iterable[ArtifactMeta], state: str, visit: int
) -> list[ArtifactMeta]:
    """The artifacts of one visit, with step paths relative to the state's
    pipeline, ready for `engine.advance`. A plain `steps:` workflow has one
    visit of one state: every artifact, unchanged."""
    metas = list(metas)
    if workflow.states is None:
        return metas
    out = []
    for meta in metas:
        split = split_artifact_step(meta.step)
        if split and split[:2] == (state, visit):
            out.append(meta.model_copy(update={"step": split[2]}))
    return out


def last_visits(metas: Iterable[ArtifactMeta]) -> dict[str, int]:
    """State -> the newest visit that has artifacts."""
    out: dict[str, int] = {}
    for meta in metas:
        split = split_artifact_step(meta.step)
        if split:
            out[split[0]] = max(out.get(split[0], 0), split[1])
    return out
