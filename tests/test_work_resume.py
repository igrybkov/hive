"""`hive work resume|attach|new`, and the command entry points."""

from __future__ import annotations

import os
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


class TestCrashedStep:
    """A runner that died mid-step (a crash, a reboot) left its claim, with
    the step and the agent's session: the next run continues that session."""

    def _dead(self, repo, session="sess-crashed", **kw):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        work_local.LocalTickets(_root(repo) / "tickets").set_status(
            "1", "in-progress", workflow="t"
        )
        owner = kw.pop("owner", f"{socket.gethostname()}:999999:dead")
        claims = work_local.LocalClaims(_root(repo) / "runs" / "1", **kw)
        claim = claims.acquire(owner, "implement", 600)
        claims.renew(claim, 600, session_id=session)

    def test_a_dead_runners_step_continues_its_session(self, repo):
        from hive_cli.services import work_sessions

        self._dead(repo)
        fake = FakeAgent()
        report = work_run.run("local:1", repo, _opts(fake, workflow="t"))
        assert report.finished == "done"
        argv = fake.calls[0]["argv"]
        assert argv[:3] == ["claude", "--resume", "sess-crashed"]
        assert work_sessions.CONTINUE in argv

    def test_a_reused_pid_claim_is_stale_and_taken_over(self, repo):
        # After a reboot our own pid may be alive again, started at another time.
        before = lambda pid: "Mon Jan  1 00:00:00 2001"  # noqa: E731
        self._dead(
            repo, started=before, owner=f"{socket.gethostname()}:{os.getpid()}:old"
        )
        fake = FakeAgent()
        report = work_run.run("local:1", repo, _opts(fake, workflow="t"))
        assert report.finished == "done"
        assert fake.calls[0]["argv"][:3] == ["claude", "--resume", "sess-crashed"]

    def test_parallel_steps_a_reboot_stopped_both_continue_their_own(self, repo):
        from hive_cli.services import work_sessions

        _flow(
            repo,
            "steps:\n  - name: p\n    parallel:\n"
            "      - {name: a, agent: claude, prompt: x}\n"
            "      - {name: b, agent: claude, prompt: y}\n",
        )
        work_local.LocalTickets(_root(repo) / "tickets").set_status(
            "1", "in-progress", workflow="t"
        )
        claims = work_local.LocalClaims(_root(repo) / "runs" / "1")
        dead = f"{socket.gethostname()}:999999:dead"
        beat = work_sessions.StepBeat(claims, claims.acquire(dead, "start", 600))
        beat.renew(step="p/a, p/b")
        beat.session("p/a", "sess-a")
        beat.session("p/b", "sess-b")
        fake = FakeAgent()
        assert (
            work_run.run("local:1", repo, _opts(fake, workflow="t")).finished == "done"
        )
        resumed = {c["step"]: c["argv"][:3] for c in fake.calls}
        assert resumed == {
            "p/a": ["claude", "--resume", "sess-a"],
            "p/b": ["claude", "--resume", "sess-b"],
        }

    def test_a_preset_session_is_in_the_claim_before_the_agent_starts(self, repo):
        """Copilot reports its session only at the end: the claim names the
        preset id from the launch on, so a crash mid-step can continue it."""
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        claims = work_local.LocalClaims(_root(repo) / "runs" / "1")
        seen = []

        class Silent(FakeAgent):
            def __call__(self, runner, argv, *, on_event, **kw):
                claim = claims.read()
                seen.append((claim.step, claim.session_id))
                return super().__call__(runner, argv, on_event=lambda e: None, **kw)

        fake = Silent()
        work_run.run("local:1", repo, _opts(fake, workflow="t"))
        argv = fake.calls[0]["argv"]
        preset = argv[argv.index("--session-id") + 1]
        assert seen[0] == ("implement", preset)

    def test_a_finished_steps_session_in_the_claim_is_not_carried(self, repo):
        # The runner stored implement's failed try, then died before the
        # claim named its next step: that session is not the retry's.
        from hive_cli.work.artifacts import Artifact, ArtifactMeta

        self._dead(repo, session="sess-tried")
        meta = ArtifactMeta(
            ticket="local:1", workflow="t", step="implement", kind="agent",
            round=1, attempt=1, outcome="error", session_id="sess-tried",
        )  # fmt: skip
        _store(repo).put(Artifact(meta=meta, body="## Summary\n\nboom\n"))
        fake = FakeAgent()
        work_run.run("local:1", repo, _opts(fake, workflow="t"))
        argv = fake.calls[0]["argv"]
        assert "--resume" not in argv
        assert argv[:2] == ["claude", "-p"]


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

    @pytest.mark.parametrize("agent", ["claude", "codex", "copilot"])
    def test_exec_hands_the_agent_its_own_allowlist(self, repo, monkeypatch, agent):
        """A Ctrl+R attach pane has the multiplexer server's environment:
        the agent gets its own allowlist, as a step does."""
        _flow(repo, ASK_FLOW.replace("AGENT", agent))
        work_run.run("local:1", repo, _opts(AskingAgent({"implement"}), workflow="t"))
        calls = []
        monkeypatch.setattr("hive_cli.commands.work.os.chdir", lambda path: None)
        monkeypatch.setattr(
            "hive_cli.commands.work.os.execvpe",
            lambda file, argv, env: calls.append((file, argv, env)),
        )
        foreign = {
            "GH_TOKEN", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "HIVE_GITEA_TOKEN",
            "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CODEX_API_KEY",
            "OPENAI_API_KEY", "HIVE_WORK_STEP", "CLAUDECODE", "SOME_SECRET",
        }  # fmt: skip
        for name in foreign:
            monkeypatch.setenv(name, "t")
        args = ["work", "attach", "local:1", "--exec"]
        result = CycloptsTestRunner().invoke(app, args)
        assert result.exit_code == 0, result.output
        [(_file, argv, env)] = calls
        assert argv[0] == agent
        assert "PATH" in env and "HOME" in env
        assert not foreign & set(env)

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


@pytest.mark.parametrize(
    ("args", "restored"),
    [([], True), (["--source", "local"], True), (["--source", "github"], False)],
)
def test_resume_as_a_github_app_keeps_tabs_for_local_tickets_only(
    repo, monkeypatch, args, restored
):
    """In a multiplexer session, local tickets reopen their tabs; GitHub
    tickets run here (the tab's panes never get the app's key)."""
    from fakes import FakeMux

    from hive_cli.commands import work_resume
    from hive_cli.config import reset_settings

    (repo / ".hive.local.yml").write_text(
        "work:\n  forge_identity:\n    mode: github_app\n    app_id: 1\n"
        "    private_key_env: HIVE_WORK_APP_KEY\n"
    )
    reset_settings()
    mux = FakeMux(pane_id="1")
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: mux)
    seen = []
    monkeypatch.setattr(work_resume, "_restore", lambda root, src: seen.append("tab"))
    monkeypatch.setattr(work_resume, "_headless", lambda root, src: seen.append("here"))
    result = CycloptsTestRunner().invoke(app, ["work", "resume", *args])
    assert result.exit_code == 0, result.output
    assert seen == ["tab" if restored else "here"]
    reset_settings()
