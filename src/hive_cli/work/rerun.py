"""Reruns of a `states:` ticket that hive cannot just continue. Pure.

- A ticket hive put in needs-human (came_from) goes back to the visit it
  left when a person reruns it, if that visit stopped on usage or rate
  limits only (limit_stopped), or holds work a failed commit left staged
  (work_publish.held_back, checked by the caller).
- `--from STEP` runs in the ticket's state, or in the state a needs-human
  ticket came from (from_target); it refuses a step it cannot start at.
- hint: what a person runs to go on from needs-human.
"""

from __future__ import annotations

from collections.abc import Sequence

from ..core.errors import HiveError
from . import engine, states
from .artifacts import COMMIT, FATAL_ERRORS, USAGE_LIMIT, ArtifactMeta
from .ledger import Ledger
from .models import BUILTIN_STATES, NEEDS_HUMAN, Workflow, agent_of, step_agents

HELD_RERUN = "rerun: commit the work a failed commit left staged"
LIMIT_RERUN = "rerun: retry the steps that ran out of tries on usage or rate limits"
RATE_LIMIT = "rate_limit"
RESUMABLE_ERRORS = frozenset({USAGE_LIMIT, RATE_LIMIT})


def came_from(model: Workflow, ledger: Ledger) -> str | None:
    """The agent state a needs-human ticket came from, when hive moved it
    there (by agent or check, not the visit cap); else None."""
    last = ledger.last
    if last is None or last.to != NEEDS_HUMAN or last.capped:
        return None
    if last.by not in ("agent", "check") or last.from_ not in (model.states or {}):
        return None
    back = last.from_
    assert back is not None  # it is a state of the workflow
    return back if states.state_pipeline(model, back) is not None else None


def _by_run(
    pipeline: Workflow, metas: Sequence[ArtifactMeta]
) -> dict[tuple[str, int], list[ArtifactMeta]]:
    """Counted artifacts by (step, round), attempts in order."""
    out: dict[tuple[str, int], list[ArtifactMeta]] = {}
    for meta in sorted(engine.current(pipeline, metas), key=lambda m: m.attempt):
        out.setdefault((meta.step, meta.round), []).append(meta)
    return out


def _limit(meta: ArtifactMeta) -> bool:
    return meta.outcome == "error" and meta.error_kind in RESUMABLE_ERRORS


def _spent_on_limits(tries: list[ArtifactMeta], error_retries: int) -> bool | None:
    """True: the step ran out of tries on limits alone (error retries spent
    on limits, or the guessed usage-limit waits spent). False: it stopped
    otherwise (other errors among them, a fatal error, a commit). None: it
    did not stop (passed, failed, or tries left)."""
    last = tries[-1]
    if last.outcome != "error":
        return None
    if last.error_kind in FATAL_ERRORS or last.error_kind == COMMIT:
        return False
    if engine.out_of_tries(tries, error_retries) is None:
        return None
    counted = [m for m in tries if engine.counts_as_error(m)]
    # Out of error retries: on limits only? Else out of guessed limit waits.
    return len(counted) <= error_retries or all(_limit(m) for m in counted)


def limit_stopped(
    pipeline: Workflow, metas: Sequence[ArtifactMeta], error_retries: int
) -> bool:
    """The visit (metas relative to its pipeline) stopped on usage or rate
    limits only: every step out of error retries ran out on limits, or it
    is still runnable and waits on a limit (a reset past the wait cap)."""
    nxt = engine.advance(pipeline, metas, error_retries=error_retries)
    if nxt.waiting or nxt.exhausted or nxt.finished in ("done", "failed"):
        return False
    if nxt.finished is None:
        return _waits_on_limit(pipeline, nxt.runs, metas)
    runs = _by_run(pipeline, metas)
    stops = [_spent_on_limits(tries, error_retries) for tries in runs.values()]
    found = [stop for stop in stops if stop is not None]
    return bool(found) and all(found)


def _waits_on_limit(
    pipeline: Workflow, runs: Sequence[engine.RunStep], metas: Sequence[ArtifactMeta]
) -> bool:
    """A runnable visit waits on a limit: a run's newest try is one, or its
    agent has a limit with a reset time. Every try counts here, also those
    a restart dropped: an early rerun restarts the block, and the pause of
    the agent still holds (work_limits.runnable reads every artifact)."""
    agents = step_agents(pipeline)
    paused = {m.agent for m in metas if _limit(m) and m.retry_at and m.agent}
    for run in runs:
        tries = sorted(
            (m for m in metas if (m.step, m.round) == (run.path, run.round)),
            key=lambda m: m.attempt,
        )
        if (tries and _limit(tries[-1])) or _run_agent(pipeline, agents, run) in paused:
            return True
    return False


def _run_agent(
    pipeline: Workflow, agents: dict[str, str], run: engine.RunStep
) -> str | None:
    """The agent a run launches: a fixer that resumes a step runs that
    step's agent (work_steps.step_vars); shell steps launch none."""
    if run.kind == "fix":
        own = agent_of(run.step, pipeline.defaults)
        return agents.get(run.resume, own) if run.resume else own
    return agents.get(run.path)


def _step_paths(steps: Sequence, prefix: str = "") -> set[str]:
    """Every step path of a pipeline, a loop's fixer (`<block>/fix`) too."""
    out: set[str] = set()
    for step in steps:
        path = f"{prefix}{step.name}"
        out.add(path)
        if getattr(getattr(step, "loop", None), "fix", None):
            out.add(f"{path}/fix")
        for key in ("steps", "parallel"):
            children = getattr(step, key, None)
            if isinstance(children, list):
                out |= _step_paths(children, f"{path}/")
    return out


def _check_step(pipeline: Workflow, state: str, step: str) -> tuple[list[str], str]:
    """(top-level names, the top-level step `step` is in); raise for a path
    the state lacks, or a later step of a loop over the whole state."""
    names = [s.name for s in pipeline.steps or ()]
    top = step.split("/", 1)[0]
    if step not in _step_paths(pipeline.steps or ()):
        raise HiveError(
            f'--from: no step "{step}" in state {state} '
            f"(top-level steps: {', '.join(names)})"
        )
    if pipeline.loop and top != names[0]:
        raise HiveError(
            f"--from {step}: {state} loops over all its steps, so a rerun "
            f"starts at {names[0]}",
            hint=f"rerun it from its first step: --from {names[0]}",
        )
    return names, top


def _check_before(
    model: Workflow,
    metas: Sequence[ArtifactMeta],
    target: tuple[str, int],
    names: list[str],
    top: str,
) -> None:
    """Refuse a visit where a step before `top` has no passing result that
    counts: the restart would run it again."""
    state, visit = target
    pipeline = states.state_pipeline(model, state)
    assert pipeline is not None
    found = [
        # A pass a failed commit held counts: the runner commits it first.
        m.model_copy(update={"outcome": "pass", "error_kind": None})
        if m.error_kind == COMMIT and m.kept_outcome == "pass"
        else m
        for m in states.visit_artifacts(model, metas, state, visit)
    ]
    stands = engine.frontier(pipeline, found)
    if stands is not None and names.index(stands) < names.index(top):
        raise HiveError(
            f"--from {top}: {stands} has not passed in visit {visit} of {state}",
            hint=f"rerun it from there: --from {stands}",
        )


def from_target(
    model: Workflow,
    ledger: Ledger,
    metas: Sequence[ArtifactMeta],
    current: str,
    step: str,
    ref: str,
) -> tuple[str, int] | None:
    """Where `--from STEP` runs (metas: the whole store, `<state>@<visit>/`
    keys): None to restart in the current visit; (state, visit) to take the
    ticket there first. Raises HiveError for a step it cannot start at."""
    state = _rerun_state(model, ledger, current, step, ref)
    pipeline = states.state_pipeline(model, state)
    assert pipeline is not None  # _rerun_state checked it
    names, top = _check_step(pipeline, state, step)
    target = _visit_to_run(model, ledger, metas, state, current, names, top, ref)
    if top != names[0]:
        here = ledger.last.visit if ledger.last is not None else 1
        _check_before(model, metas, target or (state, here), names, top)
    return target


def _visit_to_run(
    model: Workflow,
    ledger: Ledger,
    metas: Sequence[ArtifactMeta],
    state: str,
    current: str,
    names: list[str],
    top: str,
    ref: str,
) -> tuple[str, int] | None:
    """None: restart in the current visit; else the visit to go back to."""
    newest = states.last_visits(metas).get(state)  # the newest with results
    last = ledger.last
    here = last.visit if last is not None and state == current else None
    if newest is not None and newest == here:
        return None  # this visit has results: restart in place
    if newest is None:
        if top != names[0]:
            raise HiveError(
                f"--from {top}: {state} has no results of the steps before {top}",
                hint=f"run it from the start: hive work {ref}",
            )
        return None if state == current else (state, ledger.visit_for(state))
    if state == current and top == names[0]:
        return None  # an empty visit runs from its start anyway
    return state, newest


def _rerun_state(
    model: Workflow, ledger: Ledger, current: str, step: str, ref: str
) -> str:
    """The current state, or the one a needs-human ticket came from; raise
    where hive runs no steps."""
    if current == NEEDS_HUMAN and (back := came_from(model, ledger)):
        return back
    if current in BUILTIN_STATES or states.state_pipeline(model, current) is None:
        raise HiveError(
            f"--from {step}: {ref} is in {current}, where hive runs no steps",
            hint=f"move it to the state to rerun first: hive work move {ref} <state>",
        )
    return current


def hint(
    model: Workflow,
    ledger: Ledger,
    metas: Sequence[ArtifactMeta],
    ref: str,
    error_retries: int = 3,
) -> str:
    """ "; <what to run>" for a ticket waiting in needs-human (metas: the
    whole store)."""
    back = came_from(model, ledger)
    if back is None:
        return f"; move it on: `hive work move {ref} <state>`"
    move = f"`hive work move {ref} {back}` sends it back to {back}"
    visit = states.last_visits(metas).get(back)
    pipeline = states.state_pipeline(model, back)
    stood = None
    if visit is not None and pipeline is not None:
        found = states.visit_artifacts(model, metas, back, visit)
        stood = engine.frontier(pipeline, found, error_retries=error_retries)
    if stood is None:
        return f"; {move}"
    return f"; `hive work {ref} --from {stood}` reruns {back} from {stood}, or {move}"
