"""`hive work ask|answer|stop|approve|resume|attach|new`, with fake agents.

Same setup as test_work_run: a real repo and worktree, a scripted agent
launcher, real artifacts on disk. Signals go through an injected `kill`.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import CycloptsTestRunner
from test_work_run import FakeAgent

from hive_cli.agents.runner import StepResult
from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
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
    return make_repo(temp_git_repo)


def make_repo(temp_git_repo: Path) -> Path:
    """A repo with one local ticket and an empty workflows folder (the
    `repo` fixture of every hive work control test module)."""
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

    def test_the_report_shows_the_question_asked_now(self):
        # A restart left an old round-2 question behind; the run now waits
        # on round 1's new one, and only that one may be shown.
        from hive_cli.work.artifacts import ArtifactMeta
        from hive_cli.work.ports import Ticket

        def asked(round_, question, options):
            return ArtifactMeta(
                ticket="local:1",
                workflow="t",
                step="loop/impl",
                kind="agent",
                round=round_,
                attempt=1,
                outcome="needs_input",
                question=question,
                options=options,
            )

        old, new = asked(2, "Old?", ["x"]), asked(1, "New?", ["y", "z"])
        report = work_run.RunReport(
            Ticket("local:1", "1", "T", ""),
            "t",
            "b",
            Path("/w"),
            None,
            "",
            ("loop/impl",),
            [old, new],
            questions=(new,),
        )
        text = work_views.run_report(report, cwd=Path("/"))
        assert "New?" in text and "options: y, z" in text
        assert "Old?" not in text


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
        shown = CycloptsTestRunner().invoke(app, ["work", "show", "local:1"])
        assert "answer: use sqlite" in shown.output, shown.output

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
        with pytest.raises(HiveError, match="claimed by"):
            work_control.answer("local:1", "x", repo, _opts(FakeAgent()))
        assert _store(repo).answers() == {}

    def test_a_question_a_restart_dropped_cannot_be_answered(self, repo):
        _flow(
            repo,
            "steps:\n  - name: b\n    steps:\n"
            "      - {name: plan, agent: claude, mode: interactive, prompt: p}\n"
            "      - {name: implement, agent: claude, prompt: i}\n",
        )
        fake = AskingAgent({"b/implement"})
        work_run.run("local:1", repo, _opts(fake, workflow="t", headless=True))
        # Rerun b: it pauses at plan again, and the old question is gone.
        paused = work_run.run("local:1", repo, _opts(fake, restart_from="b"))
        assert paused.waiting == ("b/plan",)
        with pytest.raises(HiveError, match="no question is waiting"):
            work_control.answer("local:1", "x", repo, _opts(fake))
        assert _store(repo).answers() == {}
        assert _ticket(repo).status == "needs-input"  # a refusal changes nothing

    def test_an_answer_after_an_error_resumes_instead_of_restarting(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))

        class ErrThenAsk(AskingAgent):
            def __call__(self, runner, argv, **kw):
                if not self.calls:
                    self.calls.append({"step": "implement", "argv": argv})
                    return StepResult(exit_code=1, got_result=True)
                return super().__call__(runner, argv, **kw)

        fake = ErrThenAsk({"implement"})
        work_run.run("local:1", repo, _opts(fake, workflow="t"))
        report = work_control.answer("local:1", "yes", repo, _opts(fake))
        assert report.finished == "done"
        assert fake.calls[-1]["argv"][:3] == ["claude", "--resume", "sess-implement"]
        assert not [m for m in report.artifacts if m.kind == "restart"]

    def test_an_interactive_sibling_does_not_hold_back_the_answer(self, repo):
        _flow(
            repo,
            "steps:\n  - name: p\n    parallel:\n"
            "      - {name: a, agent: claude, prompt: x}\n"
            "      - {name: b, agent: claude, mode: interactive, prompt: y}\n",
        )
        fake = AskingAgent({"p/a"}, results={"p/b": StepResult(exit_code=1)})
        # Headless: a asks, b errors (no retries left in this run).
        work_run.run(
            "local:1", repo, _opts(fake, workflow="t", headless=True, error_retries=0)
        )
        report = work_control.answer("local:1", "go", repo, _opts(fake))
        resumed = fake.calls[-1]
        assert resumed["step"] == "p/a"
        assert resumed["argv"][:3] == ["claude", "--resume", "sess-p/a"]
        # Then only b's pane is left: the run pauses there.
        assert report.waiting == ("p/b",)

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

    def test_paused_at_a_question_only(self, repo):
        _flow(repo, ASK_FLOW.replace("AGENT", "claude"))
        work_run.run("local:1", repo, _opts(AskingAgent({"implement"}), workflow="t"))
        with pytest.raises(HiveError, match="no interactive step is paused"):
            work_control.approve("local:1", repo, _opts(FakeAgent()))

    @pytest.mark.parametrize("status", ["ready", "in-progress", "failed"])
    def test_only_a_run_that_paused_can_be_approved(self, repo, status):
        # A fresh ticket whose first step is interactive, or a stopped run,
        # has not paused there: approving would skip a step nobody saw.
        _flow(repo, PLAN_FLOW)
        tickets = work_local.LocalTickets(_root(repo) / "tickets")
        tickets.set_status("1", status, workflow="t")
        fake = FakeAgent()
        with pytest.raises(HiveError, match=f"not paused \\(it is {status}\\)"):
            work_control.approve("local:1", repo, _opts(fake))
        assert _store(repo).all() == [] and fake.calls == []

    def test_an_approval_counts_after_a_restart(self, repo):
        _flow(repo, PLAN_FLOW)
        fake = FakeAgent()
        work_run.run("local:1", repo, _opts(fake, workflow="t", headless=True))
        paused = work_run.run("local:1", repo, _opts(fake, restart_from="plan"))
        assert paused.waiting == ("plan",)
        approved, report = work_control.approve("local:1", repo, _opts(fake))
        assert approved == ["plan"]
        assert report.finished == "done"
        plan = [m for m in report.artifacts if m.step == "plan"][-1]
        assert plan.epoch == 2  # stamped like any step, so the engine counts it
