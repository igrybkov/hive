"""Run one headless agent step and stream its events.

An agent launch, so this is one of the allowed exceptions to core.proc.run
(tests/test_architecture.py SUBPROCESS_OK): the output is a stream that has
to be read line by line while the agent works.
"""

from __future__ import annotations

import contextlib
import subprocess
import threading
from collections.abc import Callable, Mapping
from pathlib import Path

from ..core import proc as core_proc
from ..core import trace
from ..core.cancel import Cancel
from .runner import AgentEvent, AgentRunner, StepResult, StopStep

TIMEOUT_EXIT = 124
STOPPED = "stopped"  # error_kind of a step that `hive work stop` ended


def _start(argv, cwd, env, err) -> subprocess.Popen | StepResult:
    try:
        return subprocess.Popen(
            argv,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=err,
            text=True,
            bufsize=1,
            # Its own group: a stop or a timeout kills the agent's tools with
            # it (they would edit on, and hold the stdout pipe open).
            start_new_session=True,
        )
    except OSError as exc:
        return StepResult(
            exit_code=127,
            failed=True,
            error_kind="cli",
            final_text=f"cannot start {argv[0]}: {exc.strerror}",
        )


def _pump(proc, runner, result, on_event) -> StopStep | None:
    try:
        for line in proc.stdout:
            for event in runner.parse_line(line):
                result.absorb(event)
                on_event(event)
    except StopStep as stop:
        _kill(proc)
        proc.wait()
        return stop
    proc.wait()
    return None


def _kill(proc: subprocess.Popen) -> None:
    """The agent and every process it started (they share its group)."""
    core_proc.kill_group(proc.pid)


def _kill_on_cancel(
    cancel: Cancel, proc: subprocess.Popen, cancelled: threading.Event
) -> contextlib.AbstractContextManager[None]:
    def stop() -> None:
        cancelled.set()
        _kill(proc)

    return cancel.on_set(stop)


def run(
    runner: AgentRunner,
    argv: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float | None,
    on_event: Callable[[AgentEvent], None] = lambda e: None,
    stderr_log: Path | None = None,
    cancel: Cancel | None = None,
) -> StepResult:
    """Start `argv`, feed each stdout line to `runner.parse_line`, wait.

    `on_event` sees every event as it arrives (the pane view, and the claim
    update when the session id shows up). A timeout kills the process and
    reports exit code 124. A callback that raises StopStep kills it too and
    reports `error_kind="startup"`. A `cancel` that is set kills it and
    reports `error_kind="stopped"`.
    """
    if cancel and cancel.is_set():
        return StepResult(exit_code=TIMEOUT_EXIT, failed=True, error_kind=STOPPED)
    cancelled = threading.Event()
    with contextlib.ExitStack() as stack:
        err = (
            stack.enter_context(stderr_log.open("wb"))
            if stderr_log
            else subprocess.DEVNULL
        )
        proc = _start(argv, cwd, env, err)
        if isinstance(proc, StepResult):
            return proc
        # Known to the process: a SIGTERM of the runner kills it on the way out.
        core_proc.EVERY_DETACHED.add(proc.pid)
        stack.callback(core_proc.EVERY_DETACHED.discard, proc.pid)
        trace.mark("work_step_started")
        result = StepResult(exit_code=0)
        timed_out = threading.Event()

        def _expire() -> None:
            timed_out.set()
            _kill(proc)

        timer = threading.Timer(timeout, _expire) if timeout else None
        if timer:
            timer.daemon = True
            timer.start()
            stack.callback(timer.cancel)
        if cancel:
            stack.enter_context(_kill_on_cancel(cancel, proc, cancelled))
        stopped = _pump(proc, runner, result, on_event)
    return _finish(result, proc.returncode, timed_out, stopped, cancelled)


def _finish(
    result: StepResult,
    returncode: int,
    timed_out: threading.Event,
    stopped: StopStep | None,
    cancelled: threading.Event,
) -> StepResult:
    """Why the process ended, when hive ended it: timeout, a failed startup
    check (StopStep), or `hive work stop`."""
    result.exit_code = TIMEOUT_EXIT if timed_out.is_set() else returncode
    if timed_out.is_set():
        result.error_kind = "timeout"
    if stopped:
        result.failed = True
        result.error_kind = "startup"
        result.final_text = str(stopped)
    if cancelled.is_set():
        result.failed = True
        result.error_kind = STOPPED
    return result
