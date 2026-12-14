"""Two `hive work loop` runners on two hosts (pods) racing for one GitHub
ticket, against FakeGitHub. No network, no real agents.

Each side is its own GitHubBacklog with its own host name, as two pods
would be. The race is staged inside GitHub's comment create: the other
host runs its whole claim either just after or just before this host's
claim comment lands.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest
from gh_fake import install

from hive_cli.config import reset_settings
from hive_cli.services import (
    work_backlog,
    work_github_backlog,
    work_github_states,
    work_pick,
    work_sources,
)
from hive_cli.services import work_github as wg
from hive_cli.services import work_github_claims as wc
from hive_cli.work import comments
from hive_cli.work.ports import Claim

STATES = Path(__file__).parent / "fixtures" / "work" / "states"
REPO = "acme/widgets"


@pytest.fixture
def repo(repo_with_origin, isolated_worktrees, monkeypatch):
    repo = repo_with_origin
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    wf = repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    shutil.copy(STATES / "ghboard.yml", wf / "default.yml")
    reset_settings()
    monkeypatch.chdir(repo)
    monkeypatch.setattr(work_sources, "origin_repo", lambda main_repo: REPO)
    return repo


@pytest.fixture
def gh(monkeypatch):
    fake = install(monkeypatch)
    fake.add_issue(11, "Race me", labels=["hive:ready"])
    return fake


def _host(repo, name: str) -> work_github_backlog.GitHubBacklog:
    """One pod's backlog: its own clients and its own host name."""
    gh = wg.Gh(repo)
    tickets = work_github_states.GitHubStateTickets(gh, REPO)
    return work_github_backlog.GitHubBacklog(
        gh,
        REPO,
        tickets,
        claims_gh=wg.Gh(repo),
        search_labels=list(work_pick.MARKERS),
        state_labels=frozenset(),
        quiet=0.0,
        host=name,
    )


def _owner(host: str, tag: str, pid: int | None = None) -> str:
    return f"{host}:{pid or os.getpid()}:{tag}"


def _claims(gh, number: int) -> list[dict]:
    out = []
    for body in gh.bodies(number):
        found = comments.read_marker(body)
        if found and found[0] == "claim" and found[1]:
            out.append(found[1])
    return out


def _stage(monkeypatch, other, *, before: bool) -> list:
    """Run `other()` once, inside the first claim comment create: before
    the comment is written, or right after it lands."""
    real = wg.Comments.create
    seen: list = []

    def create(self, number, body):
        if seen:  # the other host's own post, or a later one
            return real(self, number, body)
        seen.append(None)
        if before:
            seen[0] = other()
            return real(self, number, body)
        out = real(self, number, body)
        seen[0] = other()
        return out

    monkeypatch.setattr(wg.Comments, "create", create)
    return seen


def test_two_hosts_racing_for_one_ticket_one_wins(repo, gh, monkeypatch):
    """B looks while A's claim is already there: B backs off, posting nothing."""
    a, b = _host(repo, "pod-a"), _host(repo, "pod-b")
    ticket = a.get("11")
    posts_before = len(gh.bodies(11))
    b_got = _stage(
        monkeypatch,
        lambda: work_backlog.try_claim(
            b, ticket, _owner("pod-b", "rb"), work_pick.Picker(repo, b)
        ),
        before=False,
    )
    got = work_backlog.try_claim(
        a, ticket, _owner("pod-a", "ra"), work_pick.Picker(repo, a)
    )
    assert got is not None and got[1] == "ready"
    assert b_got == [None]
    owners = [c["owner"] for c in _claims(gh, 11)]
    assert owners == [_owner("pod-a", "ra")]
    assert "hive:in-progress" in gh.labels(11)
    claim_posts = [
        body
        for body in gh.bodies(11)[posts_before:]
        if body.startswith("<!-- hive:claim")
    ]
    assert len(claim_posts) == 1  # B posted nothing


def test_two_hosts_posting_at_once_the_older_post_wins(repo, gh, monkeypatch):
    """Both see the ticket free; B's comment lands first and wins. A deletes
    its own, and A's undo never sets the ticket back to ready."""
    a, b = _host(repo, "pod-a"), _host(repo, "pod-b")
    ticket = a.get("11")
    b_got = _stage(
        monkeypatch,
        lambda: work_backlog.try_claim(
            b, ticket, _owner("pod-b", "rb"), work_pick.Picker(repo, b)
        ),
        before=True,
    )
    got = work_backlog.try_claim(
        a, ticket, _owner("pod-a", "ra"), work_pick.Picker(repo, a)
    )
    assert got is None
    assert b_got[0] is not None and b_got[0][1] == "ready"
    assert [c["owner"] for c in _claims(gh, 11)] == [_owner("pod-b", "rb")]
    assert "hive:in-progress" in gh.labels(11)
    assert "hive:ready" not in gh.labels(11)


def _dead_pod(gh, owner: str, expires: float) -> None:
    """Pod A claimed issue 11 and died: its claim comment stays behind."""
    for c in list(gh.comments.get(11, [])):
        if c["body"].startswith("<!-- hive:claim"):
            gh.comments[11].remove(c)
    gh._new_comment(
        11, wc.claim_body(Claim(owner=owner, step="start", expires=expires))
    )


def test_a_dead_pid_on_another_host_holds_the_claim_until_it_expires(repo, gh):
    """A pid means nothing on another host: only expiry frees the claim."""
    b = _host(repo, "pod-b")
    dead = _owner("pod-a", "ra", pid=999999)  # no such process here either
    gh.unlabel(11, "hive:ready")
    gh.label(11, "hive:in-progress", "octo")
    _dead_pod(gh, dead, time.time() + 600)
    claims_b = b.claims("11")
    claim = claims_b.read()
    assert claim is not None and claim.owner == dead
    assert not claims_b.stale(claim)
    assert [t.id for t in work_backlog.in_flight(b)] == ["11"]
    ready = replace(b.get("11"), status="ready")  # even if it looked ready
    assert (
        work_backlog.try_claim(b, ready, _owner("pod-b", "rb"), lambda t: True) is None
    )
    # The claim expires: B takes it over.
    _dead_pod(gh, dead, time.time() - 1)
    assert claims_b.stale(Claim(owner=dead, step="start", expires=time.time() - 1))
    assert claims_b.read() is None
    assert work_backlog.in_flight(b) == []
    taken = work_backlog.try_claim(b, ready, _owner("pod-b", "rb"), lambda t: True)
    assert taken is not None
    assert [c["owner"] for c in _claims(gh, 11)] == [_owner("pod-b", "rb")]
