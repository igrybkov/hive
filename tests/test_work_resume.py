"""`hive work resume|attach|new`, and the command entry points."""

from __future__ import annotations

import signal
import socket

import pytest
from conftest import CycloptsTestRunner
from test_work_control import (
    ASK_FLOW,
    PLAN_FLOW,
    AskingAgent,
    _flow,
    _opts,
    _root,
    _store,
    _ticket,
    make_repo,
)
from test_work_run import FakeAgent

from hive_cli.app import app
from hive_cli.core.errors import HiveError
from hive_cli.services import work_control, work_local, work_run

# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees):
    return make_repo(temp_git_repo)


class TestResume:
    def test_continues_runs_in_flight_only(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        tickets = work_local.LocalTickets(_root(repo) / "tickets")
        for title in ("Live", "Asked", "Finished", "Fresh", "Human", "Failed"):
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
        # Rerunning these retries their stopped block, a paid retry: that
        # stays an explicit `hive work <ticket>`.
        tickets.set_status("6", "needs-human")
        tickets.set_status("7", "failed")
        fake = FakeAgent()
        results = work_control.resume_all(repo, lambda: _opts(fake))
        by_ref = {r.ref: r for r in results}
        assert set(by_ref) == {"local:1", "local:2"}
        assert by_ref["local:1"].report.finished == "done"
        assert "running" in by_ref["local:2"].skipped
        assert [c["step"] for c in fake.calls] == ["implement"]

    def test_a_ticket_that_finished_meanwhile_is_not_retried(self, repo):
        # While resume works on local:1, local:2's own runner ends it
        # `failed`. Rerunning it would be a paid retry: skip it.
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        tickets = work_local.LocalTickets(_root(repo) / "tickets")
        tickets.create("Other", "x")
        for tid in ("1", "2"):
            tickets.set_status(tid, "in-progress", workflow="t")
        fake = FakeAgent()

        def agent(runner, argv, *, env, **kw):
            tickets.set_status("2", "failed")
            return fake(runner, argv, env=env, **kw)

        results = work_control.resume_all(repo, lambda: _opts(agent))
        by_ref = {r.ref: r for r in results}
        assert by_ref["local:1"].report.finished == "done"
        assert "failed" in by_ref["local:2"].skipped
        assert [c["env"]["HIVE_WORK_TICKET"] for c in fake.calls] == ["local:1"]
        assert _ticket(repo, "2").status == "failed"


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

    def test_works_when_the_workflow_is_gone(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        work_run.run("local:1", repo, _opts(FakeAgent(), workflow="t"))
        (repo / ".hive" / "workflows" / "t.yml").unlink()
        plan = work_control.attach("local:1", repo)
        assert plan.argv[:3] == ["claude", "--resume", "sess-implement"]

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


def test_stop_signal_sets_the_runs_cancel_and_sigterm_kills_the_agents(
    monkeypatch,
):
    from hive_cli.commands import work as work_cmd
    from hive_cli.core import proc

    signums = (signal.SIGUSR1, signal.SIGTERM, signal.SIGHUP)
    before = {s: signal.getsignal(s) for s in signums}
    calls = []
    monkeypatch.setattr(proc, "kill_detached", lambda: calls.append("kill"))
    monkeypatch.setattr(work_cmd.os, "kill", lambda pid, sig: calls.append(sig))
    with work_cmd._stoppable(work_cmd._options()) as opts:
        signal.raise_signal(signal.SIGUSR1)
        assert opts.cancel.wait(5)
        # A shutdown kills the agents, then dies as usual: no finally runs,
        # so the run stays in progress for `resume`.
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        assert calls == ["kill", signal.SIGTERM]
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
    assert {s: signal.getsignal(s) for s in signums} == before


def _sigterm_inside(monkeypatch, target, attr, result):
    """Replace a service with one that gets a SIGTERM halfway (the handler
    is called directly) and records whether its run's stop was set."""
    import os

    from hive_cli.core import proc

    seen: list = []
    monkeypatch.setattr(proc, "kill_detached", lambda: seen.append("kill"))
    monkeypatch.setattr(os, "kill", lambda pid, sig: seen.append(sig))

    def fake(root, *args, **kw):
        opts = args[-1] if args and isinstance(args[-1], work_run.Options) else None
        opts = opts or (args[0]() if args and callable(args[0]) else None)
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        seen.append(("stopped", opts.cancel.is_set()))
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(target, attr, fake)
    return seen


@pytest.mark.parametrize(
    ("argv", "attr", "result"),
    [
        (["work", "next"], "run_next", None),
        (["work", "loop", "--max", "1"], "run_loop", "loop"),
        (["work", "resume"], "resume_all", []),
    ],
)
def test_next_loop_and_resume_drain_on_sigterm(repo, monkeypatch, argv, attr, result):
    from hive_cli.services import work_backlog

    target = work_control if attr == "resume_all" else work_backlog
    if result == "loop":
        result = work_backlog.LoopReport()
    seen = _sigterm_inside(monkeypatch, target, attr, result)
    out = CycloptsTestRunner().invoke(app, argv)
    assert out.exit_code == 0, out.output
    assert seen == [("stopped", True)]  # handed back, nothing killed


def test_a_ticket_run_still_dies_on_sigterm(repo, monkeypatch):
    seen = _sigterm_inside(monkeypatch, work_run, "run", HiveError("ended"))
    CycloptsTestRunner().invoke(app, ["work", "local:1"])
    assert seen == ["kill", signal.SIGTERM, ("stopped", False)]


def test_stop_and_resume_commands(repo):
    runner = CycloptsTestRunner()
    stopped = runner.invoke(app, ["work", "stop", "local:1"])
    assert stopped.exit_code == 1 and "local:1 is not running" in stopped.output
    resumed = runner.invoke(app, ["work", "resume"])
    assert resumed.exit_code == 0 and resumed.output == "No runs in flight.\n"


def test_resume_command_recovers_a_run_headless(repo, monkeypatch):
    # The runner died at an interactive step: `hive work resume` runs it
    # headless rather than pausing it out of in-progress.
    from hive_cli.agents import headless
    from hive_cli.services import work_checks

    _flow(repo, PLAN_FLOW)
    tickets = work_local.LocalTickets(_root(repo) / "tickets")
    tickets.set_status("1", "in-progress", workflow="t")
    fake = FakeAgent()
    monkeypatch.setattr(headless, "run", fake)
    monkeypatch.setattr(work_checks, "startup_checks", lambda *a, **k: [])
    result = CycloptsTestRunner().invoke(app, ["work", "resume"])
    assert result.exit_code == 0, result.output
    assert [c["step"] for c in fake.calls] == ["plan", "implement"]
    assert _ticket(repo).status == "done"


def test_cli_resume_takes_source(repo, monkeypatch):
    from hive_cli.services import work_control

    seen = []

    def resume_all(root, options, source=None):
        seen.append(source)
        return []

    monkeypatch.setattr(work_control, "resume_all", resume_all)
    runner = CycloptsTestRunner()
    assert runner.invoke(app, ["work", "resume", "--source", "github"]).exit_code == 0
    assert runner.invoke(app, ["work", "resume"]).exit_code == 0
    assert seen == ["github", None]


def test_cli_resume_reports_a_source_error(repo):
    result = CycloptsTestRunner().invoke(app, ["work", "resume", "--source", "jira"])
    assert result.exit_code == 1 and "unknown ticket source 'jira'" in result.output


def test_every_page_lists_a_ticket_once():
    """A GitHub search that shrank starts over from page 1 (turn_page is
    True after the last page), so page 1 is listed twice."""
    from hive_cli.work.ports import Ticket

    def t(tid):
        return Ticket(id=tid, ref=f"gh:a/b#{tid}", source="github", title=tid,
                      body="", status="in-progress")  # fmt: skip

    class Paged:
        pages = [[t("1"), t("2")], [t("1"), t("3")]]
        turned = 0

        def list(self, status=None):
            return self.pages[self.turned]

        def turn_page(self):
            self.turned += 1
            return self.turned < len(self.pages)

    found = work_control._every_page(Paged())
    assert [x.id for x in found] == ["1", "2", "3"]
