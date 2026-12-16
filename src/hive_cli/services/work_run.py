"""Drive one ticket through its workflow: `hive work <ticket> --headless`.

The loop: read the artifacts, ask `engine.advance` what to run, run it,
store one artifact per step, repeat. Nothing else holds state, so a run that
stops (crash, Ctrl+C, reboot) continues from its artifacts next time. When
the workflow or the repo changed meanwhile, the block where the run stands
starts over (`work_restart`).
"""

from __future__ import annotations

import contextlib
import os
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .. import git
from ..agents import runners as agent_runners
from ..agents.runner import AgentEvent, AgentRunner
from ..config import get_settings
from ..core.cancel import Cancel, CancelGroup
from ..core.errors import HiveError
from ..git import worktree_paths
from ..work import engine, fingerprint, lookup, render, review
from ..work import validate as wf_validate
from ..work.artifacts import Artifact, ArtifactMeta
from ..work.models import Workflow, step_agents, step_models
from ..work.ports import ArtifactStore, Ticket, TicketStatus
from . import (
    work_checks,
    work_events,
    work_limits,
    work_local,
    work_publish,
    work_reports,
    work_restart,
    work_sessions,
    work_sources,
    work_states,
    work_steps,
    work_stops,
    worktrees,
)

CLAIM_TTL = work_local.CLAIM_TTL
Marks = work_publish.Marks
_FINAL_STATUS: dict[str, TicketStatus] = {
    "done": "done",
    "failed": "failed",
    "needs-human": "needs-human",
}
BACKOFF = engine.BACKOFF
STOPPED_REASON = work_publish.STOPPED_REASON
APPROVED = "## Summary\n\nApproved by a human: the step was skipped.\n"


def _restart(env: work_steps.StepEnv, model: Workflow, store, opts: Options) -> Marks:
    """Restart the block where the run stands if the workflow or repo changed."""
    prints = fingerprint.fingerprints(model, env.workflow_folder)
    found = [a.meta for a in store.all()]
    stamp = work_restart.tree_stamp(env.worktree)
    chosen = work_restart.plan(
        model,
        found,
        prints,
        stamp,
        from_step=opts.restart_from,
        error_retries=opts.error_retries,
        answers=store.answers(),
    )
    for line in chosen.warnings:
        opts.progress(f"warning: {line}")
    if not chosen.restart_from:
        return Marks(work_restart.current_epoch(found), prints)
    epoch = work_restart.epoch_after(found)
    store.put(work_restart.record(env.ticket_ref, env.workflow, epoch, chosen, stamp))
    opts.progress(f"↻ restart at {chosen.restart_from}: {chosen.reason}")
    return Marks(epoch, prints)


@dataclass
class RunReport:
    ticket: Ticket
    workflow: str
    branch: str
    worktree: Path
    finished: str | None  # done | failed | needs-human | None (paused)
    reason: str
    waiting: tuple[str, ...] = ()
    artifacts: list[ArtifactMeta] = field(default_factory=list)
    approved: tuple[str, ...] = ()  # interactive steps a human skipped
    questions: tuple[ArtifactMeta, ...] = ()  # the ones `waiting` asked now
    state: str | None = None  # a states workflow: where the ticket is now

    @property
    def cost_usd(self) -> float:
        return sum(m.cost_usd or 0.0 for m in self.artifacts)

    @property
    def auths(self) -> list[str]:
        return sorted({m.auth for m in self.artifacts if m.auth})


@dataclass
class Options:
    workflow: str | None = None
    headless: bool = True
    error_retries: int = 3
    runners: Mapping[str, AgentRunner] | None = None  # tests pass fakes
    launch: work_steps.Launch | None = None
    # Set by `hive work stop` (the command's SIGUSR1 handler): running agents
    # are killed, and the run ends after the current batch.
    cancel: Cancel = field(default_factory=Cancel)
    sleep: Callable[[float], object] | None = None  # None: wakes on cancel
    clock: Callable[[], float] = time.time
    max_limit_wait: float | None = None  # None: work.usage_limit_max_wait
    restart_from: str | None = None  # `--from STEP`: rerun from that step
    # A user decision recorded while this run holds the claim, before
    # restart planning (`hive work answer`). Raising HiveError refuses it and
    # leaves the ticket as it was.
    record: Callable[[ArtifactStore, Workflow], None] | None = None
    # Paused interactive steps to record as passed (`hive work approve`), once
    # each, when the run reaches them; stamped like any other step.
    approve: frozenset[str] = frozenset()
    # Backlog mode claimed the ticket for this run id already (`hive work
    # next`, `loop`): the run takes that claim over (same owner) instead.
    run_id: str | None = None
    progress: Callable[[str], None] = lambda line: None
    on_event: Callable[[str, AgentEvent], None] = lambda step, event: None
    # `hive work take` (work_chat.Take): runs no step; a chat session takes
    # the paused interactive step and the claim with it.
    chat: Any = None
    # `hive work fix` (work_fix): run the fixer on these review threads first.
    fix: review.FixRequest | None = None
    events: Any = field(default_factory=lambda: work_events.NO_EVENTS)


def branch_for(ticket: Ticket, main_repo: Path, shared: bool = False) -> str:
    return work_sources.ticket_branch(
        ticket.source, ticket.ref, ticket.id, ticket.title, main_repo, shared
    )


def _worktree(branch: str, main_repo: Path, progress: Callable[[str], None]) -> Path:
    path = worktree_paths.compute_worktree_path(branch, main_repo)
    if path.is_dir():
        return path
    env = work_checks.git_env(main_repo)  # post-checkout hooks get no secrets
    return worktrees.provision(branch, main_repo, progress=progress, git_env=env)


def run_workflow(found: list[Artifact]) -> str | None:
    """The workflow a run started with: its latest artifact names it."""
    latest = max(found, key=lambda a: a.meta.created, default=None)
    return latest.meta.workflow if latest else None


def load_workflow(
    ticket: Ticket, main_repo: Path, opts: Options, found: list[Artifact]
):
    """--workflow, else the one the run started with, else by label."""
    by_label = get_settings().work.checked().workflow_by_label
    name = opts.workflow or ticket.workflow or run_workflow(found)
    choice = lookup.choose(name, ticket.labels, by_label)
    source = lookup.find(choice.name, main_repo)
    if source is None:
        raise HiveError(f'no workflow named "{choice.name}" ({choice.reason})')
    loaded = wf_validate.load_workflow(source, repo_root=main_repo)
    if not loaded.ok:
        details = "\n".join(i.format() for i in loaded.issues)
        raise HiveError(f"workflow {source.file} is invalid:\n{details}")
    assert loaded.model is not None  # ok implies a model
    for warning in loaded.warnings:
        opts.progress(f"warning: {warning.path}: {warning.message}")
    return source, loaded.model


def _refresh(env: work_steps.StepEnv, model, found: list[Artifact], store) -> None:
    """Template `artifacts` and resumable sessions, from the artifacts that
    count (a restart drops the rest)."""
    counted = {m.key for m in engine.current(model, [a.meta for a in found])}
    latest: dict[str, Artifact] = {}
    order = sorted(found, key=lambda a: (a.meta.epoch, a.meta.round, a.meta.attempt))
    for item in order:
        if item.meta.session_id:
            env.sessions[item.meta.step] = item.meta.session_id
        if item.meta.key in counted:
            latest[item.meta.step] = item
    env.artifacts_ctx = {
        **env.retained_ctx,
        **{
            path.rsplit("/", 1)[-1]: work_states.artifact_vars(
                a, store.path_of(path, a.meta.round, a.meta.attempt)
            )
            for path, a in latest.items()
        },
    }


def interactive_pending(runs, defaults, headless: bool) -> list:
    """The runs that need a pane (phase 3b); `--headless` runs them headless
    instead of pausing. An answer resumes its session headless."""
    if headless:
        return []
    return [
        r
        for r in runs
        if r.answer is None
        and (getattr(r.step, "mode", None) or defaults.mode) == "interactive"
    ]


def run(ref: str, main_repo: Path, opts: Options) -> RunReport:
    """Start or continue a ticket's run until it finishes or pauses."""
    with work_events.for_run(opts) as opts:  # run events, in a mux session
        return opts.events.ended(_run(ref, main_repo, opts))


def _run(ref: str, main_repo: Path, opts: Options) -> RunReport:
    sources = opts.events.observe(work_sources.open_ticket(ref, main_repo))
    ticket, tickets = sources.ticket, sources.tickets
    branch = branch_for(ticket, main_repo, sources.shared)
    wt = _worktree(branch, main_repo, opts.progress)
    store, run_dir = sources.store(wt, branch)
    found = store.all()
    source, model = load_workflow(ticket, main_repo, opts, found)
    opts.events.bind(source.name, model)
    if model.states is None:  # a states run checks each state it runs
        _check_agents(set(step_agents(model).values()), opts)
    run_id = opts.run_id or uuid.uuid4().hex[:8]
    claims = sources.claims
    crashed = work_sessions.crashed_session(work_sessions.last_claim(claims), found)
    beat = work_sessions.StepBeat(  # its claim names its one step's session
        claims,
        claims.acquire(work_local.owner_id(run_id), "start", CLAIM_TTL),
        progress=opts.progress,
    )
    approved: list[str] = []
    try:
        # Stores with a local mirror (s3) check it under the claim, so no
        # other run writes to the folder meanwhile.
        if check_mirror := getattr(store, "check_mirror", None):
            check_mirror()
        if sources.shared:  # another host pushed while it held the claim
            work_sources.sync_ticket_branch(ticket, main_repo, branch)
        sources.guard(beat.check)  # every forge write: only within the lease
        base = render.base_context(
            render.TicketVars(
                ticket.id,
                ticket.ref,
                ticket.title,
                ticket.body,
                ticket.url,
                ticket.labels,
                ticket.source,
            ),  # fmt: skip
            render.RepoVars(str(main_repo), git.get_default_branch(main_repo), str(wt)),
            source,
        )
        env = work_steps.StepEnv(
            ticket_ref=ticket.ref,
            workflow=source.name,
            workflow_folder=source.folder,
            worktree=wt,
            main_repo=main_repo,
            run_id=run_id,
            defaults=model.defaults,
            base_ctx=base,
            runners=opts.runners or agent_runners.RUNNERS,
            launch=opts.launch or work_steps.headless.run,
            on_event=lambda step, event: (
                beat.on_event(step, event),
                opts.on_event(step, event),
            ),
            run_dir=run_dir,
            preamble_file=source.folder / wf_validate.PREAMBLE_FILE
            if source.is_folder
            else None,
            step_agents=step_agents(model),
            step_models=step_models(model),
            clock=opts.clock,
            cancel=opts.cancel,
            stops=CancelGroup(opts.cancel),
            forge=sources.forge,
            branch=branch,
            shell_env_deny=work_checks.shell_deny(store),
            shared=sources.shared,
            reports=work_reports.for_run(sources.forge, branch, wt, opts.progress),
            crashed=crashed,
            on_session=beat.session,
        )

        def set_status(status: TicketStatus, **kw: str) -> None:
            beat.check()
            tickets.set_status(ticket.id, status, **kw)

        with beat:  # renewing the claim the whole time; every write within the lease
            _same_workflow(store, env.workflow, env.ticket_ref)
            if model.states is not None:
                ended = _drive_states(env, model, store, beat, opts, sources)
            else:
                nxt = _drive(env, model, store, beat, opts, set_status, approved)
    finally:
        sources.guard(lambda: None)
        if not (opts.chat and opts.chat.hand_over(claims, beat.claim)):
            claims.release(beat.claim)
    metas = [a.meta for a in store.all()]
    head = (ticket, source.name, branch, wt)
    if model.states is not None:
        e = ended
        return RunReport(*head, e.finished, e.reason, e.waiting, metas,
                         tuple(e.approved), e.questions, e.state)  # fmt: skip
    asked = engine.open_questions(
        model, metas, answers=store.answers(), error_retries=opts.error_retries
    )
    return RunReport(*head, nxt.finished, nxt.reason, nxt.waiting, metas,
                     tuple(approved), tuple(asked) if nxt.waiting else ())  # fmt: skip


def _check_agents(agents: set[str], opts: Options) -> None:
    if not opts.runners:  # fakes in tests need no binaries
        for line in work_checks.startup_checks(agents, os.environ):
            opts.progress(f"warning: {line}")


def _drive_states(env, model, store, beat, opts: Options, sources):
    """A states workflow: work_states drives it, with this module's
    restart-and-advance loop for each state's pipeline."""

    def pipeline(env, model, store, opts, approved) -> engine.Next:
        return _pipeline(env, model, store, beat, opts, approved)

    drive = work_states.Drive(
        env, model, store, beat, opts, sources.ticket, sources.tickets, pipeline,
        check=lambda agents: _check_agents(agents, opts),
    )  # fmt: skip
    return work_states.drive(drive)


def _publisher(env, model, store, beat, opts: Options) -> work_publish.Publisher:
    return work_publish.Publisher(
        env, store, beat, model, sleep=lambda s: _sleep(opts, s),
        cancel=opts.cancel, progress=opts.progress,
        waits=work_publish.waits(opts.error_retries),
    )  # fmt: skip


def _pipeline(env, model, store, beat, opts: Options, approved) -> engine.Next:
    """Commit work a failed commit left staged, then restart planning and
    the loop. With `--from`, the restart comes first, so held results it
    drops are not committed. Otherwise a run that commits held work goes on
    from the kept results, as an uninterrupted retry would: restart planning
    would read a kept fail as an interrupted failure and run its step again."""
    publisher = _publisher(env, model, store, beat, opts)
    if opts.fix and (stop := _fix_first(env, model, store, beat, opts)):
        return stop
    if opts.restart_from:
        marks = _restart(env, model, store, opts)
        if held := work_publish.recover(publisher):
            return held
    elif work_publish.held_back(store.all(), model):
        if held := work_publish.recover(publisher):
            return held
        marks = _marks(env, model, store)
    else:
        marks = _restart(env, model, store, opts)
    return _loop(env, model, store, beat, opts, marks, approved)


def _fix_first(env, model, store, beat, opts: Options) -> engine.Next | None:
    """`hive work fix`: the fixer on the review threads, as step @fix, with
    a step's retries, backoff and usage-limit waits (review.fix_after)."""
    run = review.fix_step(model, [a.meta for a in store.all()], opts.fix)
    marks = _marks(env, model, store)
    while True:
        found = store.all()
        _refresh(env, model, found, store)
        runs, wait = work_limits.runnable(env, [run], found, opts.clock())
        if runs:
            stop = _batch(env, model, store, beat, runs, found, opts, marks)
        else:
            stop = work_limits.wait_for_limit(wait or 0.0, beat, opts, _sleep)
        if stop or opts.cancel.is_set():
            return stop or engine.Next(reason=STOPPED_REASON)
        if not runs:  # waited for a usage limit: now run it
            continue
        metas = [a.meta for a in store.all()]
        what, why = review.fix_after(metas, run, opts.error_retries)
        if what == "done":
            return None
        if what == "stop":
            return engine.Next(finished="needs-human", reason=f"{run.path}: {why}")
        run = replace(run, attempt=review.next_attempt(metas, run))


def _marks(env, model, store) -> Marks:
    """The marks of a run that continues where it stands (no restart)."""
    found = [a.meta for a in store.all()]
    prints = fingerprint.fingerprints(model, env.workflow_folder)
    return Marks(work_restart.current_epoch(found), prints)


def _status_after(nxt: engine.Next, opts: Options) -> TicketStatus:
    if nxt.finished:
        return _FINAL_STATUS[nxt.finished]
    # Stopped: ready to continue. Otherwise paused for an answer or a pane.
    stopped = opts.cancel.is_set() or nxt.reason == STOPPED_REASON
    return "ready" if stopped else "needs-input"


def _same_workflow(store, name: str, ref: str) -> None:
    """A ticket's artifacts belong to one workflow: another workflow with a
    step of the same name would take that step's old result as its own."""
    used = sorted({a.meta.workflow for a in store.all()} - {name})
    if used:
        raise HiveError(
            f"{ref} already has results from workflow {', '.join(used)}, not {name}",
            hint=f"continue it with --workflow {used[0]}",
        )


def _drive(env, model, store, beat, opts: Options, set_status, approved):
    """Under the claim: record the user's decision, run, set the status.
    A refused check or record leaves the ticket's status as it was. (The
    history was read under the claim before: no other run adds to it now.)"""
    if opts.record:
        opts.record(store, model)
    set_status("in-progress", workflow=env.workflow)
    try:
        with work_stops.serving(env.run_id, env.stops, env.ticket_ref) as warning:
            if warning:
                opts.progress(f"warning: {warning}")
            nxt = _pipeline(env, model, store, beat, opts, approved)
    except BaseException:
        # Stopped (Ctrl+C, crash): the artifacts hold the progress, so the
        # ticket is ready to continue. A failed label write must not hide
        # why the run stopped. A run that lost its claim leaves the ticket's
        # status to the run that holds it now.
        if beat.lost is None:
            with contextlib.suppress(HiveError):
                set_status("ready")
        raise
    # Before the claim goes: whoever claims next sees the final status.
    beat.renew()  # a confirmed lease for the last write
    set_status(_status_after(nxt, opts))
    return nxt


def _summaries(found: list[Artifact]) -> dict[tuple[str, int, int], str]:
    out = {}
    for a in found:
        text = a.body.split("## Summary", 1)[-1].strip()
        out[a.meta.key] = text[:2000]
    return out


def _sleep(opts: Options, seconds: float) -> None:
    (opts.sleep or opts.cancel.wait)(seconds)


def _stop_for(nxt: engine.Next, model, opts: Options) -> engine.Next | None:
    """The run ends or pauses here: finished, waiting, or only interactive
    steps left (a step that needs a pane never holds back its siblings)."""
    if nxt.finished or not nxt.runs:
        return nxt
    paused = interactive_pending(nxt.runs, model.defaults, opts.headless)
    if paused and len(paused) == len(nxt.runs):
        return engine.Next(
            waiting=tuple(r.path for r in paused),
            reason="interactive steps need a pane; rerun with --headless",
        )
    if opts.chat is not None:  # a take runs nothing: other steps come first
        return engine.Next(reason=opts.chat.busy([r.path for r in nxt.runs]))
    return None


def _headless_runs(nxt: engine.Next, model, opts: Options) -> list:
    paused = interactive_pending(nxt.runs, model.defaults, opts.headless)
    return [r for r in nxt.runs if r not in paused]


def _run_batch(
    env, model, store, beat: work_local.Heartbeat, runs, found, opts: Options, marks
) -> engine.Next | None:
    """Run steps at once, commit their changes once, store one artifact each.
    A Next when the run ends here (work_publish.publish)."""
    backoff = work_limits.backoff(runs, found, opts)
    if backoff:
        with beat:
            _sleep(opts, backoff)
        if opts.cancel.is_set():
            return None  # stopped while backing off: launch nothing
    stops = env.stops or CancelGroup(opts.cancel)
    # Every running step, so `hive work stop --step S` can check S.
    beat.renew(step=", ".join(r.path for r in runs))
    work_reports.starting(env.reports, store, runs, opts.progress)

    def one(run):
        # Each step has its own stop, set by the run's stop too.
        with stops.step(run.path) as cancel:
            result = work_steps.execute(replace(env, cancel=cancel), run)
        left = stops.running()
        if left:  # the claim names only the steps still running
            beat.renew(step=", ".join(left))
        return result

    with beat:  # renewing until every result is published
        with ThreadPoolExecutor(max_workers=len(runs)) as pool:
            try:
                results = list(pool.map(one, runs))
            except BaseException:
                # Shell steps and agents lead their own sessions, so Ctrl+C
                # never reached them: end this run's now, or the pool waits.
                env.detached.close()
                opts.cancel.set()
                raise
        return work_publish.publish(
            _publisher(env, model, store, beat, opts), results, marks
        )


def _approve(env, store, nxt: engine.Next, model, opts, marks, approved) -> bool:
    """Record the paused interactive steps `hive work approve` named as
    passed; False when there are none to approve."""
    paused = interactive_pending(nxt.runs, model.defaults, opts.headless)
    chosen = [r for r in paused if r.path in opts.approve and r.path not in approved]
    tree = work_restart.tree_stamp(env.worktree) if chosen else ""
    for run in chosen:
        meta = ArtifactMeta(
            ticket=env.ticket_ref,
            workflow=env.workflow,
            step=run.path,
            kind=run.kind,
            round=run.round,
            attempt=run.attempt,
            outcome="pass",
        )
        artifact = work_publish.stamped(Artifact(meta=meta, body=APPROVED), marks, tree)
        work_publish.store(store, artifact, None, opts.progress)
        opts.progress(f"  {run.path}: approved")
        approved.append(run.path)
    return bool(chosen)


def _loop(
    env, model, store, beat: work_local.Heartbeat, opts: Options, marks: Marks, approved
) -> engine.Next:
    while True:
        beat.check()
        found = store.all()
        _refresh(env, model, found, store)
        current = engine.current(model, [a.meta for a in found])
        reports = env.reports or work_reports.ForgeReports(progress=opts.progress)
        reports.after_pass(env.run_id, store, found, current)
        if opts.cancel.is_set():  # stopped: what finished is reported above
            return engine.Next(reason=STOPPED_REASON)
        nxt = engine.advance(
            model,
            [a.meta for a in found],
            summaries=_summaries(found),
            answers=store.answers(),
            error_retries=opts.error_retries,
        )
        stop = _stop_for(nxt, model, opts)
        if stop and _approve(env, store, nxt, model, opts, marks, approved):
            continue
        if stop:
            return _halt(env, store, nxt, model, opts, marks, stop)
        runs, wait = work_limits.runnable(
            env, _headless_runs(nxt, model, opts), found, opts.clock()
        )
        if not runs:
            stop = work_limits.wait_for_limit(wait or 0.0, beat, opts, _sleep)
        elif stop := _batch(env, model, store, beat, runs, found, opts, marks):
            reports.after_stop(env.run_id, store, model)  # no pass follows
        if stop:
            return stop


def _halt(env, store, nxt, model, opts: Options, marks, stop) -> engine.Next:
    """The run ends here; a take hands the paused step to its chat."""
    opts.events.halted(nxt)
    if stop.waiting and opts.chat is not None:
        paused = interactive_pending(nxt.runs, model.defaults, False)
        opts.chat.paused(env, store, paused, marks)
    return stop


def _batch(env, model, store, beat, runs, found, opts, marks) -> engine.Next | None:
    """Run one batch; a Next when a stop of one of its steps ends the run."""
    # Back off on errors that still count: a restart drops the rest.
    keys = {m.key for m in engine.current(model, [a.meta for a in found])}
    counted = [a for a in found if a.meta.key in keys]
    return _run_batch(env, model, store, beat, runs, counted, opts, marks)
