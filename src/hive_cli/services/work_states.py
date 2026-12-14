"""Run a `states:` workflow: the ticket's state picks the pipeline to run.

Under one claim, the run reads the ticket's state, runs that state's step
pipeline (`states.state_pipeline`) with the same restart-and-advance loop a
`steps:` workflow uses (work_run passes it in), and applies the transition
(`states.next_state`). It goes on through agent states and stops at a human
state, at done, at an interactive state when headless, or when a step
pauses or is stopped. Nothing waits in a process: the claim goes, and the
next run reads the state again.

Each visit of a state sees only its own artifacts (`StateView`, keys
`<state>@<visit>/<path>`), so the engine, restarts and fingerprints work
on the pipeline as on a plain workflow. The state history is in the store
too (work/ledger.py). A local ticket keeps its state in the frontmatter
`status:` and hive's own status in the `hive:` marker; the state is written
first, then the record, so a crash in between reads as a person's move
(which only resets the visit count).

A GitHub ticket keeps its state in a label (work_github_states.py): a
writer's label change moves it, and so does a human state's `on:` signal
(a PR approval); hive posts one comment per state change and a paused
step's question (work_states_board.py). Writers' comments are feedback.

A state that runs again resumes, in each agent step's first try, the
session that step had in the state's previous visit (same agent). If that
try errors (the agent no longer has the session), the retry starts fresh.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

from ..core.errors import HiveError
from ..work import engine, states
from ..work.artifacts import Artifact, ArtifactMeta, StateMove
from ..work.ledger import Ledger
from ..work.models import BUILTIN_STATES, DONE, NEEDS_HUMAN, Workflow, step_agents
from ..work.models import step_models as models_of
from ..work.ports import Ticket
from . import work_publish, work_stops
from . import work_states_board as board

STOPPED_REASON = "stopped by `hive work stop`"
ENTERED = "the ticket entered the workflow"


class StateView:
    """The artifact store as one visit of one state sees it: step paths
    relative to the state's pipeline."""

    def __init__(self, store: Any, state: str, visit: int):
        self.store = store
        self.state = state
        self.prefix = f"{state}@{visit}/"
        # States runs post one comment per state change, no run status.
        self.capabilities = replace(store.capabilities, status_comment=False)
        self.runner_only_env = getattr(store, "runner_only_env", ())

    def _full(self, step: str) -> str:
        return self.prefix + step

    def put(self, artifact: Artifact, log: str | None = None) -> str:
        meta = artifact.meta.model_copy(update={"step": self._full(artifact.meta.step)})
        return self.store.put(artifact.model_copy(update={"meta": meta}), log=log)

    def all(self) -> list[Artifact]:
        out = []
        for item in self.store.all():
            if item.meta.step.startswith(self.prefix):
                step = item.meta.step.removeprefix(self.prefix)
                meta = item.meta.model_copy(update={"step": step})
                out.append(item.model_copy(update={"meta": meta}))
        return out

    def log(self, step: str, round_: int, attempt: int) -> str | None:
        return self.store.log(self._full(step), round_, attempt)

    def put_answer(self, step: str, round_: int, attempt: int, text: str) -> None:
        self.store.put_answer(self._full(step), round_, attempt, text)

    def answers(self) -> dict[tuple[str, int, int], str]:
        return {
            (step.removeprefix(self.prefix), r, a): text
            for (step, r, a), text in self.store.answers().items()
            if step.startswith(self.prefix)
        }

    def path_of(self, step: str, round_: int, attempt: int):
        return self.store.path_of(self._full(step), round_, attempt)

    def put_status(self, run_id: str, text: str) -> None:
        self.store.put_status(run_id, text)


def known(model: Workflow, name: str | None) -> bool:
    return bool(name) and (name in (model.states or {}) or name in BUILTIN_STATES)


def current_state(model: Workflow, ticket: Ticket, ledger: Ledger) -> str:
    """The ticket's state: the platform's, else the last recorded one, else
    the start (a fresh ticket's `ready`)."""
    if known(model, ticket.state):
        assert ticket.state is not None  # known() checked it
        return ticket.state
    return ledger.last.to if ledger.last else states.start_state(model)


def current_view(store: Any, model: Workflow, ticket: Ticket):
    """(view, pipeline) of the ticket's current state, read only; pipeline
    None where hive runs nothing."""
    ledger = Ledger(a.meta for a in store.all())
    state = current_state(model, ticket, ledger)
    last = ledger.last
    human = known(model, state) and states.is_human(model, state)
    visit = (
        last.visit
        if last and last.to == state
        else ledger.visit_for(state, human=human)
    )
    return StateView(store, state, visit), states.state_pipeline(model, state)


def check_move(model: Workflow, current: str, target: str, force: bool) -> None:
    """Refuse a person's move to an unknown state, and, without `force`,
    one the current state does not list."""
    if not known(model, target):
        names = ", ".join([*(model.states or {}), *BUILTIN_STATES])
        raise HiveError(f'no state "{target}" in this workflow (states: {names})')
    if force or target == current:
        return
    allowed = states.allowed_moves(model, current)
    if target not in allowed:
        moves = ", ".join(allowed) or "none"
        raise HiveError(
            f'"{target}" is not a move from {current} (moves: {moves})',
            hint="pass --force to move it anyway",
        )


Pipeline = Callable[[Any, Workflow, Any, Any, list[str]], engine.Next]


@dataclass
class Drive:
    """What one states run needs. `pipeline(env, model, store, opts,
    approved)` runs a plain pipeline to its end or pause (work_run's restart
    and loop)."""

    env: Any  # work_steps.StepEnv
    model: Workflow
    store: Any
    beat: Any  # work_local.Heartbeat
    opts: Any  # work_run.Options
    ticket: Ticket
    tickets: Any  # LocalTickets
    pipeline: Pipeline
    # Startup checks for a state's agents, run once each, just before it runs.
    check: Callable[[set[str]], None] = lambda agents: None
    checked: set[str] = field(default_factory=set)
    state: str = ""  # where the ticket is now
    why: str = ""  # why this run moved it there
    first: bool = True  # --from goes to the first visit only


@dataclass(frozen=True)
class Ended:
    state: str
    finished: str | None  # done | needs-human | None: waits or paused
    reason: str
    waiting: tuple[str, ...] = ()
    questions: tuple[ArtifactMeta, ...] = ()
    approved: list[str] = field(default_factory=list)


def _ledger(d: Drive) -> Ledger:
    return Ledger(a.meta for a in d.store.all())


def _comments(d: Drive) -> list:
    read = getattr(d.tickets, "comments", None)
    return read(d.ticket.id) if read else []


def _record(d: Drive, move: StateMove, why: str, at: str | None = None) -> None:
    ledger = _ledger(d)
    d.beat.check()
    d.store.put(ledger.record(d.ticket.ref, d.env.workflow, move, why, at))


def _enter(d: Drive, frm, to: str, by: str, why: str, capped=False, at=None):
    """Set the platform state, then record the move (`at`: when it
    happened, for a person's earlier move)."""
    again = by == "agent" and frm == to  # its visit ended with an outcome
    human = known(d.model, to) and states.is_human(d.model, to)
    visit = _ledger(d).visit_for(to, again=again, human=human)
    d.beat.check()
    d.tickets.set_state(d.ticket.id, to, marker="in-progress", workflow=d.env.workflow)
    count = max((c.number for c in _comments(d)), default=0)
    move = StateMove(
        from_=frm, to=to, visit=visit, by=by, capped=capped, comments=count
    )  # type: ignore[arg-type]
    _record(d, move, why, at)
    d.state, d.why = to, why
    if frm is not None:
        board.note(d, frm, to, by, why)
    if frm is not None:
        d.opts.progress(f"⇒ {to}: {why}")


def resolve(d: Drive) -> None:
    """The state this run starts in. A platform state that differs from the
    last record is a person's move: record it (it resets the visit count).
    One by someone who may not move it is ignored, also the state a new
    ticket holds. Then a fired signal of the human state it is in moves it
    on."""
    ledger = _ledger(d)
    state = current_state(d.model, d.ticket, ledger)
    last = ledger.last
    start = states.start_state(d.model)
    # A new ticket's own state (a label, `status:`) is checked like a move,
    # and signals count from then; no state at all is the start, from now.
    explicit = known(d.model, d.ticket.state)
    if last is not None and state == last.to:
        d.state = state
    elif last is None and not explicit:
        _enter(d, None, start, "start", ENTERED)
    elif moved := board.moved_by(d, state):
        frm, by, why = (
            (last.to, "human", moved[0]) if last else (None, "start", ENTERED)
        )
        _enter(d, frm, state, by, why, at=moved[1])
    elif last is None:  # a new ticket in a state nobody allowed: the start
        _enter(d, None, start, "start", ENTERED)
    else:  # the next state write puts the platform back
        d.state = last.to
    if hit := board.signal(d, _ledger(d).entered):
        _enter(d, d.state, hit[0], "human", hit[1])


def drive(d: Drive) -> Ended:
    """Run states until the ticket stops; under the claim, with the marker
    `in-progress` while it runs. The user's decision (`opts.record`) is
    recorded first, before any write: it sees the current state's visit and
    pipeline, or the whole workflow where hive runs nothing."""
    # Read again under the claim: a person may have moved it since.
    board.bind(d.tickets, d.model)
    d.ticket = d.tickets.get(d.ticket.id)
    board.refuse_unread(d.tickets, d.model)
    if d.opts.record:
        view, pipeline = current_view(d.store, d.model, d.ticket)
        d.opts.record(view, pipeline or d.model)
    # Before resolve may record a newer move: a crash may have lost the
    # last record's comment.
    board.recover_note(d)
    resolve(d)
    _resume_held(d)
    d.tickets.set_state(
        d.ticket.id, d.state, marker="in-progress", workflow=d.env.workflow
    )
    try:
        with work_stops.serving(d.env.run_id, d.env.stops, d.env.ticket_ref) as warning:
            if warning:
                d.opts.progress(f"warning: {warning}")
            ended = _walk(d)
    except BaseException:
        # The artifacts and the state hold the progress: ready to continue,
        # unless another run holds the claim now.
        if d.beat.lost is None:
            with contextlib.suppress(HiveError):
                d.beat.check()
                d.tickets.set_state(d.ticket.id, d.state, workflow=d.env.workflow)
        raise
    d.beat.renew()
    if ended.questions:
        board.post_questions(d, ended.state, _ledger(d).last.visit, ended.questions)  # type: ignore[union-attr]
    marker = "needs-input" if ended.waiting else None
    d.tickets.set_state(d.ticket.id, ended.state, marker=marker)
    return ended


HELD_RERUN = "rerun: commit the work a failed commit left staged"


def _resume_held(d: Drive) -> None:
    """A rerun of a ticket that waits in needs-human for work hive could not
    commit takes it back to that state's visit, whose pipeline commits it
    first. Background runs never pick a needs-human ticket (work_pick): only
    a person's rerun gets here."""
    last = _ledger(d).last
    if d.state != NEEDS_HUMAN or last is None or last.to != NEEDS_HUMAN:
        return
    back = last.from_
    if last.by != "check" or not known(d.model, back):
        return
    pipeline = states.state_pipeline(d.model, back)  # type: ignore[arg-type]
    if pipeline is None:
        return
    view = StateView(d.store, back, _ledger(d).visit_for(back))  # type: ignore[arg-type]
    if work_publish.held_back(view.all(), pipeline):
        # By `check`: the same visit goes on, and the visit counts stay.
        _enter(d, NEEDS_HUMAN, back, "check", HELD_RERUN)  # type: ignore[arg-type]


def _stop_here(d: Drive) -> Ended | None:
    state = d.state
    if d.opts.cancel.is_set():
        return Ended(state, None, STOPPED_REASON)
    if state == DONE:
        return Ended(state, "done", d.why or "the ticket is done")
    if states.is_human(d.model, state):
        finished = NEEDS_HUMAN if state == NEEDS_HUMAN else None
        waits = f"{state} waits for a person"
        return Ended(state, finished, f"{d.why}; {waits}" if d.why else waits)
    if d.opts.headless and interactive_waits(d.model, _view(d)):
        return Ended(state, None, HEADLESS.format(state=state))
    return None


HEADLESS = "{state} is interactive: a headless run does not take it"


def _view(d: Drive) -> StateView:
    """The current state's current visit."""
    return StateView(d.store, d.state, _ledger(d).last.visit)  # type: ignore[union-attr]


def interactive_waits(model: Workflow, view: StateView) -> list:
    """The interactive steps of one visit that wait for a person (a pane or
    a chat) now: none once a chat recorded them, or while other steps of the
    visit can run."""
    pipeline = states.state_pipeline(model, view.state)
    if pipeline is None or not states.is_interactive(model, view.state):
        return []
    metas = [a.meta for a in view.all()]
    nxt = engine.advance(pipeline, metas, answers=view.answers())
    mode = pipeline.defaults.mode
    waits = [
        r
        for r in nxt.runs
        if r.answer is None and (getattr(r.step, "mode", None) or mode) == "interactive"
    ]
    # Headless steps beside them run first (work_run._stop_for).
    return waits if len(waits) == len(nxt.runs) else []


def _walk(d: Drive) -> Ended:
    approved: list[str] = []
    while True:
        d.beat.check()
        stop = _stop_here(d)
        if stop:
            return replace(stop, approved=approved)
        found = _visit_move(d, approved)
        if isinstance(found, Ended):
            return found
        moved, by = found
        assert moved.state is not None  # a states workflow never "fails"
        _enter(d, d.state, moved.state, by, moved.reason, moved.capped)


def _visit_move(d: Drive, approved: list[str]) -> tuple[states.Transition, str] | Ended:
    """Run the current state; where it sends the ticket and who moved it
    there, or how the run ends here (paused)."""
    pipeline = states.state_pipeline(d.model, d.state)
    visits = _ledger(d).visits()
    if pipeline is None:  # no work here: on at once
        return states.next_state(d.model, d.state, None, visits=visits), "agent"
    if problem := _check(d, pipeline):  # settled: a person looks at it
        why = f"a startup check failed: {problem}"
        # The visit did not run: it goes on when it is back.
        return states.Transition("move", NEEDS_HUMAN, why), "check"
    nxt, move = _run_visit(d, pipeline, approved)
    if not nxt.finished:
        return _paused(d, pipeline, nxt, approved)
    if work_publish.held_back(_view(d).all(), pipeline):
        # Work hive could not commit: the visit goes on when it is back, and
        # the next run commits it first (moving back must not open a visit
        # that runs the agent again).
        why = f"{nxt.reason}; a rerun takes it back to {d.state}"
        return states.Transition("move", NEEDS_HUMAN, why), "check"
    return _after(d, nxt, move, visits), "agent"


def _after(d: Drive, nxt: engine.Next, move: str | None, visits) -> states.Transition:
    """Where a finished visit sends the ticket."""
    outcome = states.outcome_of(nxt.finished)
    moved = states.next_state(d.model, d.state, outcome, visits=visits, move=move)
    if outcome != "pass":  # why the steps did not pass
        moved = replace(moved, reason=f"{nxt.reason}; {moved.reason}")
    return moved


def settle(
    store: Any, model: Workflow, ticket: Ticket, tickets: Any, workflow: str, beat: Any
) -> str | None:
    """After a chat recorded its step (under the claim, `beat`): when that
    finished the current visit, move the ticket on as a run would right
    away. (A later run would read a failed visit as a stopped one, and
    retry it.) The new state, or None while the visit has steps left."""
    d = Drive(
        SimpleNamespace(workflow=workflow), model, store, beat,
        SimpleNamespace(progress=lambda line: None), ticket, tickets,
        pipeline=lambda *args: engine.Next(),
    )  # fmt: skip
    board.bind(tickets, model)
    resolve(d)
    pipeline = states.state_pipeline(model, d.state)
    if pipeline is None:
        return None
    view = _view(d)
    nxt = engine.advance(pipeline, [a.meta for a in view.all()], answers=view.answers())
    if not nxt.finished:
        return None
    moved = _after(d, nxt, _chosen_move(view, pipeline), _ledger(d).visits())
    assert moved.state is not None  # a states workflow never "fails"
    _enter(d, d.state, moved.state, "agent", moved.reason, moved.capped)
    return moved.state


def _check(d: Drive, pipeline: Workflow) -> str | None:
    """Startup checks for the agents a state runs, once per run each: a
    state that does not run needs none of its agents. The problem, if one
    fails."""
    agents = set(step_agents(pipeline).values()) - d.checked
    if agents:
        try:
            d.check(agents)
        except HiveError as error:
            return " ".join(filter(None, (str(error), error.hint)))
        d.checked |= agents
    return None


def _paused(d: Drive, pipeline: Workflow, nxt: engine.Next, approved) -> Ended:
    view = _view(d)
    metas = [a.meta for a in view.all()]
    asked = engine.open_questions(
        pipeline, metas, answers=view.answers(), error_retries=d.opts.error_retries
    )
    reason = nxt.reason
    if d.opts.headless and nxt.waiting and not asked:  # parked, not paused
        return Ended(d.state, None, HEADLESS.format(state=d.state), approved=approved)
    if nxt.waiting and not asked:
        reason = f"{d.state} has interactive steps: `hive work approve` skips them"
    return Ended(d.state, None, reason, nxt.waiting, tuple(asked), approved)


def state_vars(d: Drive, visit: int, floor: int) -> dict[str, Any]:
    """The `state` template variable: name, visit, moves (the agent's
    choices), and the comments made since the last agent state."""
    model = (d.model.states or {})[d.state]
    comments = [c for c in _comments(d) if c.number > floor]
    return {
        "name": d.state,
        "visit": visit,
        "moves": list(getattr(model, "moves", None) or []),
        "comments": [
            {"number": c.number, "text": c.text, "created": c.created} for c in comments
        ],
    }


def carried(
    store: Any, state: str, visit: int, agents: Mapping[str, str]
) -> dict[str, str]:
    """Agent step path -> its session in the state's newest earlier visit
    that has one, where it ran the agent `agents` names for it (the
    pipeline's step_agents; a chat take: claude for every step)."""
    best: dict[str, tuple[tuple, str]] = {}
    for item in store.all():
        split = states.split_artifact_step(item.meta.step)
        m = item.meta
        if not split or split[0] != state or split[1] >= visit:
            continue
        path = split[2]
        if not m.session_id or agents.get(path) != m.agent:
            continue
        rank = (split[1], m.epoch, m.round, m.attempt)
        if path not in best or rank > best[path][0]:
            best[path] = (rank, m.session_id)
    return {path: session for path, (_, session) in best.items()}


def artifact_vars(item: Artifact, path: Any) -> dict[str, Any]:
    """One entry of the template `artifacts` variable."""
    return {
        "meta": item.meta.model_dump(by_alias=True),
        "body": item.body,
        "path": str(path),
    }


def retained(store: Any, model: Workflow, state: str, visit: int) -> dict[str, Any]:
    """Template `artifacts` from every other visit of every state: by step
    name, the newest result that counts in its visit. The current visit's
    own results go over these (work_run._refresh)."""
    groups: dict[tuple[str, int], list[ArtifactMeta]] = {}
    items: dict[tuple, Artifact] = {}
    for item in store.all():
        split = states.split_artifact_step(item.meta.step)
        if split and split[:2] != (state, visit):
            meta = item.meta.model_copy(update={"step": split[2]})
            groups.setdefault(split[:2], []).append(meta)
            items[(split[0], split[1], *meta.key)] = item
    latest: dict[str, tuple[tuple, Artifact]] = {}
    for (name, number), metas in groups.items():
        # A state since removed from the workflow keeps its artifacts in
        # the store; they no longer count.
        pipeline = states.state_pipeline(model, name) if known(model, name) else None
        for m in engine.current(pipeline, metas) if pipeline else ():
            rank = (m.created, number, m.epoch, m.round, m.attempt)
            step = m.step.rsplit("/", 1)[-1]
            if step not in latest or rank > latest[step][0]:
                latest[step] = (rank, items[(name, number, *m.key)])
    return {
        step: artifact_vars(item, store.path_of(*item.meta.key))
        for step, (_, item) in latest.items()
    }


def _chosen_move(view: StateView, pipeline: Workflow) -> str | None:
    """The newest move among the steps' effective results: each step's
    newest that counts (a restart drops the rest), if it passed. A failed
    round's move never routes a later pass."""
    latest: dict[str, ArtifactMeta] = {}
    counted = engine.current(pipeline, [a.meta for a in view.all()])
    for m in sorted(counted, key=lambda m: (m.epoch, m.round, m.attempt)):
        latest[m.step] = m  # each step's effective result: its newest
    metas = [m for m in latest.values() if m.move and m.outcome == "pass"]
    metas.sort(key=lambda m: (m.epoch, m.created, m.round, m.attempt))
    return metas[-1].move if metas else None


def _run_visit(d: Drive, pipeline: Workflow, approved: list[str]):
    """Run the current state's pipeline; (its Next, the agent's move)."""
    ledger = _ledger(d)
    visit = ledger.last.visit  # type: ignore[union-attr]  # resolve recorded one
    view = StateView(d.store, d.state, visit)
    # Only states that ran work took comments: not human, pass or done. A
    # state since removed from the workflow took them if it ran work.
    ran = states.last_visits(a.meta for a in d.store.all())
    floor = ledger.comments_floor(
        lambda s: (
            states.state_pipeline(d.model, s) is not None
            if known(d.model, s)
            else s in ran
        )
    )
    env = replace(
        d.env,
        step_agents=step_agents(pipeline),
        step_models=models_of(pipeline),
        sessions={},
        artifacts_ctx={},
        retained_ctx=retained(d.store, d.model, d.state, visit),
        carried=carried(d.store, d.state, visit, step_agents(pipeline)),
        base_ctx={**d.env.base_ctx, "state": state_vars(d, visit, floor)},
    )
    # A states run never runs an interactive step headless: it pauses there.
    opts = replace(d.opts, headless=False)
    opts = opts if d.first else replace(opts, restart_from=None)
    d.first = False
    nxt = d.pipeline(env, pipeline, view, opts, approved)
    return nxt, _chosen_move(view, pipeline)
