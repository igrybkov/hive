"""The panes of a ticket's tab, besides the coordinator.

- The interactive step's pane (`step_pane_argv`): Claude on the step's
  prompt, in a clean environment that names the take, so a plain `hive
  work done` there finishes the take (`work_chat.finish`). Its take's
  claim records the pane's session (`pane_marks`), so `hive work resume`
  reopens it on that session (`resume_pane_argv`).
- Viewer panes (`Viewers`): an in-tab run serves its agents' events on a
  small socket (`FollowServer`, op `follow`), and each agent step gets an
  unfocused pane running `hive work follow <ref> --step <path>`, which
  prints them as readable lines.

The follow socket belongs to one in-tab `hive work` process. It is not a
session control socket, so its op is not in `services/registry.OPS`.
"""

from __future__ import annotations

import hashlib
import queue
import threading
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from ..agents import runners as agent_runners
from ..agents.runner import AgentEvent, StepRequest, clean_env
from ..core import paths
from ..core.errors import HiveError
from ..state import client
from ..state.server import PING_AFTER_S, Connection, JsonLineServer
from . import work_checks, work_events, work_local

KEEP = 200  # messages kept per step for a viewer that connects late
PANE_AGENT = "claude"  # `take` renders for Claude; `finish` records claude
PANE_NOTE = (
    "\n\nThis step runs in a pane of the ticket's tab, with the user present: "
    "ask the user directly in this chat, never with `hive work ask`. Finish with "
    "`hive work done` as the rules say; hive adds the ticket and the take. "
    "The pane stays open after it.\n"
)


# Claim.extra keys of a tab pane's take: what `hive work resume` reopens.
PANE_SESSION = "pane_session"  # the pane's Claude session
MUX_SESSION = "mux_session"  # the multiplexer session the pane opened in
BOOT = "boot"  # `boot_mark()` when it opened


def boot_mark() -> str | None:
    """When this host booted, as `ps` prints a start time: pid 1's (launchd,
    init). A pane take stamped with another mark is from before a reboot.
    None when `ps` cannot tell."""
    return work_local.process_started(1)


def pane_marks(session: str, mux_session: str, boot: str) -> dict[str, str]:
    return {PANE_SESSION: session, MUX_SESSION: mux_session, BOOT: boot}


def pane_env(
    ticket: str, take_id: str, session: str, parent_env: Mapping[str, str]
) -> dict[str, str]:
    """The allowlisted environment (no login grants, no step names) plus
    the take's names."""
    runner = agent_runners.RUNNERS[PANE_AGENT]
    extra = {
        "HIVE_TAKE_TICKET": ticket,
        "HIVE_TAKE_ID": take_id,
        "HIVE_TAKE_SESSION": session,
    }
    # Where the pane's `hive work done` tells the session (run events).
    if (events := work_events.control_sock(parent_env)) is not None:
        extra["HIVE_TAKE_EVENTS"] = str(events)
    parent = {k: v for k, v in parent_env.items() if not k.startswith("HIVE_WORK_")}
    deny = work_checks.secret_env()
    env = runner.filter_env(clean_env(parent, runner.env_allow, extra, deny=deny))
    env.setdefault("TERM", "xterm-256color")
    return env


def _env_argv(env: Mapping[str, str], argv: list[str]) -> list[str]:
    pairs = [f"{k}={v}" for k, v in sorted(env.items())]
    return ["/usr/bin/env", "-i", *pairs, *argv]


def step_pane_argv(
    taken: Any, parent_env: Mapping[str, str], session: str
) -> list[str]:
    """`/usr/bin/env -i K=V… claude …`: `pane_env`, then Claude on the
    step's prompt in a new session, `session`."""
    runner = agent_runners.RUNNERS[PANE_AGENT]
    env = pane_env(taken.ticket, taken.take_id, session, parent_env)
    req = StepRequest(taken.worktree, taken.prompt + PANE_NOTE, session_id=session)
    return _env_argv(env, runner.interactive_argv(req))


def resume_pane_argv(
    ticket: str,
    take_id: str,
    session: str,
    worktree: Path,
    parent_env: Mapping[str, str],
) -> list[str]:
    """The same pane on its saved session: the same env and flags, `claude
    --resume <session>`, no message (the user drives the chat)."""
    runner = agent_runners.RUNNERS[PANE_AGENT]
    env = pane_env(ticket, take_id, session, parent_env)
    req = StepRequest(worktree, "")
    return _env_argv(env, runner.resume_argv(req, session, None, headless=False))


def follow_sock(main_repo: Path, ref: str) -> Path:
    digest = hashlib.sha1(f"{main_repo}\n{ref}".encode()).hexdigest()[:12]
    return paths.hive_runtime_dir() / "work" / f"tab-{digest}.sock"


def event_message(step: str, event: AgentEvent) -> dict | None:
    """One agent event as a follow message; None for events with nothing
    to show."""
    if event.kind == "other":
        return None
    return {
        "type": "event",
        "step": step,
        "kind": event.kind,
        "text": event.text or (event.session_id or ""),
        "failed": event.failed,
        "cost_usd": event.cost_usd,
    }


class FollowServer(JsonLineServer):
    """Serves one in-tab run's agent events. Op `follow` {step}: the step's
    kept messages, then its live ones, a ping every PING_AFTER_S, and EOF
    when the run ends (`close`). `publish` may be called from any thread."""

    _THREAD_NAME = "hive-work-follow"

    def __init__(self, sock_path: Path):
        super().__init__(sock_path)
        self._kept: dict[str, deque[dict]] = {}
        self._queues: dict[str, list[queue.Queue]] = {}

    def greeting(self) -> dict:
        return {"type": "hello", "serves": "follow"}

    def publish(self, step: str, msg: dict) -> None:
        with self._lock:
            self._kept.setdefault(step, deque(maxlen=KEEP)).append(msg)
            for q in self._queues.get(step, ()):
                q.put(msg)

    def handle(self, msg: dict, conn: Connection) -> dict | None:
        op = msg.get("op")
        if op == "follow" and isinstance(msg.get("step"), str):
            self._follow(msg["step"], conn)
            return None
        if op == "ping":
            return {"type": "pong"}
        return {"type": "error", "message": f"unknown op: {op}"}

    def _add(self, step: str) -> tuple[queue.Queue, list[dict]] | None:
        with self._lock:
            if self._closed:
                return None
            q: queue.Queue = queue.Queue()
            self._queues.setdefault(step, []).append(q)
            return q, list(self._kept.get(step, ()))

    def _follow(self, step: str, conn: Connection) -> None:
        added = self._add(step)
        if added is None:
            return
        q, kept = added
        try:
            for item in kept:
                conn.send(item)
            while True:
                try:
                    item = q.get(timeout=PING_AFTER_S)
                except queue.Empty:
                    conn.send({"type": "ping"})
                    continue
                if item is None:  # the run ended
                    return
                conn.send(item)
        finally:
            with self._lock:
                self._queues.get(step, []).remove(q)

    def _after_close(self) -> None:
        with self._lock:
            for qs in self._queues.values():
                for q in qs:
                    q.put(None)


class Viewers:
    """A context manager around an in-tab run: serves its events and opens
    one viewer pane per agent step path, on the step's first event."""

    def __init__(
        self,
        ref: str,
        main_repo: Path,
        mux: Any,
        tab_id: str | None,
        *,
        cwd: Path,
        hive: str,
        progress: Callable[[str], None] = lambda line: None,
    ):
        self.ref, self.main_repo, self.mux, self.tab_id = ref, main_repo, mux, tab_id
        self.cwd, self.hive, self.progress = cwd, hive, progress
        self.server: FollowServer | None = None
        self._lock = threading.Lock()
        self._opened: set[str] = set()
        self._failed = False

    def __enter__(self) -> Viewers:
        if self.tab_id is None:
            self.progress("warning: this pane's tab was not found: no step panes")
            return self
        path = follow_sock(self.main_repo, self.ref)
        if client.get_state(path) is not None:  # never unlink a live socket
            self.progress(
                f"warning: another run of {self.ref} serves this tab's step "
                "panes: none for this run"
            )
            return self
        self.server = FollowServer(path)
        self.server.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.server is not None:
            self.server.close()

    def tee(
        self, inner: Callable[[str, AgentEvent], None]
    ) -> Callable[[str, AgentEvent], None]:
        def both(step: str, event: AgentEvent) -> None:
            self.on_event(step, event)
            inner(step, event)

        return both

    def on_event(self, step: str, event: AgentEvent) -> None:
        """Runs on the agents' threads: never raises into the runner."""
        if self.server is None:
            return
        try:
            msg = event_message(step, event)
            if msg is None:
                return
            self.server.publish(step, msg)
            with self._lock:
                first = step not in self._opened
                self._opened.add(step)
            if first:  # outside the lock: a pane takes a multiplexer call
                self._open(step)
        except Exception as exc:  # a viewer must never end a step
            if not self._failed:
                self._failed = True
                self.progress(f"warning: step panes: {exc}")

    def _open(self, step: str) -> None:
        """Close the exited viewers of earlier runs, then open this step's."""
        for pane in self.mux.list_panes():
            if pane.tab_id == self.tab_id and pane.title == step and pane.exited:
                self.mux.close_pane(pane.id)
        self.mux.new_pane(
            [self.hive, "work", "follow", self.ref, "--step", step],
            cwd=str(self.cwd),
            tab_id=self.tab_id,
            name=step,
            focus=False,
            direction="auto",
        )


def follow(main_repo: Path, ref: str, step: str) -> Iterator[dict]:
    """The step's events from the in-tab run of `ref`, until it ends."""
    path = follow_sock(main_repo, ref)
    started = False
    try:
        for msg in client.stream(path, {"op": "follow", "step": step}):
            started = True
            yield msg
    except OSError as exc:
        if started:  # the run went away mid-stream: it ended
            return
        raise HiveError(
            f"no run of {ref} serves this tab now",
            hint=f"continue the ticket with `hive work {ref}`",
        ) from exc
