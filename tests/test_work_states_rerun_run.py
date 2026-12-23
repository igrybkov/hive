"""Reruns of a `states:` ticket after needs-human, end to end: a stop on
usage limits continues the same visit, `--from` runs inside the state (or
the one a needs-human ticket came from), and the needs-human line says what
to run. FakeAgent launcher from test_work_run; no network."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from test_work_run import FakeAgent, _limit

from hive_cli.agents.runner import StepResult
from hive_cli.agents.runners import RUNNERS
from hive_cli.core.errors import HiveError
from hive_cli.services import work_backlog, work_control, work_local, work_run
from hive_cli.work import engine

STATES = Path(__file__).parent / "fixtures" / "work" / "states"

LIMITED = """
defaults: {agent: claude}
states:
  development:
    steps:
      - {name: implement, prompt: "Implement {{ ticket.title }}"}
      - name: verify
        loop: {max: 2, on_exhausted: needs-human}
        steps:
          - {name: review, prompt: review it}
    next: done
"""


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees):
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"], cwd=temp_git_repo, check=True
    )
    wf = temp_git_repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    (wf / "limited.yml").write_text(LIMITED)
    shutil.copy(STATES / "review.yml", wf / "review.yml")
    root = work_local.work_root(temp_git_repo)
    work_local.LocalTickets(root / "tickets").create("Add greeting", "Say hi.")
    return temp_git_repo


def _opts(agent, workflow="limited", **kw):
    kw.setdefault("headless", True)
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("max_limit_wait", 6 * 3600)
    return work_run.Options(workflow=workflow, runners=RUNNERS, launch=agent, **kw)


def _run(repo, agent, workflow="limited", **kw):
    return work_run.run("local:1", repo, _opts(agent, workflow, **kw))


def _ticket(repo):
    return work_local.LocalTickets(work_local.work_root(repo) / "tickets").get("1")


def _store(repo):
    return work_local.LocalStore(work_local.work_root(repo) / "runs" / "1")


def _moves(report) -> list[tuple[str, str]]:
    moves = [m.state_move for m in report.artifacts if m.state_move]
    return [(move.to, move.by) for move in moves]


def _steps(agent) -> list[str]:
    return [c["step"] for c in agent.calls]


def _second_visit(repo) -> list:
    return [a for a in _store(repo).all() if a.meta.step.startswith("development@2/")]


def _limited_agent():
    limits = engine.LIMIT_GUESSES + 1  # one more than the guessed waits
    return FakeAgent(
        results={"verify/review": lambda n: _limit() if n <= limits else None}
    )


def _failed_review(repo):
    """Run until the verify loop gives up: needs-human, moved by agent."""
    report = _run(repo, FakeAgent(verdicts={"verify/review": "fail"}))
    assert (report.state, report.finished) == ("needs-human", "needs-human")
    assert _moves(report)[-1] == ("needs-human", "agent")
    return report


def test_a_rerun_after_usage_limits_continues_the_visit(repo):
    agent = _limited_agent()
    first = _run(repo, agent)
    assert (first.state, first.finished) == ("needs-human", "needs-human")
    assert _moves(first)[-1] == ("needs-human", "check")
    assert "a rerun takes it back to development" in first.reason
    assert "rerun it: `hive work local:1`" in first.reason
    assert _steps(agent).count("verify/review") == engine.LIMIT_GUESSES + 1
    calls = len(agent.calls)
    assert work_backlog.run_next(repo, _opts(agent)) is None  # only a person
    assert len(agent.calls) == calls

    second = _run(repo, agent)
    assert (second.state, second.finished) == ("done", "done")
    assert _steps(agent).count("implement") == 1
    assert ("development", "check") in _moves(second)
    assert not _second_visit(repo)
    metas = [a.meta for a in _store(repo).all()]
    (mark,) = [m for m in metas if m.step == "development@1/@restart"]
    assert mark.restart_from == "verify"
    (passed,) = [
        m
        for m in metas
        if m.step == "development@1/verify/review" and m.outcome == "pass"
    ]
    assert passed.epoch == 2


def test_a_person_moving_it_back_after_usage_limits_continues_the_same_visit(repo):
    agent = _limited_agent()
    _run(repo, agent)
    work_control.move("local:1", "development", repo)
    report = _run(repo, agent)
    assert (report.state, report.finished) == ("done", "done")
    assert _steps(agent).count("implement") == 1
    assert not _second_visit(repo)


def test_a_needs_human_for_another_error_still_waits_and_says_what_to_run(repo):
    cli = StepResult(exit_code=1, failed=True, error_kind="cli")
    first = _run(repo, FakeAgent(results={"verify/review": lambda n: cli}))
    assert first.state == "needs-human"
    assert _moves(first)[-1] == ("needs-human", "agent")

    again = FakeAgent()
    report = _run(repo, again)
    assert report.state == "needs-human"
    assert again.calls == []
    assert (
        "`hive work local:1 --from verify` reruns development from verify"
        in report.reason
    )
    assert "`hive work move local:1 development`" in report.reason


def test_from_after_a_move_keeps_the_earlier_visits_results(repo):
    _failed_review(repo)
    work_control.move("local:1", "development", repo)
    again = FakeAgent()
    report = _run(repo, again, restart_from="verify")
    assert (report.state, report.finished) == ("done", "done")
    assert "implement" not in _steps(again)
    assert not _second_visit(repo)
    into = [
        m.state_move
        for m in report.artifacts
        if m.state_move and m.state_move.to == "development"
    ]
    assert (into[-1].visit, into[-1].by) == (1, "human")


def test_from_in_needs_human_takes_it_back_to_the_state_it_came_from(repo):
    _failed_review(repo)
    again = FakeAgent()
    report = _run(repo, again, restart_from="verify")
    assert (report.state, report.finished) == ("done", "done")
    assert "implement" not in _steps(again)
    assert not _second_visit(repo)


def test_from_refuses_a_step_the_state_lacks(repo):
    _failed_review(repo)
    again = FakeAgent()
    with pytest.raises(HiveError, match='no step "nope" in state development'):
        _run(repo, again, restart_from="nope")
    assert again.calls == []
    assert _ticket(repo).state == "needs-human"
    assert _ticket(repo).status == "needs-human"


def test_from_refuses_a_human_state(repo):
    first = _run(repo, FakeAgent(), "review")
    assert first.state == "review"
    with pytest.raises(HiveError, match="where hive runs no steps"):
        _run(repo, FakeAgent(), "review", restart_from="implement")
    assert _ticket(repo).status == "review"


# --- Review round 1 ----------------------------------------------------------


def test_an_early_rerun_before_the_reset_keeps_a_plain_rerun_working(repo):
    from test_work_run import Clock

    clock = Clock()
    reset = clock.now + 7 * 3600  # past the 6 h wait cap
    agent = FakeAgent(
        results={"verify/review": lambda n: _limit(reset) if n == 1 else None}
    )
    kw = {"clock": clock, "sleep": clock.sleep}
    first = _run(repo, agent, **kw)
    assert _moves(first)[-1] == ("needs-human", "check")

    early = _run(repo, agent, **kw)  # still before the reset: nothing runs
    assert early.state == "needs-human"
    assert _moves(early)[-1] == ("needs-human", "check")
    assert "rerun it: `hive work local:1`" in early.reason
    assert _steps(agent).count("verify/review") == 1

    clock.now = reset + 60
    later = _run(repo, agent, **kw)
    assert (later.state, later.finished) == ("done", "done")
    assert _steps(agent).count("implement") == 1
    assert not _second_visit(repo)


def test_from_a_later_step_refuses_while_an_earlier_one_was_stopped(repo):
    from hive_cli.core.cancel import Cancel

    cancel = Cancel()

    def stopped(n):
        cancel.set()
        return StepResult(exit_code=1, failed=True, error_kind="stopped")

    first = _run(repo, FakeAgent(results={"implement": stopped}), cancel=cancel)
    assert first.finished is None
    again = FakeAgent()
    with pytest.raises(HiveError, match="implement has not passed in visit 1"):
        _run(repo, again, restart_from="verify")
    assert again.calls == []


LOOPED = """
defaults: {agent: claude}
states:
  development:
    loop: {max: 2, on_exhausted: needs-human}
    steps:
      - {name: implement, prompt: implement it}
      - {name: verify, prompt: verify it}
    next: done
"""


def test_from_a_later_step_of_a_loop_over_the_whole_state_refuses(repo):
    (repo / ".hive" / "workflows" / "looped.yml").write_text(LOOPED)
    first = _run(repo, FakeAgent(verdicts={"verify": "fail"}), "looped")
    assert first.state == "needs-human"
    again = FakeAgent()
    with pytest.raises(HiveError, match="loops over all its steps"):
        _run(repo, again, "looped", restart_from="verify")
    assert again.calls == []


def test_a_comment_before_a_move_and_from_reaches_the_rerun(repo):
    _failed_review(repo)
    work_control.comment("local:1", "Mind the edge case", repo)
    work_control.move("local:1", "development", repo)
    again = FakeAgent()
    _run(repo, again, restart_from="verify")
    (review, *_) = [c for c in again.calls if c["step"] == "verify/review"]
    prompt = review["argv"][review["argv"].index("-p") + 1]
    assert "Mind the edge case" in prompt


# --- Review round 2 ----------------------------------------------------------


def test_from_a_later_step_still_commits_a_held_pass_first(repo, tmp_path):
    from test_work_run import _failing_hook, _log

    hook = _failing_hook(repo, tmp_path)
    first = _run(repo, FakeAgent())
    assert first.state == "needs-human"
    hook.unlink()
    again = FakeAgent()
    report = _run(repo, again, restart_from="verify")
    assert (report.state, report.finished) == ("done", "done")
    assert "implement" not in _steps(again)
    assert "implement: did implement" in _log(report.worktree)
    assert not _second_visit(repo)


def test_a_refused_from_keeps_a_paused_ticket_paused(repo):
    asked = _run(repo, FakeAgent(verdicts={"implement": "ask"}))
    assert asked.waiting == ("implement",)
    assert _ticket(repo).status == "needs-input"
    again = FakeAgent()
    with pytest.raises(HiveError, match="implement has not passed"):
        _run(repo, again, restart_from="verify")
    assert again.calls == []
    assert _ticket(repo).status == "needs-input"
    answering = FakeAgent()
    report = work_control.answer("local:1", "yes", repo, _opts(answering))
    assert (report.state, report.finished) == ("done", "done")


# --- Review round 3 ----------------------------------------------------------


def test_a_refused_from_on_a_fresh_ticket_leaves_no_in_progress_marker(repo):
    """resolve records the start move (marker in-progress); the refused
    --from that follows must not leave it, or the picker skips the ticket."""
    agent = FakeAgent()
    with pytest.raises(HiveError, match="before verify"):
        _run(repo, agent, restart_from="verify")
    assert agent.calls == []
    assert _ticket(repo).status != "in-progress"
    report = _run(repo, agent)
    assert (report.state, report.finished) == ("done", "done")
