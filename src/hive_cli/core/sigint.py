"""Signal handling for runs: hold Ctrl+C back while a few steps must
happen together, and route SIGUSR1/SIGTERM/SIGHUP (`stoppable`).

`hive work loop` and `next` claim a ticket and hand it to a run. Ctrl+C
between the two would leave a claim nobody owns, so the claim and the hand-off
run inside `deferred()`, and Ctrl+C lands right after them instead.
"""

from __future__ import annotations

import contextlib
import os
import signal
import threading
from collections.abc import Iterator

from . import proc
from .cancel import Cancel


@contextlib.contextmanager
def deferred() -> Iterator[None]:
    """Postpone SIGINT to the end of the block, then deliver it to the
    handler that was in place. Signals reach the main thread only, so in any
    other thread this does nothing."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    got: list[int] = []
    previous = signal.signal(signal.SIGINT, lambda signum, frame: got.append(signum))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
        if got and callable(previous):
            previous(signal.SIGINT, None)  # the default raises KeyboardInterrupt


@contextlib.contextmanager
def stoppable(cancel: Cancel, *, drain: bool = False) -> Iterator[None]:
    """SIGUSR1 (`hive work stop`) sets `cancel`: agents are killed and the
    run ends after the current steps, handing its ticket back.

    With `drain` (next, loop, resume: what a pod runs) the first SIGTERM
    does the same, so a pod being shut down hands its tickets back instead
    of leaving claims to expire. A second SIGTERM, SIGTERM without drain,
    and SIGHUP kill the detached agents and end the runner at once, leaving
    the run in progress with a dead claim for `hive work resume`. Agents
    and shell steps lead their own sessions, so they are killed first: they
    would edit on while a resumed run starts the same step."""
    terms: list[int] = []

    def die(signum: int, _frame: object) -> None:
        proc.kill_detached()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    def term(signum: int, frame: object) -> None:
        if not drain or terms:
            die(signum, frame)
            return
        terms.append(signum)
        cancel.set()

    handlers = {
        signal.SIGUSR1: lambda *_: cancel.set(),
        signal.SIGTERM: term,
        signal.SIGHUP: die,
    }
    previous = {s: signal.signal(s, h) for s, h in handlers.items()}
    try:
        yield
    finally:
        for s, h in previous.items():
            signal.signal(s, h)
