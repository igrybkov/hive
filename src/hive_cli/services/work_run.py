"""Drive one ticket through its workflow: `hive work <ticket> --headless`.

The loop: read the artifacts, ask `engine.advance` what to run, run it,
store one artifact per step, repeat. Nothing else holds state, so a run that
stops (crash, Ctrl+C, reboot) continues from its artifacts next time.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import git
from ..agents import runners as agent_runners
from ..agents.runner import AgentEvent, AgentRunner
from ..config import get_settings
from ..core.errors import HiveError
from ..git import worktree_paths
from ..work import engine, lookup, render
from ..work import validate as wf_validate
from ..work.artifacts import Artifact, ArtifactMeta
from ..work.models import AgentStep, Workflow
from ..work.ports import Ticket, TicketStatus
from . import work_local, work_steps, worktrees

CLAIM_TTL = 15 * 60
_FINAL_STATUS: dict[str, TicketStatus] = {
    "done": "done",
    "failed": "failed",
    "needs-human": "needs-human",
}
BACKOFF = (30.0, 120.0, 300.0)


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

    @property
    def cost_usd(self) -> float:
        return sum(m.cost_usd or 0.0 for m in self.artifacts)


@dataclass
class Options:
    workflow: str | None = None
    headless: bool = True
    error_retries: int = 3
    runners: Mapping[str, AgentRunner] | None = None  # tests pass fakes
    launch: work_steps.Launch | None = None
    sleep: Callable[[float], None] = time.sleep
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


def _load_workflow(ticket: Ticket, main_repo: Path, opts: Options):
    by_label = get_settings().work.checked().workflow_by_label
    choice = lookup.choose(opts.workflow, ticket.labels, by_label)
    source = lookup.find(choice.name, main_repo)
    if source is None:
        raise HiveError(f'no workflow named "{choice.name}" ({choice.reason})')
    loaded = wf_validate.load_workflow(source, repo_root=main_repo)
    if not loaded.ok:
        details = "\n".join(i.format() for i in loaded.issues)
        raise HiveError(f"workflow {source.file} is invalid:\n{details}")
    assert loaded.model is not None  # ok implies a model
    return source, loaded.model


def _step_agents(model: Workflow) -> dict[str, str]:
    out: dict[str, str] = {}
    default = model.defaults.agent or "claude"

    def walk(steps, prefix):
        for step in steps:
            path = f"{prefix}{step.name}"
            if isinstance(step, AgentStep):
                out[path] = step.agent or default
            for key in ("steps", "parallel"):
                walk(getattr(step, key, None) or [], f"{path}/")

    walk(model.steps, "")
    return out


def _refresh(env: work_steps.StepEnv, found: list[Artifact], store) -> None:
    """Template `artifacts` and resumable sessions, from the store."""
    latest: dict[str, Artifact] = {}
    for item in sorted(found, key=lambda a: (a.meta.round, a.meta.attempt)):
        latest[item.meta.step] = item
        if item.meta.session_id:
            env.sessions[item.meta.step] = item.meta.session_id
    env.artifacts_ctx = {
        path.rsplit("/", 1)[-1]: {
            "meta": a.meta.model_dump(by_alias=True),
            "body": a.body,
            "path": str(store.path_of(path, a.meta.round, a.meta.attempt)),
        }
        for path, a in latest.items()
    }


def _interactive_pending(runs, defaults, headless: bool) -> list[str]:
    """Interactive steps need a pane (phase 3); `--headless` runs them
    headless instead of pausing."""
    if headless:
        return []
    return [
        r.path
        for r in runs
        if (getattr(r.step, "mode", None) or defaults.mode) == "interactive"
    ]


def run(ref: str, main_repo: Path, opts: Options) -> RunReport:
    """Start or continue a local ticket's run until it finishes or pauses."""
    root, tickets = local_sources(main_repo)
    ticket = tickets.get(parse_local_ref(ref))
    source, model = _load_workflow(ticket, main_repo, opts)
    branch = branch_for(ticket)
    wt = _worktree(branch, main_repo, opts.progress)
    agents = set(_step_agents(model).values())
    if not opts.runners:  # fakes in tests need no binaries
        for line in work_steps.startup_checks(agents, os.environ):
            opts.progress(f"warning: {line}")
    run_dir = root / "runs" / ticket.id
    store = work_local.LocalStore(run_dir)
    claims = work_local.LocalClaims(run_dir)
    run_id = uuid.uuid4().hex[:8]
    claim = claims.acquire(work_local.owner_id(run_id), "start", CLAIM_TTL)
    beat = Heartbeat(claims, claim)
    tickets.set_status(ticket.id, "in-progress")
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
    )
    try:
        nxt = _loop(env, model, store, beat, opts)
    except BaseException:
        # Stopped (Ctrl+C, crash): the artifacts hold the progress, so the
        # ticket is ready to continue.
        tickets.set_status(ticket.id, "ready")
        raise
    finally:
        claims.release(beat.claim)
    status: TicketStatus = _FINAL_STATUS.get(nxt.finished or "", "needs-input")
    tickets.set_status(ticket.id, status)
    return RunReport(
        ticket,
        source.name,
        branch,
        wt,
        nxt.finished,
        nxt.reason,
        nxt.waiting,
        [a.meta for a in store.all()],
    )


class Heartbeat:
    """Keeps the claim alive while steps run (a step can outlast the TTL),
    and records each agent's session id in it as soon as it is known."""

    def __init__(self, claims: work_local.LocalClaims, claim, ttl: float = CLAIM_TTL):
        self.claims = claims
        self.claim = claim
        self.ttl = ttl
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def renew(self, **changes: str | None) -> None:
        with self._lock:
            self.claim = self.claims.renew(self.claim, self.ttl, **changes)

    def on_event(self, step: str, event: AgentEvent) -> None:
        if event.kind == "session" and event.session_id:
            self.renew(session_id=event.session_id)

    def _beat(self) -> None:
        while not self._stop.wait(self.ttl / 3):
            try:
                self.renew()
            except HiveError:
                return  # taken over: the next renew() between steps raises

    def __enter__(self) -> Heartbeat:
        self._stop.clear()
        self._thread = threading.Thread(target=self._beat, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join()


def _summaries(found: list[Artifact]) -> dict[tuple[str, int, int], str]:
    out = {}
    for a in found:
        text = a.body.split("## Summary", 1)[-1].strip()
        out[a.meta.key] = text[:2000]
    return out


def _loop(env, model, store, beat: Heartbeat, opts: Options) -> engine.Next:
    while True:
        found = store.all()
        _refresh(env, found, store)
        nxt = engine.advance(
            model,
            [a.meta for a in found],
            summaries=_summaries(found),
            error_retries=opts.error_retries,
        )
        if nxt.finished or not nxt.runs:
            return nxt
        paused = _interactive_pending(nxt.runs, model.defaults, opts.headless)
        if paused:
            return engine.Next(
                waiting=tuple(paused),
                reason="interactive steps need a pane; rerun with --headless",
            )
        _wait_after_errors(nxt.runs, opts)
        beat.renew(step=nxt.runs[0].path)
        for run in nxt.runs:
            opts.progress(f"→ {run.path} (round {run.round}, attempt {run.attempt})")
        with beat, ThreadPoolExecutor(max_workers=len(nxt.runs)) as pool:
            results = list(pool.map(lambda r: work_steps.execute(env, r), nxt.runs))
        for run, (artifact, log) in zip(nxt.runs, results):
            _store(store, artifact, log, opts)
            opts.progress(f"  {run.path}: {artifact.meta.outcome}")


def _store(store, artifact: Artifact, log: str | None, opts: Options) -> None:
    try:
        store.put(artifact, log=log)
    except FileExistsError:
        # Someone else wrote this (step, round, attempt) first. Artifacts are
        # final: keep theirs, and let the next advance() read it.
        opts.progress(f"  {artifact.meta.step}: already recorded, keeping that one")


def _wait_after_errors(runs, opts: Options) -> None:
    """Back off before re-running a step whose last attempt was an error."""
    retries = [r.attempt - 1 for r in runs if r.attempt > 1]
    if retries:
        opts.sleep(BACKOFF[min(max(retries) - 1, len(BACKOFF) - 1)])


def summary(report: RunReport) -> dict[str, Any]:
    return {
        "ticket": report.ticket.ref,
        "workflow": report.workflow,
        "branch": report.branch,
        "finished": report.finished,
        "cost_usd": report.cost_usd,
    }
