"""Run control for `hive work`: answer, approve, stop, resume, attach, new.

Each command records what the user decided (an answer, an approval) next to
the run's artifacts, then continues the run through `work_run.run`. Nothing
else holds state: the engine reads the record on its next `advance`.

`stop` signals the runner that owns the ticket's claim (host, pid) with
SIGUSR1. SIGTERM stays a crash: a shutdown leaves the ticket `in-progress`
with a dead claim, so `hive work resume` continues it. The stopped runner
kills its agents, stores each stopped step as an `error` artifact with
`error_kind: stopped` (the session id stays, for `attach`), releases the
claim and leaves the ticket `ready`.
"""

from __future__ import annotations

import os
import signal
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from ..agents import runners as agent_runners
from ..agents.runner import AgentRunner, StepRequest
from ..core.errors import HiveError
from ..git import worktree_paths
from ..work import engine
from ..work.artifacts import Artifact, ArtifactMeta
from ..work.ports import Ticket
from . import work_local, work_run

APPROVED = "## Summary\n\nApproved by a human: the step was skipped.\n"


@dataclass(frozen=True)
class _Run:
    ticket: Ticket
    tickets: work_local.LocalTickets
    store: work_local.LocalStore
    claims: work_local.LocalClaims


def _open(ref: str, main_repo: Path) -> _Run:
    root, tickets = work_run.local_sources(main_repo)
    ticket = tickets.get(work_run.parse_local_ref(ref))
    run_dir = root / "runs" / ticket.id
    return _Run(
        ticket,
        tickets,
        work_local.LocalStore(run_dir),
        work_local.LocalClaims(run_dir),
    )


def _live_claim(run: _Run):
    claim = run.claims.read()
    return claim if claim and not run.claims.stale(claim) else None


def _ensure_idle(run: _Run) -> None:
    claim = _live_claim(run)
    if claim:
        raise HiveError(
            f"{run.ticket.ref} is running ({claim.owner}, step {claim.step})",
            hint="wait until it pauses, or stop it with `hive work stop`",
        )


# ---------------------------------------------------------------------------
# Questions and answers
# ---------------------------------------------------------------------------


def open_questions(
    found: list[Artifact], answers: Mapping[tuple[str, int, int], str]
) -> list[ArtifactMeta]:
    """Steps whose latest attempt asked a question nobody answered yet."""
    latest: dict[str, ArtifactMeta] = {}
    for item in sorted(found, key=lambda a: (a.meta.round, a.meta.attempt)):
        latest[item.meta.step] = item.meta
    return [
        m
        for m in latest.values()
        if m.outcome == "needs_input" and m.key not in answers
    ]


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
    run = _open(ref, main_repo)
    _ensure_idle(run)
    asked = _pick_question(open_questions(run.store.all(), run.store.answers()), step)
    try:
        run.store.put_answer(asked.step, asked.round, asked.attempt, text)
    except FileExistsError as exc:
        raise HiveError(f"step {asked.step} was answered already") from exc
    return work_run.run(run.ticket.ref, main_repo, opts)


# ---------------------------------------------------------------------------
# approve
# ---------------------------------------------------------------------------


def approve(
    ref: str, main_repo: Path, opts: work_run.Options
) -> tuple[list[str], work_run.RunReport]:
    """Skip every paused interactive step (stored as `pass`, approved by a
    human), then continue the run."""
    run = _open(ref, main_repo)
    _ensure_idle(run)
    found = run.store.all()
    source, model = work_run.load_workflow(run.ticket, main_repo, opts, found)
    nxt = engine.advance(
        model,
        [a.meta for a in found],
        answers=run.store.answers(),
        error_retries=opts.error_retries,
    )
    paused = work_run.interactive_pending(nxt.runs, model.defaults, headless=False)
    if not paused:
        raise HiveError(f"no interactive step is paused in {run.ticket.ref}")
    for step in paused:
        meta = ArtifactMeta(
            ticket=run.ticket.ref,
            workflow=source.name,
            step=step.path,
            kind=step.kind,
            round=step.round,
            attempt=step.attempt,
            outcome="pass",
        )
        run.store.put(Artifact(meta=meta, body=APPROVED))
    report = work_run.run(run.ticket.ref, main_repo, opts)
    return [r.path for r in paused], report


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Stopped:
    ticket: str
    owner: str
    pid: int
    steps: tuple[str, ...]


def stop(
    ref: str,
    main_repo: Path,
    step: str | None = None,
    kill: Callable[[int, int], None] = os.kill,
) -> Stopped:
    """Ask the runner that holds the claim to stop (SIGUSR1). A signal
    reaches the whole runner, so `step` only checks that it is running."""
    run = _open(ref, main_repo)
    claim = run.claims.read()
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
    if step and step not in steps:
        raise HiveError(f"step {step} is not running (running: {', '.join(steps)})")
    kill(pid, signal.SIGUSR1)
    return Stopped(run.ticket.ref, claim.owner, pid, steps)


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
    main_repo: Path, options: Callable[[], work_run.Options]
) -> list[Resumed]:
    """Continue every `in-progress` run whose runner is gone (a crash, a
    closed terminal, a reboot), one after another. Paused and stopped runs
    wait for the user (answer, approve, or `hive work <ticket>`)."""
    _, tickets = work_run.local_sources(main_repo)
    out = []
    for ticket in tickets.list("in-progress"):
        opts = options()
        if opts.cancel.is_set():
            break  # stopped: leave the rest in progress for next time
        run = _open(ticket.ref, main_repo)
        claim = _live_claim(run)
        if claim:
            out.append(Resumed(ticket.ref, skipped=f"running ({claim.owner})"))
            continue
        try:
            report = work_run.run(ticket.ref, main_repo, opts)
        except HiveError as exc:
            out.append(Resumed(ticket.ref, error=str(exc)))
            continue
        out.append(Resumed(ticket.ref, report=report))
    return out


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
    found: list[Artifact], answers: Mapping[tuple[str, int, int], str], step: str | None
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
    asked = [m for m in open_questions(found, answers) if m.session_id and m.agent]
    if asked:
        return asked[0]
    if not with_session:
        raise HiveError("no agent session in this run yet")
    return with_session[-1]


def attach(
    ref: str,
    main_repo: Path,
    step: str | None = None,
    runners: Mapping[str, AgentRunner] | None = None,
) -> Attach:
    """The argv that reopens a step's agent session as an interactive chat."""
    run = _open(ref, main_repo)
    meta = _session_meta(run.store.all(), run.store.answers(), step)
    assert meta.session_id and meta.agent  # _session_meta filtered on them
    runner = (runners or agent_runners.RUNNERS)[meta.agent]
    branch = work_run.branch_for(run.ticket)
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
    _, tickets = work_run.local_sources(main_repo)
    ticket = tickets.create(title.strip(), rest.strip() or title.strip())
    try:
        return work_run.run(ticket.ref, main_repo, opts)
    except HiveError as exc:
        raise HiveError(
            str(exc),
            hint=f"ticket {ticket.ref} was created; start it with "
            f"`hive work {ticket.ref}`",
        ) from exc
