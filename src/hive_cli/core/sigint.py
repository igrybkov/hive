"""Hold Ctrl+C back while a few steps must happen together.

`hive work loop` and `next` claim a ticket and hand it to a run. Ctrl+C
between the two would leave a claim nobody owns, so the claim and the hand-off
run inside `deferred()`, and Ctrl+C lands right after them instead.
"""

from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Iterator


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
