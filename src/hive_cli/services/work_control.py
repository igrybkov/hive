"""Run control for `hive work`: answer, approve, stop, resume, attach, new.

Each command records what the user decided (an answer, an approval) next to
the run's artifacts, then continues the run through `work_run.run`. Both are
recorded by that run while it holds the ticket's claim, so no other runner
can start the same attempt meanwhile; an approval is stamped with the run's
epoch like any step. Nothing else holds state: the engine reads the record
on its next `advance`.

`stop` (also the `work.stop` op) signals the runner that owns the ticket's
claim (host, pid) with SIGUSR1, or asks its stop socket to end one step
(`--step`). SIGTERM stays a crash: the runner kills its agents and dies,
leaving the ticket `in-progress` with a dead claim, so `hive work resume`
continues it. The stopped runner kills its agents, stores each stopped
step as an `error` artifact with `error_kind: stopped` (the session id
stays, for `attach`), releases the claim and leaves the ticket `ready`.
"""

from __future__ import annotations

import os
import signal
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..agents import runners as agent_runners
from ..agents.runner import AgentRunner, StepRequest
from ..core.errors import HiveError
from ..git import worktree_paths
from ..work import engine
from ..work.artifacts import Artifact, ArtifactMeta
from ..work.ledger import Ledger
from ..work.models import Workflow
from ..work.ports import ArtifactStore, Comment, Ticket
from . import (
    registry,
    work_backlog,
    work_local,
    work_pick,
    work_run,
    work_sources,
    work_states,
    work_stops,
)


@dataclass(frozen=True)
class _Run:
    ticket: Ticket
    tickets: work_local.LocalTickets
    store: work_local.LocalStore
    claims: work_local.LocalClaims


def _open(ref: str, main_repo: Path) -> _Run:
    root, tickets = work_sources.local_sources(main_repo)
    ticket = tickets.get(work_sources.parse_local_ref(ref))
    run_dir = root / "runs" / ticket.id
    return _Run(
        ticket,
        tickets,
        work_local.LocalStore(run_dir),
        tickets.claims(ticket.id),
    )


# ---------------------------------------------------------------------------
# Questions and answers
# ---------------------------------------------------------------------------


def _pick_question(asked: list[ArtifactMeta], step: str | None) -> ArtifactMeta:
    if step:
        match = [m for m in asked if m.step == step]
        if not match:
            waiting = ", ".join(m.step for m in asked) or "none"
            raise HiveError(f"step {step} has no open question (waiting: {waiting})")
        return match[0]
    if not asked:
        raise HiveError("no question is waiting for an answer")
    if len(asked) > 1:
        names = ", ".join(m.step for m in asked)
        raise HiveError(
            f"{len(asked)} questions are waiting ({names})",
            hint="pick one with --step",
        )
    return asked[0]


def answer(
    ref: str,
    text: str,
    main_repo: Path,
    opts: work_run.Options,
    step: str | None = None,
) -> work_run.RunReport:
    """Record the answer to a waiting question, then continue the run: the
    step resumes its own session with the answer as the next message."""
    if not text.strip():
        raise HiveError("the answer is empty")

    def record(store: ArtifactStore, model: Workflow) -> None:
        # Under the run's claim: only a question the run waits on now (not
        # one a restart dropped) gets the answer. A states run passes the
        # current state's pipeline, or the whole workflow where hive runs
        # nothing (so nothing waits).
        if model.states is not None:
            raise HiveError("no question is waiting for an answer")
        asked = _pick_question(
            engine.open_questions(
                model,
                [a.meta for a in store.all()],
                answers=store.answers(),
                error_retries=opts.error_retries,
            ),
            step,
        )
        try:
            store.put_answer(asked.step, asked.round, asked.attempt, text)
        except FileExistsError as exc:
            raise HiveError(f"step {asked.step} was answered already") from exc

    return work_run.run(ref, main_repo, replace(opts, record=record))


# ---------------------------------------------------------------------------
# approve
# ---------------------------------------------------------------------------


def approve(
    ref: str, main_repo: Path, opts: work_run.Options
) -> tuple[list[str], work_run.RunReport]:
    """Skip every interactive step the run paused at (stored as `pass`,
    approved by a human), then continue the run. Only a run that paused
    (`needs-input`) qualifies: a fresh or stopped one never showed the step."""
    run = _open(ref, main_repo)
    if run.ticket.status != "needs-input":
        raise HiveError(
            f"{run.ticket.ref} is not paused (it is {run.ticket.status})",
            hint=f"start or continue it with `hive work {run.ticket.ref}` first",
        )
    found = run.store.all()
    source, model = work_run.load_workflow(run.ticket, main_repo, opts, found)
    store: ArtifactStore = run.store
    if model.states is not None:
        store, pipeline = work_states.current_view(run.store, model, run.ticket)
        if pipeline is None:
            raise HiveError(f"no interactive step is paused in {run.ticket.ref}")
        model = pipeline
    nxt = engine.advance(
        model,
        [a.meta for a in store.all()],
        answers=store.answers(),
        error_retries=opts.error_retries,
    )
    paused = work_run.interactive_pending(nxt.runs, model.defaults, headless=False)
    if not paused:
        raise HiveError(f"no interactive step is paused in {run.ticket.ref}")
    names = frozenset(r.path for r in paused)
    report = work_run.run(run.ticket.ref, main_repo, replace(opts, approve=names))
    return list(report.approved), report


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Stopped:
    ticket: str
    owner: str
    pid: int
    steps: tuple[str, ...]


@registry.op("work.stop")
def stop(
    ref: str,
    main_repo: Path | str,
    step: str | None = None,
    kill: Callable[[int, int], None] = os.kill,
    stop_step: Callable[[str, str], bool | None] | None = None,
) -> Stopped:
    """Ask the runner that holds the claim to stop: the whole run (SIGUSR1),
    or one step over the run's stop socket, while its siblings run on."""
    run = _open(ref, Path(main_repo))  # a str over the control socket
    claim = run.claims.read()
    if claim and claim.extra.get("mode") == "chat":  # no process to signal
        raise HiveError(
            f"{run.ticket.ref} is taken by a chat session (step {claim.step})",
            hint="the chat gives it back with "
            f"`hive work release {run.ticket.ref} --take <id>`",
        )
    owner = work_local.owner_parts(claim.owner) if claim else None
    if claim is None or owner is None:
        raise HiveError(f"{run.ticket.ref} is not running")
    host, pid = owner
    if host != socket.gethostname():
        raise HiveError(
            f"{run.ticket.ref} runs on {host}", hint="stop it on that machine"
        )
    if run.claims.stale(claim):
        raise HiveError(f"{run.ticket.ref} is not running (its runner is gone)")
    steps = tuple(s for s in claim.step.split(", ") if s)
    if not step:
        kill(pid, signal.SIGUSR1)
        return Stopped(run.ticket.ref, claim.owner, pid, steps)
    running = f"running: {', '.join(steps) or 'none'}"
    if step not in steps:
        raise HiveError(f"step {step} is not running ({running})")
    stopped = (stop_step or work_stops.stop_step)(claim.owner.rsplit(":", 1)[-1], step)
    if stopped is None:
        raise HiveError(
            f"{run.ticket.ref} did not answer the stop of step {step}",
            hint="stop without --step to stop the whole run",
        )
    if not stopped:
        raise HiveError(f"step {step} is not running ({running})")
    return Stopped(run.ticket.ref, claim.owner, pid, (step,))


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Resumed:
    ref: str
    report: work_run.RunReport | None = None
    skipped: str = ""  # why it did not run
    error: str = ""


def resume_all(
    main_repo: Path,
    options: Callable[[], work_run.Options],
    source: str | None = None,
) -> list[Resumed]:
    """Continue every `in-progress` run whose runner is gone (a crash, a
    closed terminal, a reboot), one after another. Paused and stopped runs
    wait for the user (answer, approve, or `hive work <ticket>`), and so do
    needs-human and failed ones: rerunning them is a paid retry. On GitHub
    (`source="github"`) a needs-input ticket whose question has a settled
    reply continues too: the reply is its answer."""
    if source in (None, "local"):
        tickets: Any = work_sources.local_sources(main_repo)[1]
    else:
        tickets = work_backlog.ticket_source(source, main_repo)
    if refresh := getattr(tickets, "refresh", None):
        refresh()
    pick = work_pick.Picker(main_repo, tickets)
    found = [
        t
        for t in _every_page(tickets)
        if t.status == "in-progress" or (t.status == "needs-input" and pick(t))
    ]
    out = []
    for ticket in found:
        opts = options()
        if opts.cancel.is_set():
            break  # stopped: leave the rest for next time
        out.append(_resume_one(tickets, ticket, main_repo, opts))
    return out


def _every_page(tickets: Any) -> list[Ticket]:
    """Every ticket the source lists, all pages of a GitHub search."""
    found = list(tickets.list(None))
    turn = getattr(tickets, "turn_page", None)
    while turn and turn():
        found += tickets.list(None)
    return found


class _NotInFlight(HiveError):
    pass


def _gone(status: str, was: str) -> str:
    """Why a ticket whose status changed is skipped."""
    if was == "in-progress":
        return f"no longer in progress (it is {status})"
    return f"no longer {was} (it is {status})"


def _resume_one(
    tickets: Any, ticket: Ticket, main_repo: Path, opts: work_run.Options
) -> Resumed:
    """One ticket, checked again now (the list is old by now) and once more
    under the run's claim: another runner may have ended it meanwhile."""
    ref, was = ticket.ref, ticket.status
    claims = tickets.claims(ticket.id)
    claim = claims.read()
    if claim and not claims.stale(claim):
        return Resumed(ref, skipped=f"running ({claim.owner})")
    status = tickets.get(ticket.id).status
    if status != was:
        return Resumed(ref, skipped=_gone(status, was))

    def check(store, model) -> None:
        now = tickets.get(ticket.id).status
        if now != was:
            raise _NotInFlight(_gone(now, was))

    try:
        report = work_run.run(ref, main_repo, replace(opts, record=check))
    except _NotInFlight as exc:
        return Resumed(ref, skipped=str(exc))
    except HiveError as exc:
        return Resumed(ref, error=str(exc))
    return Resumed(ref, report=report)


# ---------------------------------------------------------------------------
# attach
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Attach:
    ticket: str
    step: str
    agent: str
    session_id: str
    worktree: Path
    argv: list[str]


def _session_meta(
    found: list[Artifact], asked: list[ArtifactMeta], step: str | None
) -> ArtifactMeta:
    """`step`'s latest session; else the open question; else the latest."""
    with_session = sorted(
        (a.meta for a in found if a.meta.session_id and a.meta.agent),
        key=lambda m: (m.created, m.round, m.attempt),
    )
    if step:
        match = [m for m in with_session if m.step == step]
        if not match:
            raise HiveError(f"no agent session for step {step} yet")
        return match[-1]
    asked = [m for m in asked if m.session_id and m.agent]
    if asked:
        return asked[0]
    if not with_session:
        raise HiveError("no agent session in this run yet")
    return with_session[-1]


def _asked(run: _Run, main_repo: Path, found: list[Artifact]) -> list[ArtifactMeta]:
    """The open questions; none when the workflow no longer loads (attach
    then falls back to the latest stored session)."""
    try:
        _, model = work_run.load_workflow(
            run.ticket, main_repo, work_run.Options(), found
        )
    except HiveError:
        return []
    if model.states is None:
        metas = [a.meta for a in found]
        return engine.open_questions(model, metas, answers=run.store.answers())
    view, pipeline = work_states.current_view(run.store, model, run.ticket)
    if pipeline is None:
        return []
    metas = [a.meta for a in view.all()]
    asked = engine.open_questions(pipeline, metas, answers=view.answers())
    return [m.model_copy(update={"step": view.prefix + m.step}) for m in asked]


def attach(
    ref: str,
    main_repo: Path,
    step: str | None = None,
    runners: Mapping[str, AgentRunner] | None = None,
) -> Attach:
    """The argv that reopens a step's agent session as an interactive chat."""
    run = _open(ref, main_repo)
    found = run.store.all()
    asked = _asked(run, main_repo, found) if step is None else []
    meta = _session_meta(found, asked, step)
    assert meta.session_id and meta.agent  # _session_meta filtered on them
    runner = (runners or agent_runners.RUNNERS)[meta.agent]
    branch = work_run.branch_for(run.ticket, main_repo)
    wt = worktree_paths.compute_worktree_path(branch, main_repo)
    req = StepRequest(worktree=wt, prompt="", model=meta.model)
    argv = runner.resume_argv(req, meta.session_id, None, headless=False)
    return Attach(run.ticket.ref, meta.step, meta.agent, meta.session_id, wt, argv)


# ---------------------------------------------------------------------------
# new
# ---------------------------------------------------------------------------


def new(idea: str, main_repo: Path, opts: work_run.Options) -> work_run.RunReport:
    """Create a local ticket from an idea (the first line is the title),
    then start it like `hive work <ticket>`."""
    title, _, rest = idea.strip().partition("\n")
    if not title.strip():
        raise HiveError("the idea is empty")
    _, tickets = work_sources.local_sources(main_repo)
    ticket = tickets.create(title.strip(), rest.strip() or title.strip())
    try:
        return work_run.run(ticket.ref, main_repo, opts)
    except HiveError as exc:
        raise HiveError(
            str(exc),
            hint=f"ticket {ticket.ref} was created; start it with "
            f"`hive work {ticket.ref}`",
        ) from exc


# ---------------------------------------------------------------------------
# States: move and comment
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Moved:
    ticket: str
    frm: str
    to: str


def move(
    ref: str,
    target: str,
    main_repo: Path,
    *,
    force: bool = False,
    workflow: str | None = None,
) -> Moved:
    """A person moves a local ticket to another state of its `states:`
    workflow. Only to one of the current state's moves, unless `force`.
    Under the ticket's claim, so it never races a run; the next run records
    the move (and starts the visit count over)."""
    run = _open(ref, main_repo)
    found = run.store.all()
    opts = work_run.Options(workflow=workflow)
    source, model = work_run.load_workflow(run.ticket, main_repo, opts, found)
    if model.states is None:
        raise HiveError(
            f"workflow {source.name} has no states: there is nothing to move",
            hint="continue a steps workflow with `hive work <ticket>`",
        )
    owner = work_local.owner_id(f"move-{os.getpid()}")
    claim = run.claims.acquire(owner, "move", 60)
    try:
        ticket = run.tickets.get(run.ticket.id)  # read again, under the claim
        found = run.store.all()
        current = work_states.current_state(
            model, ticket, Ledger(a.meta for a in found)
        )
        work_states.check_move(model, current, target, force)
        run.tickets.set_state(ticket.id, target, workflow=source.name)
    finally:
        run.claims.release(claim)
    return Moved(ticket.ref, current, target)


def comment(ref: str, text: str, main_repo: Path) -> Comment:
    """Feedback on a local ticket: the next agent state gets it (the
    `state.comments` template variable, shown in the preamble)."""
    if not text.strip():
        raise HiveError("the comment is empty")
    run = _open(ref, main_repo)
    return run.tickets.add_comment(run.ticket.id, text.strip())
