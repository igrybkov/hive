"""Run control for `hive work`: answer, approve, stop, resume, attach, new.

Each command records what the user decided (an answer, an approval) next to
the run's artifacts, then continues the run through `work_run.run`. Both are
recorded by that run while it holds the ticket's claim, so no other runner
can start the same attempt meanwhile; an approval is stamped with the run's
epoch like any step. Nothing else holds state: the engine reads the record
on its next `advance`.

`stop` (also the `work.stop` op) signals the runner that owns the ticket's
claim (host, pid) with SIGUSR1, or asks its stop socket to end one step
(`--step`). SIGTERM is a crash for `hive work <ticket>` (worker commands drain:
core/sigint): the runner kills its agents and dies, leaving the ticket
`in-progress` with a dead claim, so `hive work resume` continues it. The
stopped runner kills its agents, stores each stopped
step as an `error` artifact with `error_kind: stopped` (the session id
stays, for `attach`), releases the claim and leaves the ticket `ready`.

GitHub refs (`#N`, `gh:owner/repo#N`) work too (work_open opens them).
`answer` posts a `hive:answer` comment on the issue; `move` sets the state
label; `comment` comments on the issue. Those and `approve` first check
that hive's own GitHub identity has write access: a reader's would not
count. `stop` signals a runner on this host only and names a holder on
another host. `attach` needs the ticket's worktree on this machine.
"""

from __future__ import annotations

import contextlib
import os
import signal
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..agents import runners as agent_runners
from ..agents.runner import AgentRunner, StepRequest
from ..core import hostid
from ..core.errors import HiveError
from ..git import worktree_paths
from ..work import engine
from ..work.artifacts import Artifact, ArtifactMeta
from ..work.ledger import Ledger
from ..work.models import Workflow
from ..work.ports import ArtifactStore, Claim, Comment, Ticket
from . import (
    registry,
    work_local,
    work_open,
    work_pick,
    work_restore,
    work_run,
    work_sources,
    work_states,
    work_states_board,
    work_stops,
)


def _require_writer(run: work_open.Opened, what: str) -> None:
    """A GitHub ticket: refuse when hive's own identity cannot write."""
    if check := getattr(run.tickets, "require_writer", None):
        check(what)


def _bound(run: work_open.Opened, model: Workflow) -> Ticket:
    """The ticket read again, with the workflow's states bound on its
    source (a GitHub ticket's state is a label)."""
    work_states_board.bind(run.tickets, model)
    return run.tickets.get(run.ticket.id)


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
    step resumes its own session with the answer as the next message. On
    GitHub the answer is a comment on the issue; it answers every question
    of hive's question comment (parallel steps share one)."""
    if not text.strip():
        raise HiveError("the answer is empty")

    def record(store: ArtifactStore, model: Workflow) -> None:
        # Under the run's claim: only a question the run waits on now (not
        # one a restart dropped) gets the answer. A states run passes the
        # current state's pipeline, or the whole workflow where hive runs
        # nothing (so nothing waits).
        if model.states is not None:
            raise HiveError("no question is waiting for an answer")
        waiting = engine.open_questions(
            model,
            [a.meta for a in store.all()],
            answers=store.answers(),
            error_retries=opts.error_retries,
        )
        together = store.capabilities.answers_together
        if together and waiting and step is None:
            asked = waiting[0]  # one comment answers them all
        else:
            asked = _pick_question(waiting, step)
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
    run = work_open.open_run(ref, main_repo, provision=True)
    _require_writer(run, "approve steps")
    if run.ticket.status != "needs-input":
        raise HiveError(
            f"{run.ticket.ref} is not paused (it is {run.ticket.status})",
            hint=f"start or continue it with `hive work {run.ticket.ref}` first",
        )
    found = run.store.all()
    source, model = work_run.load_workflow(run.ticket, main_repo, opts, found)
    store: ArtifactStore = run.store
    if model.states is not None:
        ticket = _bound(run, model)
        store, pipeline = work_states.current_view(run.store, model, ticket)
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
    or one step over the run's stop socket, while its siblings run on. Only
    a runner on this host: one on another host is named, not signalled."""
    # A str over the control socket.
    run = work_open.open_run(ref, Path(main_repo), store=False)
    claim, pid = _holder(run)
    if run.platform:
        _confirm_runner(run.ticket.ref, claim, pid)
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


def _on(claim: Claim) -> str:
    """` on <host>` for a chat claim of another host."""
    host = claim.owner.partition(":chat:")[0]
    return f" on {host}" if host and not hostid.is_here(host) else ""


def _holder(run: work_open.Opened) -> tuple[Claim, int]:
    """The live claim of a runner on this host, and its pid; else why not.
    An expired claim of another host reads as not running."""
    ref = run.ticket.ref
    claim = run.claims.read()
    if claim and claim.extra.get("mode") == "chat":  # no process to signal
        raise HiveError(
            f"{ref} is taken by a chat session{_on(claim)} (step {claim.step})",
            hint=f"the chat gives it back with `hive work release {ref} --take <id>`",
        )
    owner = work_local.owner_parts(claim.owner) if claim else None
    if claim is None or owner is None:
        raise HiveError(f"{ref} is not running")
    if run.claims.stale(claim):
        raise HiveError(f"{ref} is not running (its runner is gone)")
    host, pid = owner
    if not hostid.is_here(host):
        until = time.strftime("%H:%M", time.localtime(claim.expires))
        run_id = claim.owner.rsplit(":", 1)[-1]
        raise HiveError(
            f"{ref} runs on {host} (run {run_id}, step "
            f"{claim.step or 'starting'}, lease until {until})",
            hint=f"stop it on {host}: `hive work stop {ref}`",
        )
    _check_runner(ref, claim, pid)
    return claim, pid


def _confirm_runner(ref: str, claim: Claim, pid: int) -> None:
    """A GitHub claim is an issue comment: data anyone with hive's token can
    write. Signal its pid only when the runner itself confirms it, over its
    stop socket (in this user's private runtime folder): it serves this
    ticket's run, with that pid."""
    run_id = claim.owner.rsplit(":", 1)[-1]
    if work_stops.runner_of(run_id) != (ref, pid):
        raise HiveError(
            f"{ref}: no runner of run {run_id} on this host confirms it holds "
            "the ticket",
            hint="its runner may be starting or stopping: try again in a moment, "
            "or stop it where it runs (Ctrl+C)",
        )


def _check_runner(ref: str, claim: Claim, pid: int) -> None:
    """Signal only the process that took the claim: its start time must
    match the claim's. A claim (a file, or an issue comment on GitHub) is
    data, and a pid alone may name any process on this host."""
    now = work_local.process_started(pid)
    if claim.started is None or now is None or now != claim.started:
        raise HiveError(
            f"{ref}: cannot verify that pid {pid} is its runner",
            hint="its claim has no matching process start time; "
            "stop the runner where it runs (Ctrl+C), or wait until its lease ends",
        )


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
    tickets, listed = work_restore.listed(main_repo, source)
    pick = work_pick.Picker(main_repo, tickets)
    found = [
        t
        for t in listed
        if t.status == "in-progress" or (t.status == "needs-input" and pick(t))
    ]
    out = []
    for ticket in found:
        opts = options()
        if opts.cancel.is_set():
            break  # stopped: leave the rest for next time
        out.append(_resume_one(tickets, ticket, main_repo, opts))
    return out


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


def _session_here(
    run: work_open.Opened,
    found: list[Artifact],
    asked: list[ArtifactMeta],
    step: str | None,
) -> ArtifactMeta:
    """`_session_meta`; the hosts that hold the sessions when the step
    wanted (the waiting one by default) ran elsewhere (a store shared
    across hosts hides their session ids), never an older session here."""
    hosts = getattr(run.store, "elsewhere", dict)
    blanked = [m.step for m in asked if not m.session_id]
    if step is None and blanked and not any(m.session_id for m in asked):
        held = {h for s, h in hosts().items() if s in blanked}
        if held:
            raise _elsewhere(run, "no agent session for the waiting step here", held)
    try:
        return _session_meta(found, asked, step)
    except HiveError as exc:
        held = {h for s, h in hosts().items() if step is None or s == step}
        if not held:
            raise
        raise _elsewhere(run, str(exc), held) from exc


def _elsewhere(run: work_open.Opened, why: str, hosts: set[str]) -> HiveError:
    return HiveError(
        f"{why}: the agent sessions of {run.ticket.ref} are on "
        f"{', '.join(sorted(hosts))}",
        hint="attach on that machine",
    )


def _asked(
    run: work_open.Opened, main_repo: Path, found: list[Artifact]
) -> list[ArtifactMeta]:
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
    view, pipeline = work_states.current_view(run.store, model, _bound(run, model))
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
    """The argv that reopens a step's agent session as an interactive chat.
    A GitHub ticket's sessions live on the machine that ran its steps."""
    run = work_open.open_run(
        ref, main_repo, missing="attach on the machine that ran the step"
    )
    found = run.store.all()
    asked = _asked(run, main_repo, found) if step is None else []
    meta = _session_here(run, found, asked, step)
    assert meta.session_id and meta.agent  # _session_meta filtered on them
    runner = (runners or agent_runners.RUNNERS)[meta.agent]
    wt = run.worktree or worktree_paths.compute_worktree_path(
        work_run.branch_for(run.ticket, main_repo), main_repo
    )
    req = StepRequest(worktree=wt, prompt="", model=meta.model)
    argv = runner.resume_argv(req, meta.session_id, None, headless=False)
    return Attach(run.ticket.ref, meta.step, meta.agent, meta.session_id, wt, argv)


def attach_env(agent: str, parent: Mapping[str, str]) -> dict[str, str]:
    """The environment `hive work attach --exec` gives `agent`: its own
    allowlist and filter, as a step gets, plus its configured login names.
    No forge or cloud key, no other agent's login, no step's names (a
    Ctrl+R pane has its multiplexer server's environment)."""
    from ..agents.runner import clean_env
    from . import work_checks

    runner = agent_runners.RUNNERS[agent]
    own = {k: v for k, v in parent.items() if not k.startswith("HIVE_WORK_")}
    allowed = clean_env(
        own, runner.env_allow, grant=work_checks.auth_grants(runner.name)
    )
    env = runner.filter_env(allowed)
    env.setdefault("TERM", "xterm-256color")
    return env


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
    """A person moves a ticket to another state of its `states:` workflow.
    Only to one of the current state's moves, unless `force`. A local
    ticket moves under its claim, so it never races a run; a GitHub one is
    refused while a run or a chat holds it (no claim comment: each would
    notify the issue's watchers). The next run records the move (and starts
    the visit count over)."""
    run = work_open.open_run(ref, main_repo, provision=True)
    _require_writer(run, "move tickets")
    found = run.store.all()
    opts = work_run.Options(workflow=workflow)
    source, model = work_run.load_workflow(run.ticket, main_repo, opts, found)
    if model.states is None:
        raise HiveError(
            f"workflow {source.name} has no states: there is nothing to move",
            hint="continue a steps workflow with `hive work <ticket>`",
        )
    with _move_guard(run):
        ticket = _bound(run, model)  # read again, under the claim
        found = run.store.all()
        current = work_states.current_state(
            model, ticket, Ledger(a.meta for a in found)
        )
        work_states.check_move(model, current, target, force)
        run.tickets.set_state(ticket.id, target, workflow=source.name)
    return Moved(ticket.ref, current, target)


@contextlib.contextmanager
def _move_guard(run: work_open.Opened) -> Iterator[None]:
    """A local ticket: its claim, held while it moves. A GitHub ticket: no
    run or chat may hold it now."""
    if run.platform:
        held = run.claims.read()
        if held and not run.claims.stale(held):
            ref = run.ticket.ref
            raise HiveError(
                f"{ref} is held by {held.owner} (step {held.step})",
                hint=f"stop it first with `hive work stop {ref}`, or wait until "
                "it ends",
            )
        yield
        return
    owner = work_local.owner_id(f"move-{os.getpid()}")
    claim = run.claims.acquire(owner, "move", 60)
    try:
        yield
    finally:
        run.claims.release(claim)


def comment(ref: str, text: str, main_repo: Path) -> Comment:
    """Feedback on a ticket: the next agent state gets it (the
    `state.comments` template variable, shown in the preamble). On GitHub
    it is a comment on the issue by hive's account."""
    if not text.strip():
        raise HiveError("the comment is empty")
    run = work_open.open_run(ref, main_repo, store=False)
    _require_writer(run, "comment")
    return run.tickets.add_comment(run.ticket.id, text.strip())
