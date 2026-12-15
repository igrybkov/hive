"""Run events on the session's control socket: the hub, the runner's
publisher, and the observer that turns a run's writes into events.

The control plane (`hive status`) owns `HUB`. Runners publish to it with
the `work.publish` op; `hive work watch` and the status board subscribe
with the `events` op (`serve`), which takes the connection over and
streams. Runs are short-lived, so the hub is the long-lived broker.

A runner observes its adapters (`RunEvents.observe`): what it stores,
the steps its claim names, the status it writes. The publisher sends from
one daemon thread through a bounded queue; it never blocks a step and
never raises into the run. No control socket means no publisher.
"""

from __future__ import annotations

import json
import os
import queue
import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .. import mux as muxes
from ..core import paths
from ..core.errors import HiveError
from ..state import client
from ..state.server import PING_AFTER_S, Connection
from ..work import events
from ..work.events import WorkEvent
from . import registry

PRESENCE = ("hello", "bye")
PER_TICKET = 200
MAX_TICKETS = 64
MAX_EVENT_BYTES = 16 * 1024
QUEUE_MAX = 1000
SEND_TIMEOUT = 0.5
PING_S = PING_AFTER_S  # tests shorten it


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _valid(event: object) -> dict | None:
    """The event when the hub may keep it; None otherwise."""
    if not isinstance(event, dict) or not isinstance(event.get("ticket"), str):
        return None
    pid = event.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None
    if event.get("kind") not in (*events.KINDS, *PRESENCE):
        return None
    try:
        size = len(json.dumps(event))
    except TypeError, ValueError:
        return None
    return event if size <= MAX_EVENT_BYTES else None


class Hub:
    """Recent events per ticket, who publishes for which ticket, and the
    subscribers to fan events out to. Thread-safe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._events: OrderedDict[str, deque[dict]] = OrderedDict()
            self._pids: dict[str, set[int]] = {}
            self._subs: list[tuple[str | None, queue.Queue]] = []
            self._seq = 0

    def publish(self, event: dict) -> bool:
        """Keep and fan out one event; `hello`/`bye` mark presence only."""
        data = _valid(event)
        if data is None:
            return False
        key = data["ticket"].casefold()
        if data["kind"] in PRESENCE:
            self._presence(key, data["kind"], data["pid"])
            return True
        parsed = WorkEvent.from_dict(data)
        if parsed is None:
            return False
        with self._lock:
            self._seq += 1
            msg = {"type": "event", **parsed.to_dict(), "seq": self._seq}
            self._keep(key, msg)
            targets = self._targets(key)
        for q in targets:
            _offer(q, msg)
        return True

    def _keep(self, key: str, msg: dict) -> None:
        kept = self._events.get(key)
        if kept is None:
            kept = self._events[key] = deque(maxlen=PER_TICKET)
            while len(self._events) > MAX_TICKETS:
                self._events.popitem(last=False)
        else:
            self._events.move_to_end(key)
        kept.append(msg)

    def _targets(self, key: str) -> list[queue.Queue]:
        return [q for t, q in self._subs if t is None or t == key]

    def _presence(self, key: str, kind: str, pid: int) -> None:
        with self._lock:
            pids = self._pids.setdefault(key, set())
            if kind == "hello":
                pids.add(pid)
            else:
                pids.discard(pid)
            targets = self._targets(key)
        for q in targets:
            _offer(q, {"type": "status", "ticket": key})

    def publishing(self, ticket: str | None) -> bool:
        """A live runner publishes for `ticket` (any ticket for None);
        dead pids are dropped on the way."""
        with self._lock:
            keys = [ticket.casefold()] if ticket else list(self._pids)
            found = False
            for key in keys:
                pids = self._pids.get(key, set())
                pids.difference_update({p for p in pids if not _alive(p)})
                found = found or bool(pids)
            return found

    def live(self) -> list[str]:
        with self._lock:
            keys = list(self._pids)
        return [k for k in keys if self.publishing(k)]

    def recent(self, ticket: str | None, since: int) -> list[dict]:
        with self._lock:
            if ticket:
                kept = list(self._events.get(ticket.casefold(), ()))
            else:
                kept = sorted(
                    (m for d in self._events.values() for m in d),
                    key=lambda m: m["seq"],
                )
            return [m for m in kept if m["seq"] > since]

    def last(self) -> int:
        with self._lock:
            return self._seq

    def subscribe(self, ticket: str | None) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        with self._lock:
            self._subs.append((ticket.casefold() if ticket else None, q))
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs = [(t, s) for t, s in self._subs if s is not q]

    def wake_all(self) -> None:
        """End every stream (the control plane is closing)."""
        with self._lock:
            subs = [q for _, q in self._subs]
        for q in subs:
            _offer(q, None)


def _offer(q: queue.Queue, item: dict | None) -> None:
    try:
        q.put_nowait(item)
    except queue.Full:
        if item is None:  # the end must get through: make room for it
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            q.put_nowait(None)


HUB = Hub()


@registry.op("work.publish")
def publish(event: dict) -> bool:
    """Keep one run event and send it to the ticket's watchers."""
    return HUB.publish(event)


@dataclass(frozen=True)
class Recent:
    events: list[dict]
    publishing: list[str]  # tickets a live runner publishes for
    last: int  # the newest event's seq: pass it as `since` next time


@registry.op("work.events")
def recent(ticket: str | None = None, since: int = 0) -> Recent:
    """Events the hub keeps (newer than `since`) and who publishes now."""
    return Recent(HUB.recent(ticket, since), HUB.live(), HUB.last())


def serve(msg: dict, conn: Connection, hub: Hub | None = None) -> None:
    """The control socket's `events` op: a `status` line first, then each
    event of the ticket (every ticket for a null one), a ping every PING_S,
    and `status` again when its publishing changes. Ends when the server
    closes or the client goes."""
    hub = hub or HUB
    ticket = msg.get("ticket")
    if ticket is not None and not isinstance(ticket, str):
        conn.send({"type": "error", "message": "ticket must be a string"})
        return
    q = hub.subscribe(ticket)
    try:
        last = hub.publishing(ticket)
        conn.send({"type": "status", "ticket": ticket, "publishing": last})
        while True:
            try:
                item = q.get(timeout=PING_S)
            except queue.Empty:
                conn.send({"type": "ping"})
                item = {"type": "status"}
            if item is None:
                return
            if item.get("type") != "status":
                conn.send(item)
                continue
            now = hub.publishing(ticket)
            if now != last:
                last = now
                conn.send({"type": "status", "ticket": ticket, "publishing": now})
    finally:
        hub.unsubscribe(q)


def control_sock(env: Mapping[str, str] | None = None) -> Path | None:
    """Where this process publishes: HIVE_TAKE_EVENTS (a step pane, whose
    clean environment has no session name), else the control socket of
    the multiplexer session it runs in, else nowhere."""
    env = os.environ if env is None else env
    if take := env.get("HIVE_TAKE_EVENTS"):
        return Path(take)
    try:
        mux = muxes.get_mux()
        session = mux.own_session() if mux is not None else None
    except HiveError:
        return None
    return paths.control_sock(session) if session else None


class Publisher:
    """A runner's side: events go out one at a time from a daemon thread."""

    def __init__(
        self,
        sock: Path,
        ticket: str,
        *,
        send: Callable[..., Any] = client.send,
        pid: int | None = None,
    ):
        self.sock, self.ticket = sock, ticket
        self.pid = os.getpid() if pid is None else pid
        self._send = send
        self._q: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="hive-work-events"
        )
        self._put({"kind": "hello", "ticket": ticket})
        self._thread.start()

    def emit(self, event: WorkEvent) -> None:
        """Queue one event; dropped when the queue is full. Never raises."""
        try:
            self._put(event.to_dict())
        except Exception:  # noqa: BLE001 - events never fail a run
            pass

    def _put(self, data: dict) -> None:
        try:
            self._q.put_nowait({**data, "pid": self.pid})
        except queue.Full:
            pass

    def _loop(self) -> None:
        while (item := self._q.get()) is not None:
            msg = {"op": "call", "name": "work.publish", "args": {"event": item}}
            try:
                self._send(self.sock, msg, timeout=SEND_TIMEOUT)
            except Exception:  # noqa: BLE001 - a lost event is fine
                pass

    def close(self, timeout: float = 1.0) -> None:
        """Say bye, then stop the thread (waits at most `timeout`)."""
        for item in ({"kind": "bye", "ticket": self.ticket, "pid": self.pid}, None):
            try:
                self._q.put_nowait(item)
            except queue.Full:
                _offer(self._q, None)
                break
        self._thread.join(timeout)


# ---------------------------------------------------------------------------
# A run's observer
# ---------------------------------------------------------------------------


class _Wrapped:
    def __init__(self, inner: Any, ev: RunEvents):
        self._inner, self._ev = inner, ev

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _Store(_Wrapped):
    def all(self, *args: Any, **kw: Any) -> Any:
        found = self._inner.all(*args, **kw)
        self._ev.read(found)  # the run reads its records: where it is now
        return found

    def put(self, artifact: Any, log: str | None = None) -> str:
        path = self._inner.put(artifact, log=log)
        self._ev.stored(artifact.meta)
        return path


class _Claims(_Wrapped):
    def renew(self, claim: Any, ttl: float, **changes: str | None) -> Any:
        renewed = self._inner.renew(claim, ttl, **changes)
        if "step" in changes:
            self._ev.running(changes["step"] or "")
        return renewed


class _Tickets(_Wrapped):
    def set_status(self, ticket_id: str, status: str, **kw: Any) -> None:
        self._inner.set_status(ticket_id, status, **kw)
        self._ev.status = status

    def set_state(self, ticket_id: str, state: str, **kw: Any) -> None:
        self._inner.set_state(ticket_id, state, **kw)
        self._ev.state, self._ev.status = state, kw.get("marker")


class RunEvents:
    """Turns one run's writes into events. `publisher` (tests) or
    `make(ticket)` (started once the ticket's canonical ref is known)."""

    def __init__(self, publisher: Any = None, *, make: Callable | None = None):
        self._pub, self._make = publisher, make
        self.ticket = self.workflow = self.state = ""
        self.visit = 0  # the state's visit: claim steps are pipeline paths
        self.status: str | None = None
        self.ready: events.Ready = frozenset()
        self._running: frozenset[str] = frozenset()
        self._lock = threading.Lock()
        self.observed = False

    def _emit(self, event: WorkEvent) -> None:
        try:
            self._pub.emit(event)
        except Exception:  # noqa: BLE001 - events never fail a run
            pass

    def observe(self, sources: Any) -> Any:
        """The run's adapters, observed; unchanged with nowhere to publish."""
        if self._pub is None and self._make is None:
            return sources
        self.ticket = sources.ticket.ref
        if self._pub is None:
            try:
                self._pub = self._make(self.ticket)  # type: ignore[misc]
            except Exception:  # noqa: BLE001
                return sources
        self.observed = True
        factory = sources.store

        def store(*args: Any, **kw: Any) -> Any:
            inner, run_dir = factory(*args, **kw)
            return _Store(inner, self), run_dir

        return replace(
            sources,
            store=store,
            claims=_Claims(sources.claims, self),
            tickets=_Tickets(sources.tickets, self),
        )

    def bind(self, workflow: str, model: Any) -> None:
        self.workflow = workflow
        try:
            self.ready = events.pr_ready_steps(model)
        except Exception:  # noqa: BLE001
            self.ready = frozenset()

    def stored(self, meta: Any) -> None:
        if not self.observed:
            return
        self._moved(meta)
        for event in events.from_artifact(self.ticket, meta, self.ready):
            self._emit(event)

    def _moved(self, meta: Any) -> None:
        move = getattr(meta, "state_move", None)
        if meta.kind == "state" and move is not None:
            self.state, self.visit = move.to, move.visit

    def read(self, found: Any) -> None:
        """The latest state record the run read: a run that goes on in a
        visit writes no new one."""
        if not self.observed:
            return
        records = [a.meta for a in found if a.meta.kind == "state"]
        if records:
            self._moved(max(records, key=lambda m: m.attempt))

    def running(self, step: str) -> None:
        if not self.observed:
            return
        now = frozenset(s for s in step.split(", ") if s)
        with self._lock:
            before, self._running = self._running, now
        for event in events.started(
            self.ticket, self.workflow, self.state, before, now, self.visit
        ):
            self._emit(event)

    def _send(self, kind: str, **kw: Any) -> None:
        if self.observed:
            kw.setdefault("workflow", self.workflow)
            kw.setdefault("state", self.state)
            kw["text"] = events._cut(kw.get("text", ""))
            self._emit(WorkEvent(self.ticket, kind, **kw))

    def halted(self, nxt: Any) -> None:
        """The engine stopped the run because a loop ran out."""
        if path := getattr(nxt, "exhausted", ""):
            why = nxt.reason.removeprefix(f"{path}: ")
            self._send("exhausted", step=path, text=why)

    def ended(self, report: Any) -> Any:
        """`run_ended` with the status this run left; returns the report."""
        state = report.state or self.state
        status = self.status or report.finished or state or "ready"
        self._send(
            "run_ended",
            workflow=report.workflow,
            state=state or "",
            status=status,
            text=report.reason,
        )
        return report

    def crashed(self, exc: BaseException) -> None:
        self._send("run_ended", status="error", text=str(exc) or type(exc).__name__)

    def close(self) -> None:
        if self._pub is not None and hasattr(self._pub, "close"):
            try:
                self._pub.close()
            except Exception:  # noqa: BLE001
                pass


NO_EVENTS = RunEvents()


@contextmanager
def for_run(opts: Any) -> Iterator[Any]:
    """The run's options with an observer when there is somewhere to
    publish; a crash after the ticket opened ends with `run_ended` error."""
    ev, owned = opts.events, False
    if ev is NO_EVENTS and (sock := control_sock()) is not None:
        ev, owned = RunEvents(make=lambda ticket: Publisher(sock, ticket)), True
        opts = replace(opts, events=ev)
    try:
        yield opts
    except BaseException as exc:
        ev.crashed(exc)
        raise
    finally:
        if owned:
            ev.close()


def after_chat(ticket: str, meta: Any, state: str, step: str) -> None:
    """A chat's `hive work done`: its step's events and `run_ended`, sent
    at once (no thread: the command ends right after)."""
    sock = control_sock()
    if sock is None:
        return
    found = events.from_artifact(ticket, meta, frozenset())
    end = WorkEvent(
        ticket,
        "run_ended",
        workflow=meta.workflow,
        state=state or "",
        status="ready",
        text=f"{step} recorded by the chat",
    )
    for event in [*found, end]:
        msg = {
            "op": "call",
            "name": "work.publish",
            "args": {"event": {**event.to_dict(), "pid": os.getpid()}},
        }
        if client.send(sock, msg, timeout=SEND_TIMEOUT) is None:
            return
