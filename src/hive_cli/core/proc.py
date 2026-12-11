"""The one place hive spawns captured, non-interactive commands."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import trace
from .errors import ProcError


@dataclass(frozen=True)
class Result:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


# Process groups of detached commands still running (pid == pgid).
_DETACHED: set[int] = set()
_LOCK = threading.Lock()


def _kill_group(pgid: int) -> None:
    """SIGKILL the group, twice: a child forked while the first signal was
    sent can miss it, and it would keep the output pipe open."""
    for pause in (0.05, 0.0):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)
        time.sleep(pause)


def kill_detached() -> None:
    """Kill every detached command still running, with its children. They
    lead their own sessions, so Ctrl+C in the terminal never reaches them."""
    with _LOCK:
        groups = list(_DETACHED)
    for pgid in groups:
        _kill_group(pgid)


def _run_detached(args, cwd, env, input, timeout) -> Result:
    """No terminal: stdin is /dev/null (or `input`), and the command leads a
    new session, so it can neither read the user's keys nor open /dev/tty.
    A timeout ends the whole process group, not just the first process."""
    child = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    with _LOCK:
        _DETACHED.add(child.pid)
    try:
        out, err = child.communicate(input, timeout=timeout)
        return Result(args, child.returncode, out, err)
    except subprocess.TimeoutExpired:
        _kill_group(child.pid)
        out, _ = child.communicate()
        return Result(args, 124, out or "", f"timed out after {timeout}s")
    finally:
        with _LOCK:
            _DETACHED.discard(child.pid)
        if child.poll() is None:
            _kill_group(child.pid)
            child.wait()


def _run_attached(args, cwd, env, input, timeout) -> Result:
    cp = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        input=input,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return Result(args, cp.returncode, cp.stdout, cp.stderr)


def run(
    argv: Sequence[str | Path],
    *,
    cwd: str | Path | None = None,
    timeout: float = 10.0,
    env: Mapping[str, str] | None = None,
    input: str | None = None,
    check: bool = False,
    detach: bool = False,
) -> Result:
    """Run argv without a shell, capture text output; raise only if ``check``
    fails. ``detach``: no terminal and a session of its own (see
    _run_detached); for long commands such as a workflow's shell steps."""
    args = tuple(str(a) for a in argv)
    trace.count_spawn()
    started = time.perf_counter()
    spawn = _run_detached if detach else _run_attached
    try:
        result = spawn(args, cwd, env, input, timeout)
    except FileNotFoundError:
        result = Result(args, 127, "", f"{args[0]}: command not found")
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        if isinstance(out, bytes):  # TimeoutExpired keeps raw bytes
            out = out.decode("utf-8", "replace")
        result = Result(args, 124, out, f"timed out after {timeout}s")
    trace.event(
        "proc", args[0], ms=(time.perf_counter() - started) * 1000, rc=result.returncode
    )
    if check and not result.ok:
        raise ProcError(result)
    return result
