"""`hive work ask|answer|stop|approve|resume|attach|new`, with fake agents.

Same setup as test_work_run: a real repo and worktree, a scripted agent
launcher, real artifacts on disk. Signals go through an injected `kill`.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
from pathlib import Path

import pytest
from conftest import CycloptsTestRunner
from test_work_run import FakeAgent

from hive_cli.agents.runner import StepResult
from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
from hive_cli.core.cancel import Cancel
from hive_cli.core.errors import HiveError
from hive_cli.services import work_control, work_local, work_run
from hive_cli.ui.views import work as work_views

ASK_FLOW = """
steps:
  - {name: implement, agent: AGENT, prompt: "Do {{ ticket.title }}"}
  - {name: check, shell: "true"}
"""

PLAN_FLOW = """
steps:
  - {name: plan, agent: claude, mode: interactive, prompt: plan it}
  - {name: implement, agent: claude, prompt: do it}
"""


class AskingAgent(FakeAgent):
    """Asks a question the first time a step in `asks` runs, then passes."""

    def __init__(self, asks=(), **kw):
        super().__init__(**kw)
        self.asks = set(asks)

    def __call__(self, runner, argv, *, cwd, env, timeout, on_event, **kw):
        step = env["HIVE_WORK_STEP"]
        if step in self.asks:
            self.asks.discard(step)
            self.calls.append({"step": step, "argv": argv, "env": dict(env)})
            note = {"verdict": "ask", "question": "Which db?", "options": ["a", "b"]}
            Path(env["HIVE_WORK_OUTBOX"]).parent.mkdir(parents=True, exist_ok=True)
            Path(env["HIVE_WORK_OUTBOX"]).write_text(json.dumps(note))
            return StepResult(exit_code=0, session_id=f"sess-{step}", got_result=True)
        return super().__call__(
            runner, argv, cwd=cwd, env=env, timeout=timeout, on_event=on_event, **kw
        )


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees):
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"], cwd=temp_git_repo, check=True
    )
    (temp_git_repo / ".hive" / "workflows").mkdir(parents=True)
    root = work_local.work_root(temp_git_repo)
    work_local.LocalTickets(root / "tickets").create("Add greeting", "Say hi.")
    return temp_git_repo


def _flow(repo: Path, text: str, name: str = "t") -> None:
    (repo / ".hive" / "workflows" / f"{name}.yml").write_text(text)


def _opts(agent, **kw):
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("headless", False)  # what the commands pass
    return work_run.Options(runners=RUNNERS, launch=agent, **kw)


def _root(repo):
    return work_local.work_root(repo)


def _ticket(repo, tid="1"):
    return work_local.LocalTickets(_root(repo) / "tickets").get(tid)


def _store(repo, tid="1"):
    return work_local.LocalStore(_root(repo) / "runs" / tid)


# ---------------------------------------------------------------------------
# ask
# ---------------------------------------------------------------------------


class TestAsk:
    def test_writes_an_ask_note(self, tmp_path, monkeypatch):
        outbox = tmp_path / ".work" / "outbox" / "plan.1-1.json"
        monkeypatch.setenv("HIVE_WORK_OUTBOX", str(outbox))
        monkeypatch.setenv("HIVE_WORK_STEP", "plan")
        result = CycloptsTestRunner().invoke(
            app, ["work", "ask", "Which db?", "--options", "sqlite, postgres"]
        )
        assert result.exit_code == 0, result.output
        note = json.loads(outbox.read_text())
        assert note["verdict"] == "ask"
        assert note["question"] == "Which db?"
        assert note["options"] == ["sqlite", "postgres"]
        assert "end your turn" in result.output

    def test_outside_a_step(self):
        result = CycloptsTestRunner().invoke(app, ["work", "ask", "Why?"])
        assert result.exit_code != 0
        assert "not inside a hive work step" in result.output

    def test_question_and_options_reach_the_artifact(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        report = work_run.run(
            "local:1", repo, _opts(AskingAgent({"implement"}), workflow="t")
        )
        assert (report.finished, report.waiting) == (None, ("implement",))
        (meta,) = report.artifacts
        assert meta.outcome == "needs_input"
        assert (meta.question, meta.options) == ("Which db?", ["a", "b"])
        assert meta.session_id == "sess-implement"
        assert _ticket(repo).status == "needs-input"
        text = work_views.run_report(report, cwd=repo)
        assert "Which db?" in text and "options: a, b" in text
        assert 'hive work answer local:1 "<answer>"' in text
        shown = work_views.show(_store(repo).all())
        assert "question: Which db?" in shown


# ---------------------------------------------------------------------------
# answer
# ---------------------------------------------------------------------------


def _resumed(agent: str, argv: list[str]) -> bool:
    if agent == "claude":
        return argv[:3] == ["claude", "--resume", "sess-implement"]
    if agent == "copilot":
        return argv[:2] == ["copilot", "--resume=sess-implement"]
    return argv[:3] == ["codex", "exec", "resume"] and argv[-2] == "sess-implement"


class TestAnswer:
    @pytest.mark.parametrize("agent", ["claude", "copilot", "codex"])
    def test_resumes_the_same_session_with_the_answer(self, repo, agent):
        _flow(repo, ASK_FLOW.replace("AGENT", agent))
        fake = AskingAgent({"implement"})
        work_run.run("local:1", repo, _opts(fake, workflow="t"))
        # No --workflow: the run's artifacts name it.
        report = work_control.answer("local:1", "use sqlite", repo, _opts(fake))
        assert report.finished == "done"
        second = fake.calls[1]["argv"]
        assert _resumed(agent, second), second
        assert any("use sqlite" in a for a in second)
        impl = [m for m in report.artifacts if m.step == "implement"]
        assert [(m.attempt, m.outcome) for m in impl] == [
            (1, "needs_input"),
            (2, "pass"),
        ]
        assert _store(repo).answers() == {("implement", 1, 1): "use sqlite"}
        assert "answer: use sqlite" in work_views.show(
            _store(repo).all(), _store(repo).answers()
        )

    def test_nothing_to_answer(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        work_run.run("local:1", repo, _opts(FakeAgent(), workflow="t"))
        with pytest.raises(HiveError, match="no question is waiting"):
            work_control.answer("local:1", "x", repo, _opts(FakeAgent()))

    def test_several_questions_need_a_step(self, repo):
        _flow(
            repo,
            "steps:\n  - name: p\n    parallel:\n"
            "      - {name: a, agent: claude, prompt: x}\n"
            "      - {name: b, agent: claude, prompt: y}\n",
        )
        fake = AskingAgent({"p/a", "p/b"})
        work_run.run("local:1", repo, _opts(fake, workflow="t"))
        with pytest.raises(HiveError, match="2 questions are waiting"):
            work_control.answer("local:1", "x", repo, _opts(fake))
        report = work_control.answer("local:1", "x", repo, _opts(fake), step="p/b")
        assert report.waiting == ("p/a",)

    def test_refuses_while_a_runner_holds_the_ticket(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        work_run.run("local:1", repo, _opts(AskingAgent({"implement"}), workflow="t"))
        claims = work_local.LocalClaims(_root(repo) / "runs" / "1")
        claims.acquire(work_local.owner_id("other"), "implement", ttl=600)
        with pytest.raises(HiveError, match="is running"):
            work_control.answer("local:1", "x", repo, _opts(FakeAgent()))
        assert _store(repo).answers() == {}

    def test_an_interactive_step_answered_resumes_headless(self, repo):
        _flow(
            repo,
            ASK_FLOW.replace("AGENT", "claude").replace(
                "prompt:", "mode: interactive, prompt:", 1
            ),
        )
        fake = AskingAgent({"implement"})
        work_run.run("local:1", repo, _opts(fake, workflow="t", headless=True))
        report = work_control.answer("local:1", "go", repo, _opts(fake))
        assert report.finished == "done"


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


class TestStop:
    def _claim(self, repo, owner, step="implement"):
        claims = work_local.LocalClaims(_root(repo) / "runs" / "1")
        return claims.acquire(owner, step, ttl=600)

    def test_signals_the_owning_runner(self, repo):
        self._claim(repo, work_local.owner_id("r1"), step="p/a, p/b")
        sent = []
        stopped = work_control.stop(
            "local:1", repo, step="p/b", kill=lambda pid, sig: sent.append((pid, sig))
        )
        assert sent == [(os.getpid(), signal.SIGUSR1)]
        assert stopped.steps == ("p/a", "p/b")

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


# ---------------------------------------------------------------------------
# approve
# ---------------------------------------------------------------------------


class TestApprove:
    def test_skips_the_paused_interactive_step(self, repo):
        _flow(repo, PLAN_FLOW)
        fake = FakeAgent()
        paused = work_run.run("local:1", repo, _opts(fake, workflow="t"))
        assert paused.waiting == ("plan",)
        approved, report = work_control.approve("local:1", repo, _opts(fake))
        assert approved == ["plan"]
        # Nothing was stored before the pause: the ticket names the workflow.
        assert report.workflow == "t"
        assert report.finished == "done"
        assert [c["step"] for c in fake.calls] == ["implement"]
        plan = next(a for a in _store(repo).all() if a.meta.step == "plan")
        assert plan.meta.outcome == "pass"
        assert "approved by a human" in plan.body.lower()

    def test_nothing_paused(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        with pytest.raises(HiveError, match="no interactive step is paused"):
            work_control.approve("local:1", repo, _opts(FakeAgent(), workflow="t"))


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------


class TestResume:
    def test_continues_runs_in_flight_only(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        tickets = work_local.LocalTickets(_root(repo) / "tickets")
        for title in ("Live", "Asked", "Finished", "Fresh"):
            tickets.create(title, "x")
        # 1: a runner crashed mid-run (in-progress, its pid is gone).
        work_run.run("local:1", repo, _opts(AskingAgent({"implement"}), workflow="t"))
        _store(repo).put_answer("implement", 1, 1, "go")
        tickets.set_status("1", "in-progress")
        claims = work_local.LocalClaims(_root(repo) / "runs" / "1")
        claims.acquire(f"{socket.gethostname()}:999999:dead", "implement", 600)
        # 2: still running elsewhere in this machine.
        tickets.set_status("2", "in-progress")
        live = work_local.LocalClaims(_root(repo) / "runs" / "2")
        live.acquire(work_local.owner_id("live"), "implement", 600)
        tickets.set_status("3", "needs-input")
        tickets.set_status("4", "done")
        fake = FakeAgent()
        results = work_control.resume_all(repo, lambda: _opts(fake))
        by_ref = {r.ref: r for r in results}
        assert set(by_ref) == {"local:1", "local:2"}
        assert by_ref["local:1"].report.finished == "done"
        assert "running" in by_ref["local:2"].skipped
        assert [c["step"] for c in fake.calls] == ["implement"]


# ---------------------------------------------------------------------------
# attach
# ---------------------------------------------------------------------------


class TestAttach:
    def test_reopens_the_waiting_step_interactively(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        work_run.run("local:1", repo, _opts(AskingAgent({"implement"}), workflow="t"))
        plan = work_control.attach("local:1", repo)
        assert plan.step == "implement"
        assert plan.argv[:3] == ["claude", "--resume", "sess-implement"]
        assert "-p" not in plan.argv
        assert plan.worktree.name.endswith("local-1-add-greeting")
        result = CycloptsTestRunner().invoke(app, ["work", "attach", "local:1"])
        assert result.exit_code == 0, result.output
        assert result.output.startswith("cd ")
        assert "claude --resume sess-implement" in result.output

    def test_codex_and_a_named_step(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "codex"))
        work_run.run("local:1", repo, _opts(FakeAgent(), workflow="t"))
        plan = work_control.attach("local:1", repo, step="implement")
        assert plan.argv == ["codex", "resume", "sess-implement"]
        with pytest.raises(HiveError, match="no agent session for step check"):
            work_control.attach("local:1", repo, step="check")


# ---------------------------------------------------------------------------
# new
# ---------------------------------------------------------------------------


class TestNew:
    def test_creates_a_local_ticket_and_starts_it(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        fake = FakeAgent()
        report = work_control.new(
            "Add login\n\nUsers need to sign in.", repo, _opts(fake, workflow="t")
        )
        assert report.ticket.ref == "local:2"
        assert report.finished == "done"
        ticket = _ticket(repo, "2")
        assert (ticket.title, ticket.body) == ("Add login", "Users need to sign in.")

    def test_one_line_idea_is_title_and_body(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        work_control.new("Fix typo", repo, _opts(FakeAgent(), workflow="t"))
        assert (_ticket(repo, "2").title, _ticket(repo, "2").body) == (
            "Fix typo",
            "Fix typo",
        )

    def test_empty_idea(self, repo):
        with pytest.raises(HiveError, match="empty"):
            work_control.new("  \n", repo, _opts(FakeAgent()))


def test_stop_signal_sets_the_runs_cancel_and_sigterm_stays_a_crash():
    from hive_cli.commands import work as work_cmd

    before = signal.getsignal(signal.SIGUSR1)
    term = signal.getsignal(signal.SIGTERM)
    with work_cmd._stoppable(work_cmd._options()) as opts:
        # A shutdown's SIGTERM must leave the run in progress for `resume`.
        assert signal.getsignal(signal.SIGTERM) == term
        os.kill(os.getpid(), signal.SIGUSR1)
        assert opts.cancel.wait(5)
    assert signal.getsignal(signal.SIGUSR1) == before


def test_stop_and_resume_commands(repo):
    runner = CycloptsTestRunner()
    stopped = runner.invoke(app, ["work", "stop", "local:1"])
    assert stopped.exit_code == 1 and "local:1 is not running" in stopped.output
    resumed = runner.invoke(app, ["work", "resume"])
    assert resumed.exit_code == 0 and resumed.output == "No runs in flight.\n"
