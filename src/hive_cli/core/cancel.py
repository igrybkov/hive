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


class CancelGroup:
    """One Cancel per running step, each also set by the run's Cancel, so
    `hive work stop --step S` ends S while its siblings run on."""

    def __init__(self, run: Cancel) -> None:
        self._run = run
        self._lock = threading.Lock()
        self._steps: dict[str, Cancel] = {}

    @contextmanager
    def step(self, key: str) -> Iterator[Cancel]:
        cancel = Cancel()
        with self._lock:
            self._steps[key] = cancel
        try:
            with self._run.on_set(cancel.set):
                yield cancel
        finally:
            with self._lock:
                self._steps.pop(key, None)

    def stop(self, key: str) -> bool:
        """Stop one running step; False when it is not running."""
        with self._lock:
            cancel = self._steps.get(key)
        if cancel is None:
            return False
        cancel.set()
        return True

    def running(self) -> list[str]:
        with self._lock:
            return list(self._steps)
