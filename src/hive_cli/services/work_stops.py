"""A run's stop socket: `hive work stop --step S` asks the runner to end
one step of a batch while its siblings run on. A signal cannot say which
step, so the runner serves this socket for as long as it runs."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..core import paths
from ..core.cancel import CancelGroup
from ..state import client
from ..state.server import Connection, JsonLineServer

STOP_TIMEOUT = 2.0


def sock_path(run_id: str) -> Path:
    return paths.hive_runtime_dir() / "work" / f"{run_id}.sock"


class StopServer(JsonLineServer):
    _THREAD_NAME = "hive-work-stops"

    def __init__(self, path: Path, group: CancelGroup):
        super().__init__(path)
        self._group = group

    def greeting(self) -> dict:
        return {"type": "hello", "running": self._group.running()}

    def handle(self, msg: dict, conn: Connection) -> dict:
        if msg.get("op") != "stop":
            return {"type": "error", "message": f"unknown op: {msg.get('op')}"}
        step = msg.get("step")
        stopped = isinstance(step, str) and self._group.stop(step)
        return {"type": "ok", "stopped": stopped}


@contextmanager
def serving(run_id: str, group: CancelGroup) -> Iterator[str | None]:
    """Serve the stop socket; yields a warning when it cannot start (the run
    goes on, and only a whole-run stop reaches it)."""
    server = StopServer(sock_path(run_id), group)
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
    reply = client.send(
        sock_path(run_id), {"op": "stop", "step": step}, timeout=STOP_TIMEOUT
    )
    if reply is None or reply.get("type") != "ok":
        return None
    return bool(reply.get("stopped"))
