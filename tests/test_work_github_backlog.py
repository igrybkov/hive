"""Backlog mode, resume and chat takes on GitHub issues, against FakeGitHub.

`--source github`: one search per loop pass; a label move, a settled reply
and a dead run are picked up; human and interactive states are left alone.
A chat's `take` and `done` run in separate processes (fresh objects). No
network, no real agents.
"""

from __future__ import annotations

import os
import pickle
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from gh_fake import install
from test_work_run import FakeAgent

from hive_cli.agents.runners import RUNNERS
from hive_cli.config import reset_settings
from hive_cli.core.errors import HiveError
from hive_cli.git import worktree_paths
from hive_cli.services import (
    work_backlog,
    work_chat,
    work_control,
    work_github_backlog,
    work_local,
    work_run,
    work_sources,
)
from hive_cli.services import work_github as wg
from hive_cli.services import work_github_claims as wc
from hive_cli.work import comments, feedback
from hive_cli.work.artifacts import StateMove
from hive_cli.work.ledger import Ledger
from hive_cli.work.ports import Claim, Ticket

STATES = Path(__file__).parent / "fixtures" / "work" / "states"
REPO = "acme/widgets"
CONFIG = """\
work:
  artifacts:
    backend: local
  workflow_by_label:
    "wf:chat": ghchat
"""


@pytest.fixture
def repo(repo_with_origin, isolated_worktrees, monkeypatch):
    repo = repo_with_origin
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    wf = repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    shutil.copy(STATES / "ghboard.yml", wf / "default.yml")
    shutil.copy(STATES / "ghchat.yml", wf / "ghchat.yml")
    (repo / ".hive.local.yml").write_text(CONFIG)
    reset_settings()
    monkeypatch.chdir(repo)
    monkeypatch.setattr(work_sources, "origin_repo", lambda main_repo: REPO)
    return repo


@pytest.fixture
def gh(monkeypatch):
    return install(monkeypatch)


@pytest.fixture
def posts(monkeypatch):
    """(issue number, body) of every comment hive posts."""
    out: list[tuple[int, str]] = []
    real = wg.Comments.create

    def create(self, number, body):
        out.append((number, body))
        return real(self, number, body)

    monkeypatch.setattr(wg.Comments, "create", create)
    return out


def _claim_posts(posts, number: int) -> int:
    return sum(1 for n, b in posts if n == number and b.startswith("<!-- hive:claim"))


def _markers(gh, number: int, kind: str) -> list:
    out = []
    for body in gh.bodies(number):
        found = comments.read_marker(body)
        if found and found[0] == kind:
            out.append(found[1])
    return out


def _ago(minutes: int) -> str:
    when = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=minutes)
    return when.isoformat().replace("+00:00", "Z")


def _opts(agent, **kw):
    kw.setdefault("headless", True)
    kw.setdefault("sleep", lambda s: None)
    return work_run.Options(runners=RUNNERS, launch=agent, **kw)


def _run(repo, number: int, agent) -> work_run.RunReport:
    return work_run.run(f"gh:{REPO}#{number}", repo, _opts(agent))


def _moved_to_development(repo, gh) -> None:
    """Issue 7 ran to review; alice moves it to development."""
    assert _run(repo, 7, FakeAgent()).state == "review"
    gh.unlabel(7, "hive:review", "alice")
    gh.label(7, "hive:development", "alice")


def _settled_reply(repo, gh) -> None:
    """Issue 8 asked a question in planning; alice replied 10 minutes ago."""
    gh.add_issue(8, "Pick a db")
    asked = _run(repo, 8, FakeAgent(verdicts={"planning": "ask"}))
    assert asked.waiting == ("planning",)
    assert {"hive:planning", "hive:needs-input"} <= set(gh.labels(8))
    gh.comment(8, "Use sqlite", "alice", created=_ago(10))


def _left_alone(gh) -> None:
    """Issue 9 waits in a human state, issue 10 in an interactive one."""
    gh.add_issue(9, "Review me", labels=["hive:review"])
    gh.add_issue(10, "Chat me", labels=["wf:chat", "hive:planning"])


# ---------------------------------------------------------------------------
# The source
# ---------------------------------------------------------------------------


def test_list_searches_once_until_refresh(repo, gh):
    gh.label(7, "hive:ready", "alice")
    source = work_backlog.ticket_source("github", repo)
    assert [t.id for t in source.list()] == ["7"]
    assert source.list("ready") and not source.list("in-progress")
    assert gh.count("GET", "^search/issues") == 1
    source.refresh()
    source.list()
    assert gh.count("GET", "^search/issues") == 2


def test_search_has_markers_agent_state_labels_and_the_query(repo, gh):
    source = work_backlog.ticket_source("github", repo)
    source.list(None, "greeting")
    (q,) = gh.searches()
    assert q.startswith(f"repo:{REPO} is:issue is:open label:")
    for label in ("hive:ready", "hive:in-progress", "hive:needs-input"):
        assert f'"{label}"' in q
    assert '"hive:development"' in q and '"hive:planning"' in q  # ghboard's
    assert '"hive:review"' not in q and '"hive:code-review"' not in q  # human
    assert q.endswith(" greeting")


def test_a_search_github_refuses_says_how_to_narrow_it(repo, gh):
    source = work_backlog.ticket_source("github", repo)
    q = work_github_backlog.search_query(REPO, source.search_labels, None)
    path = f"search/issues?q={wg.quote(q, safe='')}&sort=created&order=asc&per_page=100"
    gh.fail_next[("GET", path)] = 422
    with pytest.raises(HiveError, match="refused the search") as info:
        source.list()
    assert info.value.hint == "narrow it with --query"


def test_github_source_takes_the_s3_store(repo, gh, monkeypatch):
    from fake_s3 import FakeS3, use_s3

    config = CONFIG.replace("backend: local", "backend: s3\n    s3: {bucket: b}")
    use_s3(repo, monkeypatch, FakeS3(), config, ".hive.local.yml")
    source = work_backlog.ticket_source("github", repo)
    assert isinstance(source, work_github_backlog.GitHubBacklog)


def test_answered_is_a_settled_writer_reply_to_the_newest_question(repo, gh):
    _settled_reply(repo, gh)
    source = work_backlog.ticket_source("github", repo)
    assert source.answered("8")
    gh.comment(8, "or maybe pg", "alice")  # a fresh reply: not settled yet
    assert not source.answered("8")
    assert not source.answered("7")  # never asked


def test_undo_restores_needs_input_and_adds_no_ready_label_beside_a_state(repo, gh):
    _settled_reply(repo, gh)
    source = work_backlog.ticket_source("github", repo)
    pick = work_backlog.work_pick.Picker(repo, source)
    claimed = work_backlog.claim_next(source, pick=pick)
    assert claimed is not None and claimed.ticket.id == "8"
    assert claimed.before == "needs-input"
    assert "hive:in-progress" in gh.labels(8)
    work_backlog.unclaim(source, claimed)
    assert set(gh.labels(8)) == {"hive:planning", "hive:needs-input"}
    assert source.claims("8").read() is None


def test_undo_of_a_moved_ticket_adds_no_ready_label(repo, gh):
    _moved_to_development(repo, gh)
    source = work_backlog.ticket_source("github", repo)
    claimed = work_backlog.claim_next(
        source, pick=work_backlog.work_pick.Picker(repo, source)
    )
    assert claimed is not None and claimed.before == "ready"
    work_backlog.unclaim(source, claimed)
    assert gh.labels(7) == ["bug", "hive:development"]


# ---------------------------------------------------------------------------
# Done when (1): a loop pass makes one search and picks up a moved ticket
# and a settled reply
# ---------------------------------------------------------------------------


def test_a_loop_pass_makes_one_search_and_picks_a_moved_ticket_and_a_settled_reply(
    repo, gh, posts, monkeypatch
):
    _moved_to_development(repo, gh)
    _settled_reply(repo, gh)
    _left_alone(gh)
    posts.clear()
    refreshes = []
    real_refresh = work_github_backlog.GitHubBacklog.refresh

    def refresh(self):
        refreshes.append(1)
        real_refresh(self)

    monkeypatch.setattr(work_github_backlog.GitHubBacklog, "refresh", refresh)
    started: list[tuple[str, int]] = []
    agent = FakeAgent()
    report = work_backlog.run_loop(
        repo,
        2,
        _opts(agent),
        source="github",
        on_start=lambda t: started.append((t.id, len(gh.searches()))),
        poll=0.01,
    )
    assert sorted(started) == [("7", 1), ("8", 1)]  # both from the first search
    assert len(gh.searches()) == len(refreshes)
    assert {f.ticket: f.result for f in report.finished} == {
        f"gh:{REPO}#7": "needs-input",  # waits in code-review for a person
        f"gh:{REPO}#8": "needs-input",  # waits in review for a person
    }
    assert {c["step"] for c in agent.calls} == {"implement", "planning"}
    assert "hive:code-review" in gh.labels(7)
    assert "hive:review" in gh.labels(8)
    for number in (7, 8):
        assert _claim_posts(posts, number) == 1  # the run adopted the claim
        assert _markers(gh, number, "claim") == [{}]
    for number in (9, 10):
        assert _markers(gh, number, "claim") == []
    assert gh.labels(9) == ["hive:review"]
    assert gh.labels(10) == ["wf:chat", "hive:planning"]


def test_a_loop_with_a_query_still_searches_once_per_pass(repo, gh, monkeypatch):
    _moved_to_development(repo, gh)
    refreshes = []
    real_refresh = work_github_backlog.GitHubBacklog.refresh
    monkeypatch.setattr(
        work_github_backlog.GitHubBacklog,
        "refresh",
        lambda self: (refreshes.append(1), real_refresh(self)),
    )
    work_backlog.run_loop(
        repo, 1, _opts(FakeAgent()), source="github", query="greeting", poll=0.01
    )
    assert refreshes and len(gh.searches()) == len(refreshes)
    assert all(q.endswith(" greeting") for q in gh.searches())


def test_next_on_github_hands_its_claim_to_the_run(repo, gh, posts):
    _moved_to_development(repo, gh)
    posts.clear()
    owners = []
    agent = FakeAgent()

    def launch(runner, argv, **kw):
        owners.append(wc.GitHubClaims(wg.Gh(), REPO, 7).read().owner)
        return agent(runner, argv, **kw)

    report = work_backlog.run_next(repo, _opts(launch), source="github")
    assert report is not None and report.ticket.id == "7"
    assert len(owners) == 1 and owners[0] == work_local.owner_id(
        owners[0].rsplit(":", 1)[1]
    )
    assert _claim_posts(posts, 7) == 1


def test_next_on_github_leaves_human_and_interactive_states_alone(repo, gh):
    _left_alone(gh)
    assert work_backlog.run_next(repo, _opts(FakeAgent()), source="github") is None
    assert _markers(gh, 9, "claim") == [] and _markers(gh, 10, "claim") == []


@pytest.mark.parametrize("headless", [True, False])
def test_a_loop_on_github_leaves_human_and_interactive_states_alone(repo, gh, headless):
    """A headless worker (and `loop --interactive` too) takes only headless
    agent states: a human state and an interactive one stay where they are."""
    _left_alone(gh)
    agent = FakeAgent()
    report = work_backlog.run_loop(
        repo, 2, _opts(agent, headless=headless), source="github", poll=0
    )
    assert report.finished == [] and agent.calls == []
    assert _markers(gh, 9, "claim") == [] and _markers(gh, 10, "claim") == []
    assert "hive:in-progress" not in gh.labels(9) + gh.labels(10)


def test_a_ticket_the_loop_ran_is_not_picked_again_until_its_labels_change(repo, gh):
    """A run that ends in a state the picker still takes (here: a fake run
    that changes nothing) is not started again and again."""
    _moved_to_development(repo, gh)
    source = work_backlog.ticket_source("github", repo)
    started = []

    def start(claimed, cancel):
        started.append(claimed.ticket.id)
        source.set_status(claimed.ticket.id, "ready")
        source.claims(claimed.ticket.id).release(claimed.claim)
        return "done"

    pick = work_backlog.work_pick.Picker(repo, source)
    report = work_backlog.loop(source, 1, start, pick=pick, poll=0.01)
    assert started == ["7"] and len(report.finished) == 1


class _Live:
    """A source whose live get() says what the ticket is now."""

    def __init__(self, ticket):
        self.ticket = ticket

    def get(self, ticket_id):
        return self.ticket


def _guard(live):
    return work_backlog._Loop(
        _Live(live), 1, None, None, None, None, None, None, 0.0, pick=lambda t: True
    )


def test_the_re_pick_guard_lets_a_changed_ticket_through():
    t = Ticket("gh:a/b#7", "7", "T", "", "ready", ("hive:development",))
    state = _guard(t)
    state._ended("7")  # the baseline, read live after the run
    assert not state.picks(t) and not state.picks(t)
    moved = Ticket("gh:a/b#7", "7", "T", "", "ready", ("hive:x",))
    state.source.ticket = moved
    assert state.picks(moved)
    asking = Ticket("gh:a/b#8", "8", "T", "", "needs-input", ())
    state.ran["8"] = None
    assert state.picks(asking)  # a settled reply is exact: never held back


def test_the_re_pick_guard_confirms_a_change_live():
    """The search index lags: the first snapshot after the run still shows
    it in progress. That is no change while the live ticket says so."""
    now = Ticket("gh:a/b#7", "7", "T", "", "ready", ("hive:development",))
    state = _guard(now)
    state._ended("7")
    stale = Ticket("gh:a/b#7", "7", "T", "", "in-progress", ("hive:in-progress",))
    assert not state.picks(stale)
    assert not state.picks(now)


def test_a_needs_input_ticket_in_an_interactive_state_is_left_alone(repo, gh):
    gh.add_issue(12, "Chat me", labels=["wf:chat", "hive:planning", "hive:needs-input"])
    key = ("planning@1/planning", 1, 1)
    gh._new_comment(12, feedback.question_body([(key, "Which db?", [])]))
    gh.comment(12, "sqlite", "alice", created=_ago(10))
    source = work_backlog.ticket_source("github", repo)
    assert source.answered("12")  # settled, yet the state is interactive
    assert work_backlog.run_next(repo, _opts(FakeAgent()), source="github") is None
    items = work_control.resume_all(repo, lambda: _opts(FakeAgent()), source="github")
    assert items == []
    assert _markers(gh, 12, "claim") == []


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------


def _dead_claim(gh, number: int, owner: str, expires: float) -> None:
    claim = Claim(owner=owner, step="implement", expires=expires)
    gh._new_comment(number, wc.claim_body(claim))


def test_resume_github_continues_a_dead_run_and_a_settled_reply(repo, gh):
    gh.label(7, "hive:development", "alice")
    gh.label(7, "hive:in-progress", "octo")
    _dead_claim(gh, 7, "otherhost:1:dead", 1.0)  # expired long ago
    _settled_reply(repo, gh)
    gh.add_issue(11, "Busy", labels=["hive:development", "hive:in-progress"])
    _dead_claim(gh, 11, "otherhost:1:live", 9e9)
    agent = FakeAgent()
    shared = _opts(agent)
    items = work_control.resume_all(repo, lambda: shared, source="github")
    by_ref = {i.ref: i for i in items}
    assert by_ref[f"gh:{REPO}#7"].report.state == "code-review"
    assert by_ref[f"gh:{REPO}#8"].report.state == "review"
    assert by_ref[f"gh:{REPO}#11"].skipped == "running (otherhost:1:live)"
    assert {c["step"] for c in agent.calls} == {"implement", "planning"}


def test_resume_without_source_makes_no_github_calls(repo, gh):
    items = work_control.resume_all(repo, lambda: _opts(FakeAgent()))
    assert items == [] and gh.calls == []


# ---------------------------------------------------------------------------
# Done when (2): a chat take and `done` from separate processes
# ---------------------------------------------------------------------------


def _take(repo, ref: str, **kw) -> work_chat.Taken:
    opts = _opts(FakeAgent(), headless=False)
    return work_chat.take(ref, repo, opts, **kw)


def test_chat_take_and_done_from_separate_processes_on_github(repo, gh, posts):
    gh.add_issue(10, "Chat me", labels=["wf:chat"])
    taken = _take(repo, f"gh:{REPO}#10")
    assert (taken.workflow, taken.state) == ("ghchat", "planning")
    assert set(gh.labels(10)) == {"wf:chat", "hive:planning", "hive:in-progress"}
    (claim,) = _markers(gh, 10, "claim")
    assert claim["extra"]["mode"] == "chat"
    take_id = taken.take_id
    del taken  # `done` builds everything again: sources, claims, Gh
    (Path(claim["extra"]["worktree"]) / "PLAN.md").write_text("the plan\n")
    done = work_chat.finish(f"gh:{REPO}#10", repo, "pass", take_id, summary="Planned")
    assert (done.outcome, done.state) == ("pass", "review")
    assert set(gh.labels(10)) == {"wf:chat", "hive:review"}
    assert _markers(gh, 10, "claim") == [{}]
    (note,) = _markers(gh, 10, "state")
    assert any("**planning → review**" in b for b in gh.bodies(10))
    assert note["key"] >= 2
    store = work_local.LocalStore(
        work_local.work_root(repo) / "runs" / "gh-acme--widgets-10"
    )
    (artifact,) = [a for a in store.all() if a.meta.step == "planning@1/planning"]
    assert artifact.meta.outcome == "pass" and "Planned" in artifact.body


def test_release_from_a_fresh_process_gives_a_github_state_back(repo, gh):
    gh.add_issue(10, "Chat me", labels=["wf:chat"])
    taken = _take(repo, f"gh:{REPO}#10")
    step = work_chat.release(f"gh:{REPO}#10", repo, taken.take_id)
    assert step == "planning@1/planning"
    assert set(gh.labels(10)) == {"wf:chat", "hive:planning"}
    assert _markers(gh, 10, "claim") == [{}]


def test_take_force_releases_a_stale_github_chat_claim(repo, gh):
    gh.add_issue(10, "Chat me", labels=["wf:chat"])
    first = _take(repo, f"gh:{REPO}#10")
    with pytest.raises(HiveError, match="taken by a chat session"):
        _take(repo, f"gh:{REPO}#10")
    again = _take(repo, f"gh:{REPO}#10", force=True)
    assert again.again and again.take_id != first.take_id
    with pytest.raises(HiveError, match="has ended"):
        work_chat.finish(f"gh:{REPO}#10", repo, "pass", first.take_id)
    (claim,) = _markers(gh, 10, "claim")
    assert claim["owner"].endswith(again.take_id)


def test_a_refused_take_leaves_no_worktree(repo, gh):
    gh.add_issue(9, "Review me", labels=["wf:chat", "hive:review"])
    with pytest.raises(HiveError, match="waits for a person") as info:
        _take(repo, f"gh:{REPO}#9")
    assert "hive work move" in info.value.hint
    ticket = work_sources.open_ticket(f"gh:{REPO}#9", repo).ticket
    branch = work_run.branch_for(ticket, repo)
    assert not worktree_paths.compute_worktree_path(branch, repo).exists()


def test_done_needs_the_takes_worktree(repo, gh):
    gh.add_issue(10, "Chat me", labels=["wf:chat"])
    with pytest.raises(HiveError, match="no worktree for"):
        work_chat.finish(f"gh:{REPO}#10", repo, "pass", "abc")


# ---------------------------------------------------------------------------
# Review round 1: the picker reads tickets as a run does
# ---------------------------------------------------------------------------


def test_with_two_state_labels_the_one_added_last_counts(repo, gh):
    """A writer adds hive:development and leaves hive:review on: the run
    reads development (the newest), and so does the picker."""
    assert _run(repo, 7, FakeAgent()).state == "review"
    gh.label(7, "hive:development", "alice")
    report = work_backlog.run_next(repo, _opts(FakeAgent()), source="github")
    assert report is not None and report.state == "code-review"


def test_with_two_state_labels_and_a_lagging_event_nothing_is_picked(repo, gh):
    assert _run(repo, 7, FakeAgent()).state == "review"
    gh.label(7, "hive:development", "alice")
    gh.events[7].pop()  # GitHub does not list the addition yet
    assert work_backlog.run_next(repo, _opts(FakeAgent()), source="github") is None
    assert _markers(gh, 7, "claim") == [{}]  # only the first run's


def test_the_workflow_a_run_recorded_is_used_to_pick(repo, gh):
    """Started with --workflow custom in a repo whose default has no states:
    after a move to custom's headless state, the backlog still takes it."""
    wf = repo / ".hive" / "workflows"
    (wf / "default.yml").write_text(
        "steps:\n  - {name: implement, agent: claude, prompt: do it}\n"
    )
    shutil.copy(STATES / "ghboard.yml", wf / "custom.yml")
    first = work_run.run(f"gh:{REPO}#7", repo, _opts(FakeAgent(), workflow="custom"))
    assert first.state == "review"
    gh.unlabel(7, "hive:review", "alice")
    gh.label(7, "hive:development", "alice")
    report = work_backlog.run_next(repo, _opts(FakeAgent()), source="github")
    assert report is not None and (report.workflow, report.state) == (
        "custom",
        "code-review",
    )


def test_an_issue_closed_after_the_search_is_not_started(repo, gh):
    _moved_to_development(repo, gh)
    source = work_backlog.ticket_source("github", repo)
    assert [t.id for t in source.list()] == ["7"]  # the snapshot: still open
    gh.issues[7]["state"] = "closed"
    pick = work_backlog.work_pick.Picker(repo, source)
    assert work_backlog.claim_next(source, pick=pick) is None
    assert gh.labels(7) == ["bug", "hive:development"]
    assert source.claims("7").read() is None


def test_the_recorded_workflow_wins_over_one_chosen_by_label(repo, gh):
    """The run follows `custom`, parked at its human review. The default
    has a headless state with the same label: the picker must not take it."""
    wf = repo / ".hive" / "workflows"
    (wf / "default.yml").write_text(
        "defaults: {agent: claude}\nstates:\n  review: {prompt: look, next: done}\n"
    )
    shutil.copy(STATES / "ghboard.yml", wf / "custom.yml")
    first = work_run.run(f"gh:{REPO}#7", repo, _opts(FakeAgent(), workflow="custom"))
    assert first.state == "review"
    source = work_backlog.ticket_source("github", repo)
    agent = FakeAgent()
    assert work_backlog.run_next(repo, _opts(agent), source="github") is None
    assert agent.calls == []
    assert source.recorded_workflow(source.get("7")) == "custom"


def test_the_forge_store_finds_the_recorded_workflow_on_the_pr(repo, gh):
    """With `backend: forge` and a PR open before the first run, every
    artifact lands on the PR: the lookup reads it there, as a run does."""
    (repo / ".hive.local.yml").write_text(CONFIG.replace("local", "forge", 1))
    reset_settings()
    wf = repo / ".hive" / "workflows"
    (wf / "default.yml").write_text(
        "steps:\n  - {name: implement, agent: claude, prompt: do it}\n"
    )
    shutil.copy(STATES / "ghboard.yml", wf / "custom.yml")
    gh._open_pull(
        {"title": "t", "body": "", "draft": False, "head": "gh-7-add-greeting",
         "base": "main"}
    )  # fmt: skip
    first = work_run.run(f"gh:{REPO}#7", repo, _opts(FakeAgent(), workflow="custom"))
    assert first.state == "review"
    assert not any("hive:artifact" in b for b in gh.bodies(7))  # all on the PR
    assert any("hive:artifact" in b for b in gh.bodies(gh.pulls[0]["number"]))
    gh.unlabel(7, "hive:review", "alice")
    gh.label(7, "hive:development", "alice")
    report = work_backlog.run_next(repo, _opts(FakeAgent()), source="github")
    assert report is not None and report.workflow == "custom"


def test_a_full_page_with_nothing_to_take_turns_to_the_next_page(repo, gh):
    """The oldest 100 matches wait for replies; the 101st is runnable. One
    search per pass still, and the loop finds it before it gives up."""
    for number in range(100, 200):  # needs-input, no reply: nothing to take
        gh.add_issue(number, f"Waits {number}", ["hive:planning", "hive:needs-input"])
    gh.add_issue(300, "Runnable", ["hive:ready"])  # the newest match
    started = []
    work_backlog.run_loop(
        repo,
        1,
        _opts(FakeAgent()),
        source="github",
        on_start=lambda t: started.append((t.id, len(gh.searches()))),
        poll=0.01,
    )
    assert started == [("300", 2)]  # page 2, found on the second pass
    pages = [p for m, p in gh.calls if p.startswith("search/issues")]
    assert "&page=2" in pages[1] and "&page=" not in pages[0]


def test_a_run_on_an_earlier_page_keeps_its_slot(repo, gh, monkeypatch):
    """--max 1: another loop's live run sits on page 1, the runnable issue
    on page 2. Nothing starts until that run ends; then its issue leaves
    the search, the runnable one moves up to page 1, and the loop finds
    it there."""
    gh.add_issue(99, "Busy", ["hive:development", "hive:in-progress"])
    claim = gh._new_comment(
        99, wc.claim_body(Claim(owner="otherhost:1:live", step="x", expires=9e9))
    )
    for number in range(100, 199):  # 99 more: page 1 is full
        gh.add_issue(number, f"Waits {number}", ["hive:planning", "hive:needs-input"])
    gh.add_issue(300, "Runnable", ["hive:ready"])
    real = wg.Gh.search

    def search(self, q, page=1):
        if len(gh.searches()) == 6:  # the other run ends now
            claim["body"] = wc.claim_body(None)
            gh.unlabel(99, "hive:in-progress", "octo")
            gh.unlabel(99, "hive:development", "octo")
        return real(self, q, page)

    monkeypatch.setattr(wg.Gh, "search", search)
    started = []
    work_backlog.run_loop(
        repo,
        1,
        _opts(FakeAgent()),
        source="github",
        on_start=lambda t: started.append((t.id, len(gh.searches()))),
        poll=0.01,
    )
    assert [t for t, _ in started] == ["300"]
    assert started[0][1] > 6  # only once the other run was over


def test_a_live_run_on_page_one_ending_before_the_page_two_search_is_not_missed(
    repo, gh, monkeypatch
):
    """Page 1 holds nothing to take but another loop's live run. That run
    ends while the loop turns to page 2, so its issue leaves the search and
    the runnable one moves up to page 1: page 2 is empty. The loop sees the
    search shrank and looks at page 1 again."""
    gh.add_issue(99, "Busy", ["hive:development", "hive:in-progress"])
    claim = gh._new_comment(
        99, wc.claim_body(Claim(owner="otherhost:1:live", step="x", expires=9e9))
    )
    for number in range(100, 199):  # 99 more: page 1 is full
        gh.add_issue(number, f"Waits {number}", ["hive:planning", "hive:needs-input"])
    gh.add_issue(300, "Runnable", ["hive:ready"])
    real = wg.Gh.search
    ended = []

    def search(self, q, page=1):
        if page == 2 and not ended:  # the other run ends now
            ended.append(True)
            claim["body"] = wc.claim_body(None)
            gh.unlabel(99, "hive:in-progress", "octo")
            gh.unlabel(99, "hive:development", "octo")
        return real(self, q, page)

    monkeypatch.setattr(wg.Gh, "search", search)
    started = []
    work_backlog.run_loop(
        repo,
        1,
        _opts(FakeAgent()),
        source="github",
        on_start=lambda t: started.append(t.id),
        poll=0.01,
    )
    assert started == ["300"]


def test_turn_page_starts_over_when_the_search_shrank(repo, gh):
    for number in range(100, 200):  # page 1 is full
        gh.add_issue(number, f"Waits {number}", ["hive:planning", "hive:needs-input"])
    gh.add_issue(300, "Runnable", ["hive:ready"])
    source = work_sources.github_backlog(repo)
    assert len(source.list(None)) == 100
    assert source.turn_page() and source.page == 2
    assert [t.id for t in source.list(None)] == ["300"]
    assert not source.turn_page() and source.page == 1  # no shrink: done
    source.refresh()
    source.list(None)
    assert source.turn_page() and source.page == 2
    gh.unlabel(100, "hive:needs-input", "octo")
    gh.unlabel(100, "hive:planning", "octo")  # left page 1: 300 moved up
    assert source.list(None) == []
    assert source.turn_page() and source.page == 1  # look again from page 1
    assert "300" in [t.id for t in source.list(None)]


def test_a_reply_on_page_one_during_a_page_two_run_is_picked(repo, gh):
    """Issue 8 waits for a reply on page 1; the loop runs issue 300 from
    page 2, and alice replies meanwhile. The loop goes back to page 1."""
    gh.add_issue(8, "Pick a db")
    asked = _run(repo, 8, FakeAgent(verdicts={"planning": "ask"}))
    assert asked.waiting == ("planning",)
    for number in range(100, 199):  # 99 more: page 1 is full
        gh.add_issue(number, f"Waits {number}", ["hive:planning", "hive:needs-input"])
    gh.add_issue(300, "Runnable", ["hive:ready"])
    agent = FakeAgent()

    def launch(runner, argv, **kw):
        if not agent.calls:  # the run of 300: alice replies on issue 8
            gh.comment(8, "Use sqlite", "alice", created=_ago(10))
        return agent(runner, argv, **kw)

    started = []
    work_backlog.run_loop(
        repo,
        1,
        _opts(launch),
        source="github",
        on_start=lambda t: started.append(t.id),
        poll=0.01,
    )
    assert started == ["300", "8"]


def test_take_and_done_run_as_two_processes(repo, gh, tmp_path):
    """`hive work take` and `hive work done --ticket` as two real processes:
    they share only the fake GitHub's state (a file behind a `gh` shim) and
    the repo, as a chat's two shell calls do."""
    gh.add_issue(10, "Chat me", labels=["wf:chat"])
    state = tmp_path / "gh.pickle"
    state.write_bytes(pickle.dumps(gh))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "gh"
    script = Path(__file__).parent / "gh_shim.py"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    shim.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HIVE_TEST_GH_STATE": str(state),
    }
    hive = str(Path(sys.executable).parent / "hive")
    ref = f"gh:{REPO}#10"

    def hive_cli(*argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [hive, *argv], cwd=repo, env=env, capture_output=True, text=True,
            timeout=120, stdin=subprocess.DEVNULL,
        )  # fmt: skip

    take = hive_cli("work", "take", ref)
    assert take.returncode == 0, take.stdout + take.stderr
    take_id = re.search(r"--take (\w+)", take.stdout)[1]
    (claim,) = _markers(pickle.loads(state.read_bytes()), 10, "claim")
    assert claim["extra"]["mode"] == "chat" and claim["owner"].endswith(take_id)
    (Path(claim["extra"]["worktree"]) / "PLAN.md").write_text("the plan\n")
    summary = tmp_path / "summary.md"
    summary.write_text("Planned in the chat.\n")
    done = hive_cli(
        "work", "done", "--ticket", ref, "--take", take_id,
        "--verdict", "pass", "--summary", str(summary),
    )  # fmt: skip
    assert done.returncode == 0, done.stdout + done.stderr
    after = pickle.loads(state.read_bytes())
    assert set(after.labels(10)) == {"wf:chat", "hive:review"}
    assert _markers(after, 10, "claim") == [{}]
    assert any("**planning → review**" in b for b in after.bodies(10))


def test_a_late_answer_is_answered_once_github_lists_it(repo, gh):
    """Asked, moved away (a state comment), moved back: `hive work answer`
    posted, but GitHub listed the comment late, so the run paused again.
    Once listed, the backlog picks the ticket up like a settled reply."""
    key = ("planning@1/planning", 1, 1)
    gh._new_comment(7, feedback.question_body([(key, "Which db?", [])]))
    gh._new_comment(7, comments.marker("state", {"key": 3}) + "\nmoved\n")
    gh._new_comment(7, feedback.answer_body(key, "Use sqlite"))
    source = work_sources.github_backlog(repo)
    gh.hide_comments = True  # not listed yet
    assert not source.answered("7")
    gh.hide_comments = False
    assert source.answered("7")


DEV = ("development@1/implement", 1, 1)
PLAN = ("planning@1/planning", 1, 1)


def _two_visits_asked(gh, number: int, answered: tuple[str, int, int]) -> int:
    """development asked, then planning, then the ticket went back to
    development; a late answer to `answered`. The id of the newest state note."""
    gh.add_issue(number, "Two visits", ["hive:development", "hive:needs-input"])
    gh._new_comment(number, feedback.question_body([(DEV, "Which db?", [])]))
    gh._new_comment(number, comments.marker("state", {"key": 5}) + "\nmoved\n")
    gh._new_comment(number, feedback.question_body([(PLAN, "Which plan?", [])]))
    note = gh._new_comment(number, comments.marker("state", {"key": 6}) + "\nback\n")
    gh._new_comment(number, feedback.answer_body(answered, "x"))
    return note["id"]


def _claimed(repo, source):
    pick = work_backlog.work_pick.Picker(repo, source)
    return work_backlog.claim_next(source, pick=pick)


def test_a_late_answer_to_another_visit_does_not_start_the_ticket(repo, gh):
    """F2: the answer is planning's, the ticket is in development: loop and
    resume leave it alone, also while the list lags behind the newest note."""
    note = _two_visits_asked(gh, 20, PLAN)
    source = work_sources.github_backlog(repo)
    assert not source.answered("20", "development")
    assert _claimed(repo, source) is None
    gh.unlisted.add(note)  # the list lags: planning's question is the newest
    assert not source.answered("20", "development")
    assert _claimed(repo, source) is None


def test_a_late_answer_to_the_current_visit_starts_it(repo, gh):
    _two_visits_asked(gh, 20, DEV)
    source = work_sources.github_backlog(repo)
    assert source.answered("20", "development")
    claimed = _claimed(repo, source)
    assert claimed is not None and claimed.ticket.id == "20"


def _in_visit(repo, number: int, state: str, visit: int) -> None:
    """The ticket's run recorded that it entered `state`'s `visit`-th run."""
    root = work_local.work_root(repo)
    store = work_local.LocalStore(root / "runs" / work_sources.run_name(REPO, number))
    move = StateMove(from_="code-review", to=state, visit=visit, by="agent")
    store.put(Ledger([]).record(f"gh:{REPO}#{number}", "default", move, "back"))


def test_an_answer_to_an_earlier_visit_of_the_same_state_does_not_start_it(repo, gh):
    """development@1 asked and got its answer; the ticket is in development's
    second visit, whose question GitHub does not list yet: loop and resume
    leave it alone."""
    gh.add_issue(21, "Second visit", ["hive:development", "hive:needs-input"])
    gh._new_comment(21, feedback.question_body([(DEV, "Which db?", [])]))
    gh._new_comment(21, feedback.answer_body(DEV, "x"))
    _in_visit(repo, 21, "development", 2)
    assert not work_sources.github_backlog(repo).answered("21", "development")
    source = work_sources.github_backlog(repo)
    assert _claimed(repo, source) is None


def test_an_answer_to_the_current_visit_of_the_state_starts_it(repo, gh):
    gh.add_issue(21, "First visit", ["hive:development", "hive:needs-input"])
    gh._new_comment(21, feedback.question_body([(DEV, "Which db?", [])]))
    gh._new_comment(21, feedback.answer_body(DEV, "x"))
    _in_visit(repo, 21, "development", 1)
    source = work_sources.github_backlog(repo)
    claimed = _claimed(repo, source)
    assert claimed is not None and claimed.ticket.id == "21"


def _asked_on_record(
    repo, number: int, step: str, attempt: int, outcome: str = "needs_input"
) -> None:
    """The run stored an artifact for `step`: a question by default."""
    from hive_cli.work.artifacts import Artifact, ArtifactMeta

    root = work_local.work_root(repo)
    store = work_local.LocalStore(root / "runs" / work_sources.run_name(REPO, number))
    meta = ArtifactMeta(
        ticket=f"gh:{REPO}#{number}", workflow="default", step=step, kind="agent",
        round=1, attempt=attempt, outcome=outcome, question="Which db?",
    )  # fmt: skip
    store.put(Artifact(meta=meta, body="asked\n"))


def test_an_answer_to_an_earlier_question_of_the_visit_does_not_start_it(repo, gh):
    """Attempt 1 asked and got its answer; attempt 2 asked again, and
    GitHub does not list that question yet: the ticket still waits."""
    step = "development@2/implement"
    first = (step, 1, 1)
    gh.add_issue(22, "Asks twice", ["hive:development", "hive:needs-input"])
    gh._new_comment(22, feedback.question_body([(first, "Which db?", [])]))
    gh._new_comment(22, feedback.answer_body(first, "x"))
    hidden = gh._new_comment(22, feedback.question_body([((step, 1, 2), "And?", [])]))
    gh.unlisted.add(hidden["id"])
    _in_visit(repo, 22, "development", 2)
    _asked_on_record(repo, 22, step, 1)
    assert work_sources.github_backlog(repo).answered("22", "development")
    _asked_on_record(repo, 22, step, 2)
    assert not work_sources.github_backlog(repo).answered("22", "development")
    source = work_sources.github_backlog(repo)
    assert _claimed(repo, source) is None


def test_a_late_answer_for_a_finished_member_starts_the_ticket(repo, gh):
    """F1: parallel steps a and b asked in one comment; a state note closed
    its window; a's step went on and passed, b still asks. A late answer
    naming a answers b as well: loop and resume take the ticket."""
    a, b = ("development@1/a", 1, 1), ("development@1/b", 1, 1)
    gh.add_issue(23, "Partly finished", ["hive:development", "hive:needs-input"])
    asked = feedback.question_body([(a, "Which db?", []), (b, "Which cache?", [])])
    gh._new_comment(23, asked)
    gh._new_comment(23, comments.marker("state", {"key": 5}) + "\nmoved\n")
    gh._new_comment(23, feedback.answer_body(a, "x"))
    _in_visit(repo, 23, "development", 1)
    _asked_on_record(repo, 23, "development@1/a", 1)
    _asked_on_record(repo, 23, "development@1/a", 2, outcome="pass")
    _asked_on_record(repo, 23, "development@1/b", 1)
    assert work_sources.github_backlog(repo).answered("23", "development")
    claimed = _claimed(repo, work_sources.github_backlog(repo))
    assert claimed is not None and claimed.ticket.id == "23"
