"""Claims on GitHub, against a fake GitHub (no network)."""

from __future__ import annotations

import pytest
from gh_fake import install

from hive_cli.core.errors import HiveError
from hive_cli.services import work_github as wg
from hive_cli.services import work_github_claims as wc
from hive_cli.services import work_local
from hive_cli.work import comments

REPO = "acme/widgets"
STARTED = "Mon Dec 10 09:00:00 2026"


@pytest.fixture
def gh(monkeypatch):
    return install(monkeypatch)


class Clock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def _claims(clock=None, **kw):
    kw.setdefault("host", "box")
    kw.setdefault("alive", lambda pid: True)
    kw.setdefault("started", lambda pid: STARTED)
    return wc.GitHubClaims(wg.Gh(), REPO, 7, clock or Clock(), **kw)


def _claim_markers(gh) -> list:
    return [
        comments.read_marker(b)[1]
        for b in gh.bodies(7)
        if b.startswith("<!-- hive:claim")
    ]


def test_acquire_writes_a_marker_comment_with_host_pid_and_start(gh):
    claim = _claims().acquire("box:42:r1", "start", 60)
    (data,) = _claim_markers(gh)
    assert data["owner"] == "box:42:r1" and data["started"] == STARTED
    assert claim.expires == 1060.0


def test_a_live_claim_blocks_another_owner(gh):
    _claims().acquire("other:1:r0", "implement", 60)
    with pytest.raises(HiveError, match="claimed by other:1:r0"):
        _claims().acquire("box:42:r1", "start", 60)


def test_an_expired_claim_is_replaced_and_one_comment_remains(gh):
    _claims().acquire("other:1:r0", "implement", 60)
    late = _claims(Clock(5000.0))
    late.acquire("box:42:r1", "start", 60)
    assert [d["owner"] for d in _claim_markers(gh)] == ["box:42:r1"]
    assert late.read().owner == "box:42:r1"


def test_two_runners_taking_over_the_same_dead_claim_one_wins(gh, monkeypatch):
    """Both see the dead claim, both post; the oldest live comment wins,
    even when the winner already read back before the loser posted."""
    _claims().acquire("dead:1:r0", "implement", 60)
    a, b = _claims(Clock(5000.0)), _claims(Clock(5000.0))
    real_create = wg.Comments.create
    calls = []

    def create(self, number, body):
        calls.append(body)
        if len(calls) == 1:
            # A posts; before A reads back, B has seen the same dead claim.
            monkeypatch.setattr(wg.Comments, "create", real_create)
            got = real_create(self, number, body)
            assert b._live(b._all())[0][1].owner == "a:1:ra"  # a is live now
            return got
        return real_create(self, number, body)

    monkeypatch.setattr(wg.Comments, "create", create)
    a.acquire("a:1:ra", "start", 60)
    with pytest.raises(HiveError, match="claimed by a:1:ra"):
        b.acquire("b:1:rb", "start", 60)
    assert [d["owner"] for d in _claim_markers(gh)] == ["a:1:ra"]


def test_a_later_post_loses_and_deletes_its_comment(gh, monkeypatch):
    """B read before A posted, so B posts too; B's comment is newer: B loses."""
    _claims().acquire("dead:1:r0", "implement", 60)
    b = _claims(Clock(5000.0))
    real_create = wg.Comments.create
    theirs = work_local.new_claim("a:1:ra", "start", 5060.0, lambda pid: STARTED)

    def racing_create(self, number, body):
        real_create(self, number, wc.claim_body(theirs))  # A posts first
        return real_create(self, number, body)

    monkeypatch.setattr(wg.Comments, "create", racing_create)
    with pytest.raises(HiveError, match="lost the race .* to a:1:ra"):
        b.acquire("b:1:rb", "start", 60)
    assert [d["owner"] for d in _claim_markers(gh)][-1] == "a:1:ra"
    assert "b:1:rb" not in [d.get("owner") for d in _claim_markers(gh)]


def test_renew_edits_in_place_and_release_frees_it(gh):
    claims = _claims()
    claim = claims.acquire("box:42:r1", "start", 60)
    claim = claims.renew(claim, 60, step="implement", session_id="s1")
    assert claims.read().session_id == "s1"
    claims.release(claim)
    assert claims.read() is None
    assert len(gh.bodies(7)) == 1


def test_renew_through_an_outage_keeps_the_confirmed_expiry(gh):
    clock = Clock()
    claims = _claims(clock)
    claim = claims.acquire("box:42:r1", "start", 60)
    cid = gh.comments[7][0]["id"]
    gh.fail_next[("GET", f"repos/{REPO}/issues/comments/{cid}")] = 502
    kept = claims.renew(claim, 60)
    assert kept.expires == 1060.0  # not extended: nothing was confirmed
    clock.now = 2000.0
    with pytest.raises(HiveError, match="expired before it was renewed"):
        claims.renew(kept, 60)  # never revived, and GitHub is not even asked
    assert gh.count("PATCH", ".") == 0


def test_expiry_during_the_renewal_stops_the_run(gh, monkeypatch):
    clock = Clock()
    claims = _claims(clock)
    claim = claims.acquire("box:42:r1", "start", 60)
    real_edit = wg.Comments.edit

    def slow_edit(self, cid, body):
        clock.now = 1100.0  # the PATCH returned after our lease ended
        return real_edit(self, cid, body)

    monkeypatch.setattr(wg.Comments, "edit", slow_edit)
    with pytest.raises(HiveError, match="expired while it was renewed"):
        claims.renew(claim, 60)


def test_a_get_that_ends_after_the_deadline_sends_no_extension(gh, monkeypatch):
    clock = Clock()
    claims = _claims(clock)
    claim = claims.acquire("box:42:r1", "start", 60)
    real_get = wg.Comments.get

    def slow_get(self, cid):
        clock.now = 1100.0  # the GET returned after our lease ended
        return real_get(self, cid)

    monkeypatch.setattr(wg.Comments, "get", slow_get)
    with pytest.raises(HiveError, match="expired while it was renewed"):
        claims.renew(claim, 60)
    assert gh.count("PATCH", ".") == 0


def test_a_takeover_names_the_claims_it_replaces(gh):
    _claims().acquire("dead:1:r0", "implement", 60)
    dead_id = gh.comments[7][0]["id"]
    _claims(Clock(5000.0)).acquire("b:1:rb", "start", 60)
    (data,) = _claim_markers(gh)
    assert data["extra"]["replaces"] == str(dead_id)


def test_a_late_renewal_cannot_revive_a_replaced_claim(gh):
    """A's PATCH lands after B replaced A but before B tidied up: A's claim
    looks live and oldest, yet a third runner still sees B as the holder."""
    a_clock = Clock()
    a = _claims(a_clock)
    a_claim = a.acquire("a:1:ra", "start", 60)
    a_comment = dict(gh.comments[7][0])
    b = _claims(Clock(5000.0))
    b.acquire("b:1:rb", "start", 60)
    gh.comments[7].insert(0, a_comment)  # B's delete of A had not landed yet
    revived = wc.claim_body(
        work_local.new_claim("a:1:ra", "start", 9e9, lambda pid: STARTED)
    )
    a_comment["body"] = revived  # A's late PATCH: a fresh expiry
    c = _claims(Clock(5000.0))
    assert c.read().owner == "b:1:rb"
    with pytest.raises(HiveError, match="claimed by b:1:rb"):
        c.acquire("c:1:rc", "start", 60)
    a_clock.now = 1010.0  # A, still inside its own lease, learns it lost
    with pytest.raises(HiveError, match="taken over by b:1:rb"):
        a.renew(a_claim, 60)


def test_renew_stops_when_the_comment_is_gone_or_taken(gh):
    claims = _claims()
    claim = claims.acquire("box:42:r1", "start", 60)
    gh.comments[7].clear()
    with pytest.raises(HiveError, match="claim comment is gone"):
        claims.renew(claim, 60)
    claims = _claims()
    claim = claims.acquire("box:42:r1", "start", 60)
    body = gh.comments[7][0]["body"].replace("box:42:r1", "other:9:r9")
    gh.comments[7][0]["body"] = body
    with pytest.raises(HiveError, match="taken over by other:9:r9"):
        claims.renew(claim, 60)


def test_claims_of_other_accounts_are_ignored(gh):
    fake = work_local.new_claim("evil:1:r0", "x", 9e9, lambda pid: None)
    gh._new_comment(7, wc.claim_body(fake), user={"login": "m", "id": 666})
    claims = _claims()
    claims.acquire("box:42:r1", "start", 60)
    assert claims.read().owner == "box:42:r1"


def test_read_back_waits_for_a_list_that_lags(gh, monkeypatch):
    real_list = wg.Comments.list
    reads = []

    def lagging(self, number):
        reads.append(1)
        return [] if len(reads) == 2 else real_list(self, number)  # 2nd lags

    monkeypatch.setattr(wg.Comments, "list", lagging)
    slept: list[float] = []
    claims = _claims(sleep=slept.append)
    assert claims.acquire("box:42:r1", "start", 60).owner == "box:42:r1"
    assert slept == [1.0]


def test_read_back_that_never_shows_our_claim_fails_closed(gh):
    """Two runners whose lists never show their posts: neither may start."""
    gh.hide_comments = True
    for owner in ("a:1:ra", "b:1:rb"):
        with pytest.raises(HiveError, match="did not show this run's claim"):
            _claims(sleep=lambda s: None).acquire(owner, "start", 60)
    assert gh.comments.get(7, []) == []  # both deleted their posts
