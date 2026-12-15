"""`hive work watch <ticket>`: a ticket's run events as they happen.

Live from the session's control socket (`work_events.serve`) while a
runner publishes for the ticket. When none does (no control plane, a run
on another host, a chat's take), it reads the store, the ticket and its
claim every POLL_S and diffs the snapshots (`work.events.diff`). Events a
chat's `hive work done` pushes arrive either way.
"""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ..state import client
from ..work import events
from ..work.events import Snapshot, WorkEvent
from . import work_events, work_open, work_sources

POLL_S = 30.0  # the floor for reading the store and the ticket source
RECONNECT_S = 5.0
AUTO = object()
Take = Callable[[], tuple[str, Snapshot]]


@dataclass(frozen=True)
class Note:
    """How the watch gets its events now (for stderr)."""

    text: str


def _running(claim) -> frozenset[str]:
    from . import work_chat

    if claim is None or work_chat.is_chat(claim):
        return frozenset()
    return frozenset(s for s in claim.step.split(", ") if s)


def snapshot(ref: str, main_repo: Path) -> tuple[str, Snapshot]:
    """(canonical ref, what the ticket looks like now)."""
    local = ref.startswith("local:")
    run = work_open.open_run(ref, main_repo, store=local)
    ticket = run.ticket
    claim = run.claims.read()
    held = claim is not None and not run.claims.stale(claim)
    if run.store is not None:
        metas = tuple(a.meta for a in run.store.all())
    else:  # the store its runs use, read only: a run elsewhere shows too
        metas = tuple(work_sources.github_history(ticket, main_repo))
    snap = Snapshot(
        status=ticket.status,
        state=ticket.state or "",
        held=held,
        running=_running(claim) if held else frozenset(),
        metas=metas,
        workflow=ticket.workflow or _recorded(metas),
    )
    return ticket.ref, snap


def _recorded(metas: tuple) -> str:
    """The workflow the run started with: its latest artifact names it (a
    GitHub ticket does not store one)."""
    latest = max(metas, key=lambda m: m.created, default=None)
    return latest.workflow if latest is not None else ""


def ready_steps(ref: str, main_repo: Path, workflow: str = "") -> events.Ready:
    """Where the `mark_pr_ready` steps of `workflow` (the run's, recorded on
    its artifacts) run; with none, the ticket's or its label's workflow.
    Empty when the workflow won't load."""
    from . import work_run

    try:
        run = work_open.open_run(ref, main_repo, store=False)
        opts = work_run.Options(workflow=workflow or None)
        _, model = work_run.load_workflow(run.ticket, main_repo, opts, [])
        return events.pr_ready_steps(model)
    except Exception:  # noqa: BLE001 - only the PR-ready line needs it
        return frozenset()


def _feed(sock: Path, ticket: str, q: queue.Queue, cancel: threading.Event) -> None:
    """The control socket's `events` stream into `q`; `down` when it ends."""
    while not cancel.is_set():
        try:
            for msg in client.stream(sock, {"op": "events", "ticket": ticket}):
                q.put(msg)
                if cancel.is_set():
                    return
        except OSError:
            pass
        q.put({"type": "down"})
        cancel.wait(RECONNECT_S)


class _Watch:
    def __init__(
        self, ticket: str, base: Snapshot, take: Take, ready, poll_s, resolve=None
    ):
        self.ticket, self.base, self.take = ticket, base, take
        self.ready, self.poll_s = ready, poll_s
        # workflow name -> its PR-ready steps; None: `ready` is fixed (tests)
        self.resolve, self.ready_of = resolve, base.workflow
        self.live: bool | None = None  # unknown until the socket says
        self.seen: set[tuple[object, ...]] = set()
        self.next_poll = time.monotonic() + poll_s

    def fresh(self, found: list[WorkEvent]) -> list[WorkEvent]:
        """Drop step results already shown (pushed and polled ones match)."""
        out = []
        for ev in found:
            if ev.attempt and ev.key() in self.seen:
                continue
            self.seen.add(ev.key())
            out.append(ev)
        return out

    def rebase(self) -> None:
        _, self.base = self.take()
        self.next_poll = time.monotonic() + self.poll_s

    def _mode(self, live: bool, why: str = "") -> list[Note | WorkEvent]:
        if live == self.live:
            return []
        was, self.live = self.live, live
        if live:
            return [Note(f"{self.ticket}: live")]
        if was:
            self.rebase()  # what the runner pushed is in the new baseline
        every = f"{self.poll_s:g} s"
        return [Note(f"{self.ticket}: {why}checking every {every}")]

    def on_message(self, msg: dict) -> list[Note | WorkEvent]:
        kind = msg.get("type")
        if kind == "down":
            return self._mode(False, "no control plane: ")
        if kind == "status":
            return self._mode(bool(msg.get("publishing")))
        ev = WorkEvent.from_dict(msg) if kind == "event" else None
        if ev is None:
            return []
        out: list[Note | WorkEvent] = list(self.fresh([ev]))
        if ev.kind == "run_ended" and not self.live:
            self.rebase()  # a chat's done: the next poll must not repeat it
        return out

    def _follow_workflow(self, workflow: str) -> None:
        """The run's workflow showed up (its first artifact) or changed."""
        if self.resolve is not None and workflow and workflow != self.ready_of:
            self.ready, self.ready_of = self.resolve(workflow), workflow

    def poll(self) -> list[WorkEvent]:
        ticket, after = self.take()
        self._follow_workflow(after.workflow)
        found = events.diff(ticket, self.base, after, self.ready)
        self.base = after
        self.next_poll = time.monotonic() + self.poll_s
        return self.fresh(found)

    def timeout(self) -> float:
        return max(0.0, self.next_poll - time.monotonic())


def watch(
    ref: str,
    main_repo: Path,
    *,
    until_stop: bool = False,
    poll_s: float = POLL_S,
    sock: Path | None | object = AUTO,
    take: Take | None = None,
    ready: events.Ready | None = None,
    cancel: threading.Event | None = None,
) -> Iterator[WorkEvent | Note]:
    """Events of one ticket, and Notes when the way they come changes.
    `until_stop`: end after the first `run_ended` (at once when nothing
    holds the ticket now)."""
    take = take or (lambda: snapshot(ref, main_repo))
    cancel = cancel or threading.Event()
    ticket, base = take()
    if until_stop and not base.held:
        yield _not_running(ticket, base)
        return
    resolve = None
    if ready is None:

        def resolve(workflow: str) -> events.Ready:
            return ready_steps(ticket, main_repo, workflow)

        ready = resolve(base.workflow)
    state = _Watch(ticket, base, take, ready, poll_s, resolve)
    q = _start_feed(
        work_events.control_sock() if sock is AUTO else sock, ticket, cancel
    )
    try:
        yield from _loop(state, q, cancel, until_stop)
    finally:
        cancel.set()


def _loop(
    state: _Watch, q: queue.Queue, cancel: threading.Event, until_stop: bool
) -> Iterator[WorkEvent | Note]:
    while not cancel.is_set():
        for item in _step(state, q):
            yield item
            if until_stop and _is_run_end(item):
                return


def _not_running(ticket: str, base: Snapshot) -> WorkEvent:
    return WorkEvent(
        ticket,
        "run_ended",
        workflow=base.workflow,
        state=base.state,
        status=base.status,
        text="not running",
    )


def _is_run_end(item: object) -> bool:
    return isinstance(item, WorkEvent) and item.kind == "run_ended"


def _start_feed(where: object, ticket: str, cancel: threading.Event) -> queue.Queue:
    """Queue of socket messages; a "down" message when there is no socket."""
    q: queue.Queue = queue.Queue()
    if isinstance(where, Path):
        threading.Thread(
            target=_feed,
            args=(where, ticket, q, cancel),
            daemon=True,
            name="hive-work-watch",
        ).start()
    else:
        q.put({"type": "down"})
    return q


def _step(state: _Watch, q: queue.Queue) -> list[Note | WorkEvent]:
    """One wait: a message from the socket, or a poll when it is due."""
    try:
        msg = q.get(timeout=state.timeout())
    except queue.Empty:
        msg = None
    if msg is not None:
        return state.on_message(msg)
    if state.live:  # a runner publishes: no reads meanwhile
        state.next_poll = time.monotonic() + state.poll_s
        return []
    return list(state.poll()) if state.timeout() <= 0 else []
