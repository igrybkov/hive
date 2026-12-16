"""`hive work stop`: the claim check, the signal, and what a stopped run
leaves behind. Fake agents; signals go through an injected `kill`."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import threading
from pathlib import Path

import pytest
from test_work_control import (
    ASK_FLOW,
    _flow,
    _opts,
    _root,
    _ticket,
    make_repo,
)
from test_work_run import FakeAgent

from hive_cli.agents.runner import StepResult
from hive_cli.core.cancel import Cancel
from hive_cli.core.errors import HiveError
from hive_cli.services import work_control, work_local, work_run
from hive_cli.work.ports import Claim

# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees):
    return make_repo(temp_git_repo)


class TestStop:
    def _claim(self, repo, owner, step="implement"):
        claims = work_local.LocalClaims(_root(repo) / "runs" / "1")
        return claims.acquire(owner, step, ttl=600)

    def test_signals_the_owning_runner(self, repo):
        self._claim(repo, work_local.owner_id("r1"), step="p/a, p/b")
        sent = []
        stopped = work_control.stop(
            "local:1", repo, kill=lambda pid, sig: sent.append((pid, sig))
        )
        assert sent == [(os.getpid(), signal.SIGUSR1)]
        assert stopped.steps == ("p/a", "p/b")

    def test_this_macs_runner_from_before_a_rename_is_signalled(
        self, repo, renamed_mac
    ):
        """Ticket local:27: the claim names the Mac by its old gethostname()."""
        self._claim(repo, f"mac.local:{os.getpid()}:r1")
        sent = []
        work_control.stop(
            "local:1", repo, kill=lambda pid, sig: sent.append((pid, sig))
        )
        assert sent == [(os.getpid(), signal.SIGUSR1)]
        assert (
            work_control._on(Claim(owner="mac.local:chat:t", step="p", expires=0)) == ""
        )
        assert (
            work_control._on(Claim(owner="pod:chat:t", step="p", expires=0))
            == " on pod"
        )

    def test_a_named_step_is_stopped_over_the_socket(self, repo):
        # A signal would stop the whole batch: never kill p/a to stop p/b.
        self._claim(repo, work_local.owner_id("r1"), step="p/a, p/b")
        sent, asked = [], []

        def ask(run_id, step):
            asked.append((run_id, step))
            return True

        stopped = work_control.stop(
            "local:1", repo, step="p/b", kill=lambda *a: sent.append(a), stop_step=ask
        )
        assert sent == [] and asked == [("r1", "p/b")]
        assert stopped.steps == ("p/b",)

    def test_a_named_step_the_run_does_not_know(self, repo):
        self._claim(repo, work_local.owner_id("r1"), step="p/a, p/b")
        with pytest.raises(HiveError, match="did not answer"):
            work_control.stop("local:1", repo, step="p/b", stop_step=lambda *a: None)
        with pytest.raises(HiveError, match="p/b is not running"):
            work_control.stop("local:1", repo, step="p/b", stop_step=lambda *a: False)

    def test_stop_one_step_while_its_sibling_finishes(self, repo):
        _flow(
            repo,
            "steps:\n  - name: p\n    parallel:\n"
            "      - {name: a, agent: claude, prompt: x}\n"
            "      - {name: b, agent: claude, prompt: y}\n",
        )
        b_started = threading.Event()
        claims = work_local.LocalClaims(_root(repo) / "runs" / "1")
        seen = {}

        def agent(runner, argv, *, cwd, env, cancel, **kw):
            if env["HIVE_WORK_STEP"] == "p/b":
                b_started.set()
                assert cancel.wait(10)  # only the stop ends it
                return StepResult(exit_code=-9, failed=True, error_kind="stopped")
            assert b_started.wait(10)
            seen["stop"] = work_control.stop("local:1", repo, step="p/b")
            for _ in range(100):  # p/b ends; the claim drops its name
                seen["claim"] = claims.read().step
                if seen["claim"] == "p/a":
                    break
                threading.Event().wait(0.05)
            assert not cancel.is_set()
            Path(env["HIVE_WORK_OUTBOX"]).parent.mkdir(parents=True, exist_ok=True)
            Path(env["HIVE_WORK_OUTBOX"]).write_text(
                json.dumps({"verdict": "pass", "summary": "did a"})
            )
            return StepResult(exit_code=0, session_id="s-a", got_result=True)

        report = work_run.run("local:1", repo, _opts(agent, workflow="t"))
        assert seen["stop"].steps == ("p/b",)
        assert seen["claim"] == "p/a"
        outcomes = {m.step: (m.outcome, m.error_kind) for m in report.artifacts}
        assert outcomes == {"p/a": ("pass", None), "p/b": ("error", "stopped")}
        # The run stops after the batch, ready to continue.
        assert report.finished is None and "stopped" in report.reason
        assert _ticket(repo).status == "ready"
        fake = FakeAgent()
        again = work_run.run("local:1", repo, _opts(fake))
        assert again.finished == "done"
        assert [c["step"] for c in fake.calls] == ["p/b"]

    def test_not_running(self, repo):
        with pytest.raises(HiveError, match="local:1 is not running"):
            work_control.stop("local:1", repo, kill=lambda *a: None)

    def test_dead_runner_is_not_running(self, repo):
        self._claim(repo, f"{socket.gethostname()}:999999:r1")
        with pytest.raises(HiveError, match="is not running"):
            work_control.stop("local:1", repo, kill=lambda *a: None)

    def test_other_host(self, repo):
        self._claim(repo, "elsewhere:123:r1")
        with pytest.raises(HiveError, match="runs on elsewhere"):
            work_control.stop("local:1", repo, kill=lambda *a: None)

    def test_step_must_be_running(self, repo):
        self._claim(repo, work_local.owner_id("r1"))
        with pytest.raises(HiveError, match="review is not running"):
            work_control.stop("local:1", repo, step="review", kill=lambda *a: None)

    def test_stopped_step_keeps_its_session_and_the_run_continues(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        cancel = Cancel()

        def stopping(runner, argv, *, cwd, env, timeout, on_event, **kw):
            (Path(cwd) / "half.py").write_text("x = 1\n")
            cancel.set()  # what the SIGUSR1 handler does
            return StepResult(
                exit_code=-9, session_id="sess-1", failed=True, error_kind="stopped"
            )

        report = work_run.run(
            "local:1", repo, _opts(stopping, workflow="t", cancel=cancel)
        )
        assert report.finished is None and "stopped" in report.reason
        (meta,) = report.artifacts
        assert (meta.outcome, meta.error_kind, meta.session_id) == (
            "error",
            "stopped",
            "sess-1",
        )
        assert _ticket(repo).status == "ready"
        assert work_local.LocalClaims(_root(repo) / "runs" / "1").read() is None
        # Half-done work stays uncommitted, for whoever takes over.
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=report.worktree,
            capture_output=True,
            text=True,
        )
        assert "half.py" in status.stdout
        again = work_run.run("local:1", repo, _opts(FakeAgent(), error_retries=0))
        assert again.finished == "done"

    def test_a_stopped_batch_commits_what_finished(self, repo):
        _flow(
            repo,
            "steps:\n  - name: p\n    parallel:\n"
            "      - {name: a, agent: claude, prompt: x}\n"
            "      - {name: b, agent: claude, prompt: y}\n",
        )
        cancel = Cancel()
        b_started = threading.Event()

        def agent(runner, argv, *, cwd, env, **kw):
            if env["HIVE_WORK_STEP"] == "p/b":
                (Path(cwd) / "b_half.txt").write_text("half\n")  # before the stop
                b_started.set()
                cancel.set()
                return StepResult(exit_code=-9, failed=True, error_kind="stopped")
            b_started.wait(5)
            (Path(cwd) / "a.txt").write_text("done\n")
            Path(env["HIVE_WORK_OUTBOX"]).parent.mkdir(parents=True, exist_ok=True)
            Path(env["HIVE_WORK_OUTBOX"]).write_text(
                json.dumps({"verdict": "pass", "summary": "did a"})
            )
            return StepResult(exit_code=0, session_id="s-a", got_result=True)

        report = work_run.run(
            "local:1", repo, _opts(agent, workflow="t", cancel=cancel)
        )
        outcomes = {m.step: m.outcome for m in report.artifacts}
        assert outcomes == {"p/a": "pass", "p/b": "error"}
        # p/a's pass is final, so its work must be in a commit.
        tracked = subprocess.run(
            ["git", "ls-files", "a.txt"],
            cwd=report.worktree,
            capture_output=True,
            text=True,
        )
        assert tracked.stdout.strip() == "a.txt"
        # b's half-done edits ride along, and the commit says so.
        body = subprocess.run(
            ["git", "log", "-1", "--format=%B"],
            cwd=report.worktree,
            capture_output=True,
            text=True,
        ).stdout
        assert body.startswith("p/a: did a")
        assert "unfinished work of p/b (stopped)" in body
        # Continue: a's pass stands (no restart), only b runs again.
        fake = FakeAgent()
        again = work_run.run("local:1", repo, _opts(fake))
        assert again.finished == "done"
        assert [c["step"] for c in fake.calls] == ["p/b"]
        assert not [m for m in again.artifacts if m.kind == "restart"]

    def test_stop_ends_a_running_shell_step(self, repo):
        import threading
        import time

        _flow(repo, "steps:\n  - {name: wait, shell: 'sleep 30 & sleep 30'}\n")
        cancel = Cancel()
        threading.Timer(0.5, cancel.set).start()
        started = time.monotonic()
        report = work_run.run(
            "local:1", repo, _opts(FakeAgent(), workflow="t", cancel=cancel)
        )
        assert time.monotonic() - started < 10
        assert "stopped" in report.reason
        (meta,) = report.artifacts
        assert (meta.outcome, meta.error_kind) == ("error", "stopped")

    def test_stop_during_a_retry_backoff_launches_nothing(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        cancel = Cancel()
        fake = FakeAgent(results={"implement": StepResult(exit_code=1)})
        report = work_run.run(
            "local:1",
            repo,
            _opts(fake, workflow="t", cancel=cancel, sleep=lambda s: cancel.set()),
        )
        assert len(fake.calls) == 1
        assert "stopped" in report.reason
        assert _ticket(repo).status == "ready"


def test_the_stop_socket_stops_only_running_steps():
    from hive_cli.core.cancel import CancelGroup
    from hive_cli.services import work_stops

    assert work_stops.stop_step("r9", "p/a") is None  # nobody serves it
    group = CancelGroup(Cancel())
    with work_stops.serving("r9", group) as warning, group.step("p/a") as a:
        assert warning is None
        assert work_stops.stop_step("r9", "p/b") is False
        assert work_stops.stop_step("r9", "p/a") is True
        assert a.is_set()
    assert not work_stops.sock_path("r9").exists()


def test_the_stop_socket_says_which_ticket_it_serves():
    from hive_cli.core.cancel import CancelGroup
    from hive_cli.services import work_stops

    assert work_stops.runner_of("r8") is None  # nobody serves it
    with work_stops.serving("r8", CancelGroup(Cancel()), "gh:a/b#7"):
        assert work_stops.runner_of("r8") == ("gh:a/b#7", os.getpid())


def test_stop_is_a_registered_op(repo):
    from hive_cli.services import registry

    claims = work_local.LocalClaims(_root(repo) / "runs" / "1")
    claims.acquire(work_local.owner_id("r1"), "p/a, p/b", ttl=600)
    # The control socket passes JSON: the repo comes as a str. The run does
    # not serve its stop socket here, so the step stop gets no answer.
    with pytest.raises(HiveError, match="did not answer the stop of step p/b"):
        registry.call("work.stop", ref="local:1", main_repo=str(repo), step="p/b")


@pytest.mark.parametrize("run_id", ["../r8", "/tmp/r8", "a/b", "", "r8\n"])
def test_an_unsafe_run_id_never_reaches_a_socket(run_id, monkeypatch):
    from hive_cli.services import work_stops

    sent = []
    monkeypatch.setattr(work_stops.client, "send", lambda *a, **k: sent.append(a))
    assert work_stops.runner_of(run_id) is None
    assert work_stops.stop_step(run_id, "p/a") is None
    assert sent == []


def test_a_runner_in_a_folder_others_can_write_is_not_trusted():
    from hive_cli.core.cancel import CancelGroup
    from hive_cli.services import work_stops

    with work_stops.serving("r7", CancelGroup(Cancel()), "gh:a/b#7"):
        folder = work_stops.sock_path("r7").parent
        assert work_stops.runner_of("r7") == ("gh:a/b#7", os.getpid())
        folder.chmod(0o777)
        try:
            assert work_stops.runner_of("r7") is None
            assert work_stops.stop_step("r7", "p/a") is None
        finally:
            folder.chmod(0o755)


def test_local_runners_maps_ticket_to_pid_and_skips_tab_sockets():
    from hive_cli.core.cancel import CancelGroup
    from hive_cli.services import work_stops

    with (
        work_stops.serving("r6", CancelGroup(Cancel()), "gh:A/B#7"),
        work_stops.serving("tab-x", CancelGroup(Cancel()), "local:1"),
    ):
        found = work_stops.local_runners()
    assert found == {"gh:a/b#7": os.getpid()}
