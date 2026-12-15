"""A run's stop socket: `hive work stop --step S` asks the runner to end
one step of a batch while its siblings run on. A signal cannot say which
step, so the runner serves this socket for as long as it runs.

`who` answers which ticket the run serves and its pid. The socket lives in
the user's private runtime folder, so its answer proves a hive runner of
this user holds the run: `hive work stop` asks it before it signals the
pid a GitHub claim (an issue comment, data) names."""

from __future__ import annotations

import os
import re
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..core import paths
from ..core.cancel import CancelGroup
from ..state import client
from ..state.server import Connection, JsonLineServer

STOP_TIMEOUT = 2.0
_RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def sock_path(run_id: str) -> Path:
    return paths.hive_runtime_dir() / "work" / f"{run_id}.sock"


def _trusted(run_id: str) -> Path | None:
    """The socket of run `run_id` when a reply from it can be trusted: the
    id is one plain name (a claim is data, and `../x` or `/x` would leave
    the folder), and the folder and every parent up to the runtime root
    belong to this user with no access for others. None otherwise."""
    if not _RUN_ID.fullmatch(run_id):
        return None
    path = sock_path(run_id)
    root = paths.runtime_dir()
    for folder in (path.parent, path.parent.parent, root):
        try:
            info = folder.lstat()
        except OSError:
            return None
        private = not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        if folder == root:
            private = not info.st_mode & 0o077
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or not private:
            return None
    return path


class StopServer(JsonLineServer):
    _THREAD_NAME = "hive-work-stops"

    def __init__(self, path: Path, group: CancelGroup, ticket: str = ""):
        super().__init__(path)
        self._group = group
        self._ticket = ticket

    def greeting(self) -> dict:
        return {"type": "hello", "running": self._group.running()}

    def handle(self, msg: dict, conn: Connection) -> dict:
        if msg.get("op") == "who":
            return {"type": "ok", "ticket": self._ticket, "pid": os.getpid()}
        if msg.get("op") != "stop":
            return {"type": "error", "message": f"unknown op: {msg.get('op')}"}
        step = msg.get("step")
        stopped = isinstance(step, str) and self._group.stop(step)
        return {"type": "ok", "stopped": stopped}


@contextmanager
def serving(run_id: str, group: CancelGroup, ticket: str = "") -> Iterator[str | None]:
    """Serve the stop socket; yields a warning when it cannot start (the run
    goes on, and only a whole-run stop reaches it)."""
    server = StopServer(sock_path(run_id), group, ticket)
    try:
        server.start()
    except OSError as exc:
        yield f"`hive work stop --step` cannot reach this run: {exc}"
        return
    try:
        yield None
    finally:
        server.close()


def stop_step(run_id: str, step: str) -> bool | None:
    """Ask run `run_id` to stop `step`: True when it did, False when the
    step is not running, None when the run does not answer."""
    path = _trusted(run_id)
    if path is None:
        return None
    reply = client.send(path, {"op": "stop", "step": step}, timeout=STOP_TIMEOUT)
    if reply is None or reply.get("type") != "ok":
        return None
    return bool(reply.get("stopped"))


def runner_of(run_id: str) -> tuple[str, int] | None:
    """(ticket, pid) of the runner that serves run `run_id`; None when
    nothing answers, or the answer cannot be trusted (see `_trusted`)."""
    path = _trusted(run_id)
    if path is None:
        return None
    reply = client.send(path, {"op": "who"}, timeout=STOP_TIMEOUT)
    if not reply or reply.get("type") != "ok" or not isinstance(reply.get("pid"), int):
        return None
    return str(reply.get("ticket") or ""), reply["pid"]


def local_runners(cancel: threading.Event | None = None) -> dict[str, int]:
    """ticket.casefold() -> pid of each runner on this host that answers on
    its stop socket (a ticket tab's `tab-*` sockets are skipped). No
    network. `cancel` stops the scan between sockets."""
    folder = paths.hive_runtime_dir() / "work"
    found: dict[str, int] = {}
    for sock in sorted(folder.glob("*.sock")) if folder.is_dir() else ():
        if cancel is not None and cancel.is_set():
            break
        if sock.name.startswith("tab-"):
            continue
        runner = runner_of(sock.stem)
        if runner and runner[0]:
            found.setdefault(runner[0].casefold(), runner[1])
    return found
