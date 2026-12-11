"""hive_cli.core.proc: the one place hive spawns captured, non-interactive commands."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


def test_run_captures_stdout():
    from hive_cli.core import proc

    result = proc.run([sys.executable, "-c", "print('hi')"])
    assert result.stdout == "hi\n"
    assert result.ok


def test_missing_binary_is_127():
    from hive_cli.core import proc

    result = proc.run(["definitely-not-a-binary-xyz"])
    assert result.returncode == 127


def test_timeout_is_124():
    from hive_cli.core import proc

    result = proc.run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.2)
    assert result.returncode == 124


def test_check_raises_proc_error():
    from hive_cli.core import proc
    from hive_cli.core.errors import ProcError

    with pytest.raises(ProcError) as exc_info:
        proc.run([sys.executable, "-c", "raise SystemExit(3)"], check=True)
    assert exc_info.value.result.returncode == 3


def test_argv_is_stringified():
    from hive_cli.core import proc

    result = proc.run([Path(sys.executable), "-c", "print('ok')"])
    assert all(isinstance(a, str) for a in result.argv)


def test_detached_has_no_stdin_and_no_terminal():
    from hive_cli.core import proc

    script = (
        "import os, sys\n"
        "print(repr(sys.stdin.read()))\n"
        "try:\n"
        "    os.open('/dev/tty', os.O_RDONLY)\n"
        "    print('tty')\n"
        "except OSError:\n"
        "    print('no tty')\n"
    )
    result = proc.run([sys.executable, "-c", script], detach=True, timeout=10)
    assert result.stdout == "''\nno tty\n"


def test_detached_timeout_kills_the_whole_group():
    import time

    from hive_cli.core import proc

    started = time.monotonic()
    # The background sleep holds stdout open: killing only bash would hang.
    result = proc.run(["bash", "-c", "sleep 30 & sleep 30"], detach=True, timeout=0.5)
    assert result.returncode == 124
    assert time.monotonic() - started < 10


def test_kill_detached_ends_running_commands():
    import threading
    import time

    from hive_cli.core import proc

    out = {}
    worker = threading.Thread(
        target=lambda: out.update(
            r=proc.run(["bash", "-c", "sleep 30 & sleep 30"], detach=True, timeout=60)
        )
    )
    worker.start()
    deadline = time.monotonic() + 5
    while not proc.EVERY_DETACHED and time.monotonic() < deadline:
        time.sleep(0.01)
    proc.kill_detached()
    worker.join(10)
    assert not worker.is_alive()
    assert out["r"].returncode != 0
    assert not proc.EVERY_DETACHED


def test_an_owner_kills_only_its_own_commands():
    import threading
    import time

    from hive_cli.core import proc

    mine, theirs = proc.Detached(), proc.Detached()
    out = {}

    def start(key, owner, script):
        out[key] = proc.run(
            ["bash", "-c", script], detach=True, timeout=20, owner=owner
        )

    workers = [
        threading.Thread(target=start, args=("mine", mine, "sleep 30")),
        threading.Thread(target=start, args=("theirs", theirs, "sleep 1; echo ok")),
    ]
    for worker in workers:
        worker.start()
    deadline = time.monotonic() + 5
    while not (mine and theirs) and time.monotonic() < deadline:
        time.sleep(0.01)
    mine.kill()
    for worker in workers:
        worker.join(15)
    assert out["mine"].returncode != 0
    assert (out["theirs"].returncode, out["theirs"].stdout) == (0, "ok\n")


def test_a_closed_owner_kills_a_command_that_starts_after_it_closed():
    # A stop that lands while a shell step is still being spawned: the
    # command must not run to its end (F7).
    import time

    from hive_cli.core import proc

    owner = proc.Detached()
    owner.close()
    started = time.monotonic()
    result = proc.run(["sleep", "30"], detach=True, timeout=20, owner=owner)
    assert result.returncode != 0
    assert time.monotonic() - started < 5
    assert not owner


def test_deferred_sigint_lands_after_the_block():
    import os
    import signal

    from hive_cli.core import sigint

    steps = []
    with pytest.raises(KeyboardInterrupt):
        with sigint.deferred():
            os.kill(os.getpid(), signal.SIGINT)
            steps.append("still running")
    assert steps == ["still running"]
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
