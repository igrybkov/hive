"""core/sigint.stoppable: SIGUSR1 stops a run, SIGTERM drains a worker
once and then kills, SIGHUP kills. Handlers are called directly; only
SIGUSR1 is raised for real (at this process)."""

from __future__ import annotations

import os
import signal

import pytest

from hive_cli.core import proc, sigint
from hive_cli.core.cancel import Cancel

SIGNUMS = (signal.SIGUSR1, signal.SIGTERM, signal.SIGHUP)


@pytest.fixture
def calls(monkeypatch):
    out: list = []
    monkeypatch.setattr(proc, "kill_detached", lambda: out.append("kill"))
    monkeypatch.setattr(os, "kill", lambda pid, sig: out.append(sig))
    return out


def test_sigusr1_sets_the_cancel_and_handlers_are_restored(calls):
    before = {s: signal.getsignal(s) for s in SIGNUMS}
    cancel = Cancel()
    with sigint.stoppable(cancel):
        signal.raise_signal(signal.SIGUSR1)
        assert cancel.wait(5)
    assert calls == []
    assert {s: signal.getsignal(s) for s in SIGNUMS} == before


def test_without_drain_sigterm_kills_the_agents_and_dies(calls):
    cancel = Cancel()
    with sigint.stoppable(cancel):
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        assert calls == ["kill", signal.SIGTERM]
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
    assert not cancel.is_set()


def test_with_drain_the_first_sigterm_sets_the_cancel_and_the_second_dies(calls):
    cancel = Cancel()
    with sigint.stoppable(cancel, drain=True):
        handler = signal.getsignal(signal.SIGTERM)
        handler(signal.SIGTERM, None)
        assert cancel.is_set() and calls == []
        handler(signal.SIGTERM, None)
        assert calls == ["kill", signal.SIGTERM]


def test_sighup_dies_even_with_drain(calls):
    cancel = Cancel()
    with sigint.stoppable(cancel, drain=True):
        signal.getsignal(signal.SIGHUP)(signal.SIGHUP, None)
        assert calls == ["kill", signal.SIGHUP] and not cancel.is_set()
