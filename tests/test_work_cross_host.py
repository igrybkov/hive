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
from fake_s3 import FakeS3
from gh_fake import install

from hive_cli.config import reset_settings
from hive_cli.services import (
    work_backlog,
    work_github_backlog,
    work_github_states,
    work_pick,
    work_s3_lock,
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


def _host(
    repo, name: str, lock=None, clock=time.time
) -> work_github_backlog.GitHubBacklog:
    """One pod's backlog: its own clients and its own host name; `lock`:
    its admission lease (an S3AdmissionLock on a shared FakeS3)."""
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
        clock=clock,
        **({"lock": lambda: lock} if lock is not None else {}),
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


# ---------------------------------------------------------------------------
# The admission lease (s3 store) across pods
# ---------------------------------------------------------------------------

LEASE = "hive/.hive-admission/acme--widgets.json"


def _lease(s3, holder: str, clock=time.time, pause=lambda wait: False):
    return work_s3_lock.S3AdmissionLock(
        s3, "b", LEASE, holder=holder, clock=clock, pause=pause
    )


def _owner_of(host: str):
    return lambda run_id: _owner(host, run_id)


def _pods(repo, gh, lock: bool, clock=time.time):
    """Pod A claims issue 11 under its admission; the search still shows 11
    as ready (it lags). Returns pod B."""
    gh.add_issue(12, "Next one", labels=["hive:ready"])
    s3 = FakeS3()
    a_lock = _lease(s3, "pod-a", clock) if lock else None
    b_lock = _lease(s3, "pod-b", clock) if lock else None
    a = _host(repo, "pod-a", a_lock, clock)
    with a.admission():
        a.refresh()
        assert work_backlog.in_flight(a) == []
        got = work_backlog.claim_next(a, owner_of=_owner_of("pod-a"))
        assert got is not None and got.ticket.id == "11"
    gh.search_lag[11] = ["hive:ready"]
    return _host(repo, "pod-b", b_lock, clock), s3


def test_under_the_lease_a_lagging_search_does_not_let_a_second_pod_overshoot(repo, gh):
    b, _ = _pods(repo, gh, lock=True)
    with b.admission():
        b.refresh()
        assert [t.id for t in work_backlog.in_flight(b)] == ["11"]  # --max 1: full


def test_without_the_lease_the_same_lag_counts_nothing(repo, gh):
    """Why the lease lists recent admits: the search alone misses 11."""
    b, _ = _pods(repo, gh, lock=False)
    with b.admission():
        b.refresh()
        assert work_backlog.in_flight(b) == []


def test_admission_waits_for_the_other_pods_lease(repo, gh):
    import contextlib

    s3 = FakeS3()
    a = _host(repo, "pod-a", _lease(s3, "pod-a"))
    stack = contextlib.ExitStack()
    stack.enter_context(a.admission())
    pauses = []

    def pause(wait):
        pauses.append(wait)
        stack.close()  # A's pass ends while B waits
        return False

    b = _host(repo, "pod-b", _lease(s3, "pod-b", pause=pause))
    with b.admission():
        assert b"pod-b" in s3.objects[("b", LEASE)]
    assert pauses == [work_s3_lock.RETRY]


def test_a_running_ticket_stays_counted_long_after_it_was_admitted(repo, gh):
    """Not five minutes, not one page: until a pass sees it end."""
    now = [time.time()]
    b, _ = _pods(repo, gh, lock=True, clock=lambda: now[0])
    now[0] += 3600
    for _ in range(2):  # B's passes keep it listed while it runs
        with b.admission():
            b.refresh()
            assert [t.id for t in work_backlog.in_flight(b)] == ["11"]


def test_recent_tickets_stop_costing_reads_once_seen_ended(repo, gh):
    b, s3 = _pods(repo, gh, lock=True)
    gh.unlabel(11, "hive:in-progress", "octo")  # its run ended
    gh.label(11, "hive:ready", "octo")
    with b.admission():
        b.refresh()
        assert work_backlog.in_flight(b) == []  # read live: ended
    assert b'"recent": []' in s3.objects[("b", LEASE)]
    before = gh.count("GET", r"issues/11$")
    with b.admission():
        b.refresh()
        assert work_backlog.in_flight(b) == []
    assert gh.count("GET", r"issues/11$") == before


def test_a_pass_that_outlives_its_lease_claims_nothing_more(repo, gh):
    gh.add_issue(12, "Next one", labels=["hive:ready"])
    now = [time.time()]
    s3 = FakeS3()
    a = _host(repo, "pod-a", _lease(s3, "pod-a", lambda: now[0]), lambda: now[0])
    seen: list[str] = []
    a.warn = seen.append
    with a.admission():
        a.refresh()
        now[0] += work_s3_lock.LEASE_TTL + 1  # slow GitHub calls
        assert _lease(s3, "pod-b", lambda: now[0]).acquire() is not None
        assert work_backlog.claim_next(a, owner_of=_owner_of("pod-a")) is None
    assert _claims(gh, 11) == [] and _claims(gh, 12) == []
    assert len(seen) == 1 and "expired" in seen[0]  # no second warning
    assert b"pod-b" in s3.objects[("b", LEASE)]


def test_a_long_pass_renews_its_lease_before_claiming(repo, gh):
    import json

    now = [time.time()]
    s3 = FakeS3()
    a = _host(repo, "pod-a", _lease(s3, "pod-a", lambda: now[0]), lambda: now[0])
    with a.admission():
        a.refresh()
        now[0] += work_s3_lock.LEASE_TTL / 2 + 1
        assert work_backlog.claim_next(a, owner_of=_owner_of("pod-a")) is not None
        body = json.loads(s3.objects[("b", LEASE)])
        assert body["expires"] == now[0] + work_s3_lock.LEASE_TTL
    assert json.loads(s3.objects[("b", LEASE)])["state"] == "free"


def test_set_status_outside_admission_records_nothing(repo, gh):
    s3 = FakeS3()
    a = _host(repo, "pod-a", _lease(s3, "pod-a"))
    a.set_status("11", "in-progress")
    with a.admission():
        pass
    assert b'"recent": []' in s3.objects[("b", LEASE)]


def test_a_pod_without_a_lease_keeps_no_list_of_admits(repo, gh):
    """No lock (another store): set_status records nothing, pass after pass."""
    a = _host(repo, "pod-a")
    with a.admission():
        a.set_status("11", "in-progress")
    assert a._admitted == []


# ---------------------------------------------------------------------------
# Each admit is written to the lease before its run starts
# ---------------------------------------------------------------------------


def _recent(s3) -> tuple[str, list[str]]:
    import json

    body = json.loads(s3.objects[("b", LEASE)])
    return body["state"], [item["ticket"] for item in body["recent"]]


def test_an_admit_is_in_the_lease_before_its_run_starts(repo, gh):
    s3 = FakeS3()
    a = _host(repo, "pod-a", _lease(s3, "pod-a"))
    with a.admission():
        a.refresh()
        got = work_backlog.claim_next(a, owner_of=_owner_of("pod-a"))
        assert got is not None and got.ticket.id == "11"
        assert _recent(s3) == ("held", ["11"])  # before any release
    assert _recent(s3) == ("free", ["11"])


def test_a_loop_starts_a_run_only_once_its_admit_is_in_the_lease(repo, gh):
    from functools import partial

    s3 = FakeS3()
    a = _host(repo, "pod-a", _lease(s3, "pod-a"))
    at_start: list = []

    def start(claimed, cancel):
        work_backlog.unclaim(a, claimed)
        return "done"

    work_backlog.loop(
        a, 1, start, poll=0,
        on_start=lambda ticket: at_start.append(_recent(s3)),
        claim=partial(work_backlog.claim_next, owner_of=_owner_of("pod-a")),
    )  # fmt: skip
    assert at_start[0] == ("held", ["11"])


def _lost_before_the_record(repo, gh, s3, now) -> tuple:
    a = _host(repo, "pod-a", _lease(s3, "pod-a", lambda: now[0]), lambda: now[0])
    seen: list[str] = []
    a.warn = seen.append
    with a.admission():
        a.refresh()
        got = work_backlog.claim_next(a, owner_of=_owner_of("pod-a"))
    return got, seen


def _handed_back(gh) -> bool:
    labels = gh.labels(11)
    return "hive:ready" in labels and "hive:in-progress" not in labels


def test_a_takeover_before_the_admit_is_recorded_hands_the_claim_back(repo, gh):
    now = [time.time()]
    s3, fired = FakeS3(), []

    def takeover(put):  # A's claim took longer than the lease lives
        if put["Key"] == LEASE and put["IfMatch"] and not fired:
            fired.append(put)
            now[0] += work_s3_lock.LEASE_TTL + 1
            assert _lease(s3, "pod-b", lambda: now[0]).acquire() is not None

    s3.before_put = takeover
    got, seen = _lost_before_the_record(repo, gh, s3, now)
    assert got is None and fired
    assert _handed_back(gh) and _claims(gh, 11) == []
    assert len(seen) == 1 and "#11" in seen[0]
    assert b"pod-b" in s3.objects[("b", LEASE)]
    assert _recent(s3) == ("held", [])  # B's lease, untouched by A


def test_a_failed_record_hands_the_claim_back(repo, gh):
    s3 = FakeS3()
    real = s3.put_object

    def put_object(**kw):
        if kw["Key"] == LEASE and kw.get("IfMatch"):
            s3.faults = [(500, "InternalError")]
        return real(**kw)

    s3.put_object = put_object
    got, seen = _lost_before_the_record(repo, gh, s3, [time.time()])
    assert got is None
    assert _handed_back(gh) and _claims(gh, 11) == []
    assert len(seen) == 1


def test_next_starts_no_run_when_its_admit_cannot_be_recorded(repo, gh, monkeypatch):
    from hive_cli.agents.runners import RUNNERS
    from hive_cli.services import work_run

    s3 = FakeS3()
    a = _host(repo, "pod-a", _lease(s3, "pod-a"))
    started, lines = [], []
    monkeypatch.setattr(work_backlog, "ticket_source", lambda *args, **kw: a)
    monkeypatch.setattr(work_backlog, "_run_claimed", lambda *args: started.append(1))
    real = s3.put_object

    def put_object(**kw):
        if kw["Key"] == LEASE and kw.get("IfMatch"):
            s3.faults = [(500, "InternalError")]
        return real(**kw)

    s3.put_object = put_object
    opts = work_run.Options(runners=RUNNERS, headless=True, progress=lines.append)
    assert work_backlog.run_next(repo, opts, source="github") is None
    assert started == [] and _handed_back(gh) and _claims(gh, 11) == []
    assert not [line for line in lines if line.startswith("claimed")]


# ---------------------------------------------------------------------------
# A deleted issue in the lease's list
# ---------------------------------------------------------------------------


def test_a_deleted_issue_in_the_lease_list_is_dropped(repo, gh):
    s3 = FakeS3()
    first = _lease(s3, "pod-a")
    first.release(first.acquire(), [work_s3_lock.Admitted("99", time.time())])
    b = _host(repo, "pod-b", _lease(s3, "pod-b"))
    with b.admission():
        b.refresh()
        assert work_backlog.in_flight(b) == []
    assert _recent(s3) == ("free", [])


def test_a_failed_read_of_a_listed_issue_still_fails_the_pass(repo, gh):
    from hive_cli.core.errors import HiveError

    s3 = FakeS3()
    first = _lease(s3, "pod-a")
    first.release(first.acquire(), [work_s3_lock.Admitted("99", time.time())])
    gh.fail_next[("GET", f"repos/{REPO}/issues/99")] = 502
    b = _host(repo, "pod-b", _lease(s3, "pod-b"))
    with pytest.raises(HiveError), b.admission():
        b.refresh()
        work_backlog.in_flight(b)
    assert _recent(s3) == ("free", ["99"])
