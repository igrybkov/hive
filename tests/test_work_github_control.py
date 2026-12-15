"""`hive work answer|move|comment|approve|stop|attach` on GitHub refs,
against FakeGitHub (recorded REST shapes). No network, no real agents.

hive acts as `octo` (admin); `gh.permissions["octo"] = "read"` makes it a
reader, whose moves, comments and answers would not count: refused.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest
from gh_fake import install
from test_work_github_states_run import _markers, _prompt, _run
from test_work_run import FakeAgent

from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
from hive_cli.config import reset_settings
from hive_cli.core.errors import HiveError
from hive_cli.services import (
    work_chat,
    work_control,
    work_local,
    work_run,
    work_stops,
)
from hive_cli.services import work_github_claims as wc
from hive_cli.work import feedback
from hive_cli.work.ports import Claim

REF = "gh:acme/widgets#7"
KEY = ("planning@1/planning", 1, 1)
STATES = Path(__file__).parent / "fixtures" / "work" / "states"


@pytest.fixture
def repo(repo_with_origin, isolated_worktrees, monkeypatch):
    repo = repo_with_origin
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    wf = repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    shutil.copy(STATES / "ghboard.yml", wf / "ghboard.yml")
    shutil.copy(STATES / "ghchat.yml", wf / "ghchat.yml")
    (repo / ".hive.local.yml").write_text("work:\n  artifacts:\n    backend: local\n")
    reset_settings()
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def gh(monkeypatch):
    return install(monkeypatch)


def _opts(agent=None, workflow="ghboard", **kw):
    kw.setdefault("headless", True)
    return work_run.Options(
        workflow=workflow,
        runners=RUNNERS,
        launch=agent or FakeAgent(),
        sleep=lambda s: None,
        **kw,
    )


def _ask(repo, gh) -> tuple[FakeAgent, work_run.RunReport]:
    agent = FakeAgent(verdicts={"planning": "ask"})
    asked = _run(repo, agent)
    assert asked.waiting == ("planning",)
    agent.verdicts = {}
    return agent, asked


def _claim(gh, owner: str, step="x", expires=9e9, started=None, **extra) -> None:
    claim = Claim(owner=owner, step=step, expires=expires, started=started, extra=extra)
    gh._new_comment(7, wc.claim_body(claim))


# ---------------------------------------------------------------------------
# answer
# ---------------------------------------------------------------------------


def test_answer_posts_a_comment_and_resumes_the_step(repo, gh):
    agent, _ = _ask(repo, gh)
    report = work_control.answer(REF, "Use two steps", repo, _opts(agent))
    assert report.state == "review"
    assert _markers(gh, 7, "answer") == [{"key": list(KEY)}]
    resumed = agent.calls[-1]
    assert resumed["argv"][:3] == ["claude", "--resume", "sess-planning"]
    assert "Use two steps" in _prompt(resumed)
    assert len(_markers(gh, 7, "question")) == 1


def test_answer_from_a_reader_identity_is_refused(repo, gh):
    agent, _ = _ask(repo, gh)
    calls = len(agent.calls)
    gh.permissions["octo"] = "read"
    with pytest.raises(HiveError, match="no write access"):
        work_control.answer(REF, "yes", repo, _opts(agent))
    assert _markers(gh, 7, "answer") == []
    assert len(agent.calls) == calls
    assert "hive:needs-input" in gh.labels(7)


def test_an_answer_posted_by_a_writer_from_another_machine_counts(repo, gh):
    agent, _ = _ask(repo, gh)
    gh.comment(7, feedback.answer_body(KEY, "Yes"), "alice")  # fresh
    report = _run(repo, agent)
    assert report.state == "review"
    assert "Yes" in _prompt(agent.calls[-1])


def test_an_answer_forged_by_a_reader_is_ignored(repo, gh):
    agent, _ = _ask(repo, gh)
    calls = len(agent.calls)
    gh.comment(7, feedback.answer_body(KEY, "Yes"), "mallory")
    assert _run(repo, agent).waiting == ("planning",)
    assert len(agent.calls) == calls


def test_one_answer_answers_parallel_questions(repo, gh):
    (repo / ".hive" / "workflows" / "par.yml").write_text(
        "defaults: {agent: claude}\n"
        "states:\n"
        "  planning:\n"
        "    parallel:\n"
        "      - {name: a, prompt: ask a}\n"
        "      - {name: b, prompt: ask b}\n"
        "    next: review\n"
        "  review: {human: true, moves: [planning, done]}\n"
    )
    agent = FakeAgent(verdicts={"planning/a": "ask", "planning/b": "ask"})
    assert len(_run(repo, agent, workflow="par").questions) == 2
    agent.verdicts = {}
    with pytest.raises(HiveError, match="has no open question"):
        work_control.answer(REF, "x", repo, _opts(agent, "par"), step="nope")
    report = work_control.answer(REF, "Both: yes", repo, _opts(agent, "par"))
    assert report.state == "review"
    assert len(_markers(gh, 7, "answer")) == 1
    resumed = [c for c in agent.calls if "Both: yes" in _prompt(c)]
    assert {c["step"] for c in resumed} == {"planning/a", "planning/b"}


def test_take_of_a_github_ticket_waiting_for_an_answer_points_to_answer(repo, gh):
    _ask(repo, gh)
    with pytest.raises(HiveError, match="waits for an answer") as info:
        work_chat.take(REF, repo, _opts(workflow="ghboard"))
    assert f"hive work answer {REF}" in info.value.hint


# ---------------------------------------------------------------------------
# move and comment
# ---------------------------------------------------------------------------


def test_move_sets_the_state_label_and_the_next_run_follows(repo, gh):
    agent = FakeAgent()
    assert _run(repo, agent).state == "review"
    moved = work_control.move(REF, "development", repo)
    assert moved == work_control.Moved(REF, "review", "development")
    assert "hive:development" in gh.labels(7)
    assert "hive:review" not in gh.labels(7)
    report = _run(repo, agent)
    assert report.state == "code-review"
    moves = [
        (m.state_move.to, m.state_move.by) for m in report.artifacts if m.state_move
    ]
    assert ("development", "human") in moves


def test_move_refuses_a_state_the_current_one_does_not_list(repo, gh):
    _run(repo, FakeAgent())
    with pytest.raises(HiveError):
        work_control.move(REF, "done", repo)
    assert work_control.move(REF, "done", repo, force=True).to == "done"
    assert "hive:done" in gh.labels(7)


def test_move_from_a_reader_identity_is_refused(repo, gh):
    _run(repo, FakeAgent())
    labels = gh.labels(7)
    posts = gh.count("POST", "labels")
    gh.permissions["octo"] = "read"
    with pytest.raises(HiveError, match="@octo cannot move tickets"):
        work_control.move(REF, "development", repo)
    assert gh.labels(7) == labels
    assert gh.count("POST", "labels") == posts


def test_move_refuses_while_a_run_holds_the_ticket(repo, gh):
    _run(repo, FakeAgent())
    _claim(gh, "otherhost:1:live")
    with pytest.raises(HiveError, match="is held by otherhost:1:live") as info:
        work_control.move(REF, "development", repo)
    assert f"hive work stop {REF}" in info.value.hint
    assert "hive:review" in gh.labels(7)


def test_move_past_an_expired_claim(repo, gh):
    _run(repo, FakeAgent())
    _claim(gh, "otherhost:1:dead", expires=time.time() - 1)
    assert work_control.move(REF, "development", repo).to == "development"


def test_comment_is_feedback_for_the_next_agent_state(repo, gh):
    agent = FakeAgent()
    _run(repo, agent)
    added = work_control.comment(REF, "  Use sqlite ", repo)
    assert added.url.startswith("https://github.com/acme/widgets/issues/7#")
    assert gh.bodies(7)[-1] == "Use sqlite"
    work_control.move(REF, "development", repo)
    _run(repo, agent)
    implement = next(c for c in agent.calls if c["step"] == "implement")
    assert "@octo: Use sqlite" in _prompt(implement)


def test_comment_from_a_reader_identity_is_refused(repo, gh):
    gh.permissions["octo"] = "read"
    with pytest.raises(HiveError, match="no write access"):
        work_control.comment(REF, "hi", repo)
    assert gh.bodies(7) == []


def test_cli_comment_prints_the_url(repo, gh, cli_runner):
    result = cli_runner.invoke(app, ["work", "comment", REF, "hi"])
    assert result.exit_code == 0, result.output
    assert f"Added a comment to {REF}: https://github.com/" in result.output


# ---------------------------------------------------------------------------
# approve
# ---------------------------------------------------------------------------


def test_approve_skips_a_paused_interactive_step_on_github(repo, gh):
    agent = FakeAgent()
    paused = work_run.run(REF, repo, _opts(agent, "ghchat", headless=False))
    assert paused.waiting == ("planning",)
    assert "hive:needs-input" in gh.labels(7)
    approved, report = work_control.approve(
        REF, repo, _opts(agent, "ghchat", headless=False)
    )
    assert approved == ["planning"]
    assert report.state == "review"
    assert agent.calls == []


def test_approve_from_a_reader_identity_is_refused(repo, gh):
    agent = FakeAgent()
    work_run.run(REF, repo, _opts(agent, "ghchat", headless=False))
    gh.permissions["octo"] = "read"
    with pytest.raises(HiveError, match="@octo cannot approve steps"):
        work_control.approve(REF, repo, _opts(agent, "ghchat", headless=False))
    assert "hive:needs-input" in gh.labels(7)


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


def _live_claim(gh, step="planning@1/planning") -> None:
    """A claim naming this process (pid and start time), as a runner's does."""
    _claim(
        gh,
        work_local.owner_id("r1"),
        step=step,
        expires=time.time() + 600,
        started=work_local.process_started(os.getpid()),
    )


def test_stop_signals_a_runner_of_a_github_ticket_on_this_host(repo, gh):
    from hive_cli.core.cancel import Cancel, CancelGroup

    _live_claim(gh)
    sent = []
    # The runner of r1 serves its stop socket and confirms the ticket.
    with work_stops.serving("r1", CancelGroup(Cancel()), REF) as warning:
        assert warning is None
        stopped = work_control.stop(
            REF, repo, kill=lambda pid, sig: sent.append((pid, sig))
        )
    assert sent == [(os.getpid(), signal.SIGUSR1)]
    assert stopped.steps == ("planning@1/planning",)


def test_stop_never_signals_an_unconfirmed_live_process(repo, gh):
    """The claim's pid is alive with a matching start time, but no runner
    of the run answers for it (any process could be named): no signal."""
    _live_claim(gh)
    sent = []
    with pytest.raises(HiveError, match="no runner of run r1 on this host confirms"):
        work_control.stop(REF, repo, kill=lambda pid, sig: sent.append((pid, sig)))
    assert sent == []


def test_stop_never_signals_a_runner_of_another_ticket(repo, gh):
    from hive_cli.core.cancel import Cancel, CancelGroup

    _live_claim(gh)
    sent = []
    with work_stops.serving("r1", CancelGroup(Cancel()), "local:3"):
        with pytest.raises(HiveError, match="confirms it holds"):
            work_control.stop(REF, repo, kill=lambda pid, sig: sent.append((pid, sig)))
    assert sent == []


@pytest.mark.parametrize("started", [None, "Mon Jan  1 00:00:00 2001"])
def test_stop_never_signals_a_pid_it_cannot_verify(repo, gh, started):
    """A claim is data: a live pid on this host with no matching start time
    may be any process, so it is never signalled."""
    owner = work_local.owner_id("r1")
    _claim(gh, owner, expires=time.time() + 600, started=started)
    sent = []
    with pytest.raises(HiveError, match="cannot verify that pid|is not running"):
        work_control.stop(REF, repo, kill=lambda pid, sig: sent.append((pid, sig)))
    assert sent == []


def test_stop_names_a_holder_on_another_host(repo, gh):
    _claim(gh, "otherhost:4242:r9", expires=time.time() + 600)
    sent = []
    with pytest.raises(HiveError, match=r"runs on otherhost \(run r9, step x") as info:
        work_control.stop(REF, repo, kill=lambda pid, sig: sent.append((pid, sig)))
    assert "otherhost" in info.value.hint
    assert sent == []


def test_stop_of_an_expired_claim_elsewhere_is_not_running(repo, gh):
    _claim(gh, "otherhost:4242:r9", expires=time.time() - 1)
    with pytest.raises(HiveError, match="is not running"):
        work_control.stop(REF, repo, kill=lambda pid, sig: None)


def test_stop_of_a_chat_on_another_host_says_where(repo, gh):
    _claim(gh, "otherhost:chat:abc", step="planning@1/planning", mode="chat")
    with pytest.raises(HiveError, match="taken by a chat session on otherhost"):
        work_control.stop(REF, repo, kill=lambda pid, sig: None)


def test_stop_with_no_claim_is_not_running(repo, gh):
    with pytest.raises(HiveError, match=f"{REF} is not running"):
        work_control.stop(REF, repo, kill=lambda pid, sig: None)


# ---------------------------------------------------------------------------
# attach
# ---------------------------------------------------------------------------


def test_attach_reopens_the_waiting_question_session(repo, gh):
    _, asked = _ask(repo, gh)
    gh.permissions["octo"] = "read"  # attach only reads
    found = work_control.attach(REF, repo)
    assert (found.step, found.session_id) == ("planning@1/planning", "sess-planning")
    assert "--resume" in found.argv
    assert found.worktree == asked.worktree


def test_attach_with_no_worktree_here_says_so(repo, gh):
    _, asked = _ask(repo, gh)
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(asked.worktree)],
        cwd=repo,
        check=True,
    )
    with pytest.raises(
        HiveError, match=f"no worktree for {REF} on this machine"
    ) as info:
        work_control.attach(REF, repo)
    assert "machine that ran the step" in info.value.hint


def test_cli_stop_takes_a_github_ref(repo, gh, cli_runner):
    result = cli_runner.invoke(app, ["work", "stop", REF])
    assert result.exit_code != 0
    assert "is not running" in result.output
    assert "not a local ticket" not in result.output


def test_safe_delete_never_signals_an_unconfirmed_github_runner(repo, gh):
    """`hive wt delete` finds the runner only on the issue: it goes through
    work_control.stop's checks, which refuse, so nothing is signalled."""
    from hive_cli.services import work_wt

    _live_claim(gh)
    found = work_wt._github(REF, "gh-7-x", repo, repo / "gh-7-x")
    assert found is not None and found.confirmed is False
    sent = []
    with pytest.raises(HiveError, match="no runner of run r1 on this host confirms"):
        work_wt.end_run(found, repo, kill=lambda pid, sig: sent.append((pid, sig)))
    assert sent == []
