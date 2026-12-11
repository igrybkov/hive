"""A stop request shared by the threads of one run (`hive work stop`).

`set()` may run inside a signal handler on the main thread, so callbacks
must be quick (kill a process, set a flag) and the lock is re-entrant.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager


class Cancel:
    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.RLock()
        self._callbacks: list[Callable[[], None]] = []

    def set(self) -> None:
        if self._event.is_set():
            return
        self._event.set()
        with self._lock:
            callbacks = list(self._callbacks)
        for callback in callbacks:
            callback()

    def is_set(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        """Sleep until set or `timeout`; True when set. Unlike time.sleep,
        a stop wakes it."""
        return self._event.wait(timeout)

    @contextmanager
    def on_set(self, callback: Callable[[], None]) -> Iterator[None]:
        """Run `callback` when the stop comes (at once if it came already)."""
        with self._lock:
            self._callbacks.append(callback)
        try:
            if self._event.is_set():
                callback()
            yield
        finally:
            with self._lock:
                self._callbacks.remove(callback)
