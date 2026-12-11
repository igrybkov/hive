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

from ..core import trace
from .runner import AgentEvent, AgentRunner, StepResult, StopStep

TIMEOUT_EXIT = 124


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
        proc.kill()
        proc.wait()
        return stop
    proc.wait()
    return None


def run(
    runner: AgentRunner,
    argv: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float | None,
    on_event: Callable[[AgentEvent], None] = lambda e: None,
    stderr_log: Path | None = None,
) -> StepResult:
    """Start `argv`, feed each stdout line to `runner.parse_line`, wait.

    `on_event` sees every event as it arrives (the pane view, and the claim
    update when the session id shows up). A timeout kills the process and
    reports exit code 124. A callback that raises StopStep kills it too and
    reports `error_kind="startup"`.
    """
    with contextlib.ExitStack() as stack:
        err = (
            stack.enter_context(stderr_log.open("wb"))
            if stderr_log
            else subprocess.DEVNULL
        )
        proc = _start(argv, cwd, env, err)
        if isinstance(proc, StepResult):
            return proc
        trace.mark("work_step_started")
        result = StepResult(exit_code=0)
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(timeout, _kill) if timeout else None
        if timer:
            timer.daemon = True
            timer.start()
            stack.callback(timer.cancel)
        stopped = _pump(proc, runner, result, on_event)
    result.exit_code = TIMEOUT_EXIT if timed_out.is_set() else proc.returncode
    if timed_out.is_set():
        result.error_kind = "timeout"
    if stopped:
        result.failed = True
        result.error_kind = "startup"
        result.final_text = str(stopped)
    return result
