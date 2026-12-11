"""Drive one ticket through its workflow: `hive work <ticket> --headless`.

The loop: read the artifacts, ask `engine.advance` what to run, run it,
store one artifact per step, repeat. Nothing else holds state, so a run that
stops (crash, Ctrl+C, reboot) continues from its artifacts next time. When
the workflow or the repo changed meanwhile, the block where the run stands
starts over (`work_restart`).
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import git
from ..agents import runners as agent_runners
from ..agents.runner import AgentEvent, AgentRunner
from ..config import get_settings
from ..core.cancel import Cancel, CancelGroup
from ..core.errors import HiveError
from ..git import worktree_paths
from ..work import engine, fingerprint, lookup, render
from ..work import validate as wf_validate
from ..work.artifacts import STOPPED, Artifact, ArtifactMeta
from ..work.common import parse_duration
from ..work.models import AgentStep, Workflow, agent_of, model_of
from ..work.ports import Ticket, TicketStatus
from . import (
    work_checks,
    work_commits,
    work_local,
    work_restart,
    work_steps,
    work_stops,
    worktrees,
)

CLAIM_TTL = work_local.CLAIM_TTL
_FINAL_STATUS: dict[str, TicketStatus] = {
    "done": "done",
    "failed": "failed",
    "needs-human": "needs-human",
}
BACKOFF = (30.0, 120.0, 300.0)
STOPPED_REASON = "stopped by `hive work stop`"
APPROVED = "## Summary\n\nApproved by a human: the step was skipped.\n"


@dataclass
class Marks:
    """What every new artifact records for restarts (see work_restart)."""

    epoch: int
    prints: Mapping[str, str]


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
    record: Callable[[work_local.LocalStore, Workflow], None] | None = None
    # Paused interactive steps to record as passed (`hive work approve`), once
    # each, when the run reaches them; stamped like any other step.
    approve: frozenset[str] = frozenset()
    progress: Callable[[str], None] = lambda line: None
    on_event: Callable[[str, AgentEvent], None] = lambda step, event: None


def local_sources(main_repo: Path) -> tuple[Path, work_local.LocalTickets]:
    cfg = get_settings().work.checked()
    root = work_local.work_root(main_repo, cfg.artifacts.local_dir)
    return root, work_local.LocalTickets(root / "tickets")


def parse_local_ref(ref: str) -> str:
    if ref.startswith("local:"):
        return ref.removeprefix("local:")
    raise HiveError(
        f"{ref!r} is not a local ticket (use local:<id>)",
        hint="GitHub and Gitea ticket sources come in later phases of hive work",
    )


def branch_for(ticket: Ticket) -> str:
    return f"{ticket.source}-{ticket.id}-{render.slugify(ticket.title, 32)}"


def _worktree(branch: str, main_repo: Path, progress: Callable[[str], None]) -> Path:
    path = worktree_paths.compute_worktree_path(branch, main_repo)
    if path.is_dir():
        return path
    return worktrees.provision(branch, main_repo, progress=progress)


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


def _agent_steps(model: Workflow) -> dict[str, AgentStep]:
    out: dict[str, AgentStep] = {}

    def walk(steps, prefix):
        for step in steps:
            path = f"{prefix}{step.name}"
            if isinstance(step, AgentStep):
                out[path] = step
            for key in ("steps", "parallel"):
                walk(getattr(step, key, None) or [], f"{path}/")

    walk(model.steps, "")
    return out


def _step_agents(model: Workflow) -> dict[str, str]:
    steps = _agent_steps(model).items()
    return {path: agent_of(step, model.defaults) for path, step in steps}


def _step_models(model: Workflow) -> dict[str, str]:
    steps = _agent_steps(model).items()
    return {path: model_of(step, model.defaults) for path, step in steps}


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
        path.rsplit("/", 1)[-1]: {
            "meta": a.meta.model_dump(by_alias=True),
            "body": a.body,
            "path": str(store.path_of(path, a.meta.round, a.meta.attempt)),
        }
        for path, a in latest.items()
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
    """Start or continue a local ticket's run until it finishes or pauses."""
    root, tickets = local_sources(main_repo)
    ticket = tickets.get(parse_local_ref(ref))
    run_dir = root / "runs" / ticket.id
    store = work_local.LocalStore(run_dir)
    source, model = load_workflow(ticket, main_repo, opts, store.all())
    branch = branch_for(ticket)
    wt = _worktree(branch, main_repo, opts.progress)
    agents = set(_step_agents(model).values())
    if not opts.runners:  # fakes in tests need no binaries
        for line in work_checks.startup_checks(agents, os.environ):
            opts.progress(f"warning: {line}")
    claims = work_local.LocalClaims(run_dir)
    run_id = uuid.uuid4().hex[:8]
    claim = claims.acquire(work_local.owner_id(run_id), "start", CLAIM_TTL)
    try:
        if opts.record:
            opts.record(store, model)
    except BaseException:
        claims.release(claim)
        raise
    beat = work_local.Heartbeat(claims, claim)
    tickets.set_status(ticket.id, "in-progress", workflow=source.name)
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
        step_agents=_step_agents(model),
        step_models=_step_models(model),
        clock=opts.clock,
        cancel=opts.cancel,
        stops=CancelGroup(opts.cancel),
    )
    approved: list[str] = []
    try:
        with work_stops.serving(run_id, env.stops) as warning:
            if warning:
                opts.progress(f"warning: {warning}")
            marks = _restart(env, model, store, opts)
            nxt = _loop(env, model, store, beat, opts, marks, approved)
        # Before the claim goes: whoever claims next sees the final status.
        tickets.set_status(ticket.id, _status_after(nxt, opts))
    except BaseException:
        # Stopped (Ctrl+C, crash): the artifacts hold the progress, so the
        # ticket is ready to continue.
        tickets.set_status(ticket.id, "ready")
        raise
    finally:
        claims.release(beat.claim)
    return RunReport(
        ticket,
        source.name,
        branch,
        wt,
        nxt.finished,
        nxt.reason,
        nxt.waiting,
        [a.meta for a in store.all()],
        tuple(approved),
    )


def _status_after(nxt: engine.Next, opts: Options) -> TicketStatus:
    if nxt.finished:
        return _FINAL_STATUS[nxt.finished]
    # Stopped: ready to continue. Otherwise paused for an answer or a pane.
    stopped = opts.cancel.is_set() or nxt.reason == STOPPED_REASON
    return "ready" if stopped else "needs-input"


def _summaries(found: list[Artifact]) -> dict[tuple[str, int, int], str]:
    out = {}
    for a in found:
        text = a.body.split("## Summary", 1)[-1].strip()
        out[a.meta.key] = text[:2000]
    return out


def _epoch(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def agent_pauses(found: list[Artifact], now: float) -> dict[str, float]:
    """Agents waiting for a usage limit to reset: agent -> reset (epoch s).
    The limit belongs to the account, so it pauses every step of that agent."""
    out: dict[str, float] = {}
    for a in found:
        m = a.meta
        if m.outcome == "error" and m.retry_at and m.agent:
            at = _epoch(m.retry_at)
            if at > now:
                out[m.agent] = max(out.get(m.agent, 0.0), at)
    return out


def _agent_of(env, run) -> str | None:
    if run.kind not in ("agent", "fix"):
        return None
    return work_steps.step_vars(env, run)["agent"]


def _max_wait(opts: Options) -> float:
    if opts.max_limit_wait is not None:
        return opts.max_limit_wait
    return parse_duration(get_settings().work.checked().usage_limit_max_wait)


def _runnable(env, runs, found, opts: Options) -> tuple[list, float | None]:
    """The runs whose agent is not paused, and how long to wait when none is."""
    now = opts.clock()
    pauses = agent_pauses(found, now)
    ready = [r for r in runs if pauses.get(_agent_of(env, r) or "", 0.0) <= now]
    if ready:
        return ready, None
    return [], min(pauses[_agent_of(env, r)] for r in runs) - now


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M UTC")


def _wait_for_limit(
    wait: float, beat: work_local.Heartbeat, opts: Options
) -> engine.Next | None:
    """Sleep until a usage limit resets, keeping the claim alive; a reset
    past the cap stops the run for a human instead."""
    at = _iso(opts.clock() + wait)
    if wait > _max_wait(opts):
        return engine.Next(
            finished="needs-human",
            reason=f"usage limit resets at {at}, past the wait cap",
        )
    opts.progress(f"usage limit: waiting until {at}")
    with beat:
        _sleep(opts, wait)
    return None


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
    return None


def _headless_runs(nxt: engine.Next, model, opts: Options) -> list:
    paused = interactive_pending(nxt.runs, model.defaults, opts.headless)
    return [r for r in nxt.runs if r not in paused]


def _stamped(artifact: Artifact, marks: Marks, tree: str) -> Artifact:
    meta = artifact.meta.model_copy(
        update={
            "epoch": marks.epoch,
            "fingerprint": marks.prints.get(artifact.meta.step),
            "tree": tree,
        }
    )
    return artifact.model_copy(update={"meta": meta})


def _run_batch(
    env, store, beat: work_local.Heartbeat, runs, found, opts: Options, marks: Marks
) -> bool:
    """Run steps at once, commit their changes once, store one artifact each.
    True when `hive work stop --step` stopped one of them."""
    backoff = backoff_for(runs, found)
    if backoff:
        with beat:
            _sleep(opts, backoff)
        if opts.cancel.is_set():
            return False  # stopped while backing off: launch nothing
    stops = env.stops or CancelGroup(opts.cancel)
    # Every running step, so `hive work stop --step S` can check S.
    beat.renew(step=", ".join(r.path for r in runs))
    for run in runs:
        opts.progress(f"→ {run.path} (round {run.round}, attempt {run.attempt})")

    def one(run):
        # Each step has its own stop, set by the run's stop too.
        with stops.step(run.path) as cancel:
            result = work_steps.execute(replace(env, cancel=cancel), run)
        left = stops.running()
        if left:  # the claim names only the steps still running
            beat.renew(step=", ".join(left))
        return result

    with beat, ThreadPoolExecutor(max_workers=len(runs)) as pool:
        try:
            results = list(pool.map(one, runs))
        except BaseException:
            # Shell steps and agents lead their own sessions, so Ctrl+C never
            # reached them: end this run's now, or the pool would wait.
            env.detached.close()
            opts.cancel.set()
            raise
    # A step that finished is final, so its work gets a commit, even when a
    # stop cut its siblings short (their half-done work goes in with it, and
    # the message names them). A stop that finished nothing leaves the work
    # uncommitted for takeover.
    finished = [a for a, _ in results if a.meta.error_kind != STOPPED]
    stopped = [a.meta.step for a, _ in results if a.meta.error_kind == STOPPED]
    if finished:
        work_commits.commit_batch(env.worktree, finished, stopped)
    tree = work_restart.tree_stamp(env.worktree)
    results = [(_stamped(a, marks, tree), log) for a, log in results]
    for run, (artifact, log) in zip(runs, results):
        _store(store, artifact, log, opts)
        opts.progress(f"  {run.path}: {artifact.meta.outcome}")
        auth = artifact.meta.auth
        if auth and auth != "subscription":
            opts.progress(f"  warning: {run.path} was billed to an {auth}")
    return bool(stopped)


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
        artifact = _stamped(Artifact(meta=meta, body=APPROVED), marks, tree)
        _store(store, artifact, None, opts)
        opts.progress(f"  {run.path}: approved")
        approved.append(run.path)
    return bool(chosen)


def _loop(
    env, model, store, beat: work_local.Heartbeat, opts: Options, marks: Marks, approved
) -> engine.Next:
    while True:
        if opts.cancel.is_set():
            return engine.Next(reason=STOPPED_REASON)
        found = store.all()
        _refresh(env, model, found, store)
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
            return stop
        runs, wait = _runnable(env, _headless_runs(nxt, model, opts), found, opts)
        if runs:
            stop = _batch(env, model, store, beat, runs, found, opts, marks)
        else:
            stop = _wait_for_limit(wait or 0.0, beat, opts)
        if stop:
            return stop


def _batch(env, model, store, beat, runs, found, opts, marks) -> engine.Next | None:
    """Run one batch; a Next when a stop of one of its steps ends the run."""
    # Back off on errors that still count: a restart drops the rest.
    keys = {m.key for m in engine.current(model, [a.meta for a in found])}
    counted = [a for a in found if a.meta.key in keys]
    if _run_batch(env, store, beat, runs, counted, opts, marks):
        return engine.Next(reason=STOPPED_REASON)
    return None


def _store(store, artifact: Artifact, log: str | None, opts: Options) -> None:
    try:
        store.put(artifact, log=log)
    except FileExistsError:
        # Someone else wrote this (step, round, attempt) first. Artifacts are
        # final: keep theirs, and let the next advance() read it.
        opts.progress(f"  {artifact.meta.step}: already recorded, keeping that one")


def backoff_for(runs, found: list[Artifact]) -> float:
    """Back off before re-running a step whose last attempt was an error.
    Usage limits with a reset time wait for the reset instead (_runnable),
    so they do not count here."""
    counted = 0
    for run in runs:
        tries = sorted(
            (
                a.meta
                for a in found
                if (a.meta.step, a.meta.round) == (run.path, run.round)
            ),
            key=lambda m: m.attempt,
        )
        if tries and engine.counts_as_error(tries[-1]):
            counted = max(counted, sum(1 for m in tries if engine.counts_as_error(m)))
    if not counted:
        return 0.0
    return BACKOFF[min(counted - 1, len(BACKOFF) - 1)]


def summary(report: RunReport) -> dict[str, Any]:
    return {
        "ticket": report.ticket.ref,
        "workflow": report.workflow,
        "branch": report.branch,
        "finished": report.finished,
        "cost_usd": report.cost_usd,
    }
