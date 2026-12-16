"""Claims on GitHub, against a fake GitHub (no network)."""

from __future__ import annotations

from dataclasses import replace

import pytest
from gh_fake import install

from hive_cli.core.errors import HiveError
from hive_cli.services import work_github as wg
from hive_cli.services import work_github_claims as wc
from hive_cli.services import work_local
from hive_cli.work import comments
from hive_cli.work.ports import Claim, ClaimTaken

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


# ---------------------------------------------------------------------------
# Claims by owner: a fresh process finds its own claim comment
# ---------------------------------------------------------------------------


def test_a_fresh_instance_renews_and_releases_by_owner(gh):
    claim = _claims().acquire("box:42:r1", "start", 60)
    other = _claims(Clock(1010.0))
    renewed = other.renew(claim, 60, step="implement")
    assert renewed.expires == 1070.0
    assert _claim_markers(gh)[0]["step"] == "implement"
    _claims().release(renewed)
    assert _claim_markers(gh) == [{}]
    assert gh.count("POST", "/comments$") == 1


def test_acquire_by_the_holder_extends_in_place(gh):
    _claims().acquire("box:42:r1", "start", 60)
    again = _claims(Clock(1030.0)).acquire("box:42:r1", "start", 60)
    assert again.expires == 1090.0
    (data,) = _claim_markers(gh)
    assert data["expires"] == 1090.0
    assert gh.count("POST", "/comments$") == 1


def test_hand_over_from_a_fresh_instance_moves_the_claim(gh):
    claim = _claims().acquire("box:42:r1", "start", 60)
    mine = _claims().hand_over(claim, "box:chat:abc", "plan", 600, {"mode": "chat"})
    assert mine.owner == "box:chat:abc" and mine.extra["mode"] == "chat"
    assert [d["owner"] for d in _claim_markers(gh)] == ["box:chat:abc"]
    assert _claims().read().owner == "box:chat:abc"
    renewed = _claims(Clock(1100.0)).renew(mine, 60)
    assert renewed.owner == "box:chat:abc"


def test_hand_over_refuses_another_owners_claim(gh):
    _claims().acquire("other:1:r0", "start", 60)
    mine = Claim(owner="box:42:r1", step="start", expires=1060.0)
    with pytest.raises(ClaimTaken, match="held by other:1:r0"):
        _claims().hand_over(mine, "box:chat:abc", "plan", 600, {})
    assert [d["owner"] for d in _claim_markers(gh)] == ["other:1:r0"]


def test_two_hand_overs_racing_one_wins(gh, monkeypatch):
    """B posts between A's check and A's post: exactly one wins, and the
    loser's comment is gone."""
    claim = _claims().acquire("box:chat:t1", "plan", 600)
    a, b = _claims(), _claims()
    real_create = wg.Comments.create
    calls = []

    def create(self, number, body):
        calls.append(body)
        if len(calls) == 1:
            monkeypatch.setattr(wg.Comments, "create", real_create)
            b.hand_over(claim, "box:2:release", "plan", 60, {})  # B first
        return real_create(self, number, body)

    monkeypatch.setattr(wg.Comments, "create", create)
    with pytest.raises(ClaimTaken):
        a.hand_over(claim, "box:1:done", "plan", 60, {})
    assert [d["owner"] for d in _claim_markers(gh)] == ["box:2:release"]


def test_hand_over_of_an_expired_unreplaced_chat_claim_works(gh):
    claim = _claims().acquire("box:chat:abc", "plan", 60)
    late = _claims(Clock(5000.0))
    mine = late.hand_over(claim, "box:9:done", "plan", 60, {})
    assert mine.owner == "box:9:done"
    assert [d["owner"] for d in _claim_markers(gh)] == ["box:9:done"]


def test_release_by_a_fresh_instance_never_touches_another_owner(gh):
    _claims().acquire("a:1:ra", "start", 60)
    before = gh.bodies(7)
    _claims().release(Claim(owner="b:1:rb", step="start", expires=0.0))
    assert gh.bodies(7) == before


def test_a_chat_claim_on_another_host_is_stale_only_by_expiry(gh):
    _claims(host="laptop").acquire("laptop:chat:abc", "plan", 600)
    here = _claims(host="box", alive=lambda pid: False)
    held = here.read()
    assert held.owner == "laptop:chat:abc" and not here.stale(held)
    assert _claims(Clock(2000.0), host="box").stale(held)


def test_a_released_claim_is_not_found_by_owner(gh):
    claims = _claims()
    claim = claims.acquire("box:42:r1", "start", 60)
    claims.release(claim)
    fresh = _claims()
    with pytest.raises(HiveError, match="holds no claim comment"):
        fresh.renew(claim, 60)


def test_a_late_hand_over_after_the_take_was_consumed_and_released_loses(
    gh, monkeypatch
):
    """`done` and `release` both read the chat claim; `release` hands it
    over, tidies up and releases before `done` posts: `done` must lose."""
    claim = _claims().acquire("box:chat:t1", "plan", 600)
    real_create = wg.Comments.create
    calls = []

    def create(self, number, body):
        calls.append(body)
        if len(calls) == 1:
            monkeypatch.setattr(wg.Comments, "create", real_create)
            rel = _claims()
            mine = rel.hand_over(claim, "box:2:release", "plan", 60, {})
            rel.release(mine)  # release is over before done posts
        return real_create(self, number, body)

    monkeypatch.setattr(wg.Comments, "create", create)
    with pytest.raises(ClaimTaken, match="handed over meanwhile"):
        _claims().hand_over(claim, "box:1:done", "plan", 60, {})
    assert _claim_markers(gh) == [{}]
    assert _claims().read() is None


def test_a_release_keeps_naming_a_replaced_claim_it_could_not_delete(gh, monkeypatch):
    """The hand-over won but GitHub refused to delete the chat's comment;
    then the new owner released. The chat's claim must stay dead, and a
    later release that can delete it tidies up."""
    claim = _claims().acquire("box:chat:t1", "plan", 600)
    chat_id = gh.comments[7][0]["id"]
    real_delete = wg.Comments.delete
    broken = {"on": True}

    def delete(self, cid):
        if broken["on"] and cid == chat_id:
            raise wg.GhError("GitHub failed", 502)
        return real_delete(self, cid)

    monkeypatch.setattr(wg.Comments, "delete", delete)
    mine = _claims().hand_over(claim, "box:2:release", "plan", 60, {})
    _claims().release(mine)
    assert _claims().read() is None  # not the chat's old claim again
    assert len(gh.comments[7]) == 2
    with pytest.raises(ClaimTaken):  # the take was consumed
        _claims().hand_over(claim, "box:1:done", "plan", 60, {})
    broken["on"] = False
    fresh = _claims().acquire("box:3:run", "start", 60)
    _claims().release(fresh)
    assert _claim_markers(gh) == [{}]


# --- retake: our claim expired while the machine slept


def test_retake_extends_an_expired_unreplaced_claim(gh):
    clock = Clock()
    claims = _claims(clock, sleep=lambda s: None)
    claim = claims.acquire("box:42:r1", "implement", 60)
    clock.now += 3600
    back = claims.retake(claim, 60)
    assert back.expires == clock.now + 60 and back.owner == "box:42:r1"
    (data,) = _claim_markers(gh)
    assert data["expires"] == clock.now + 60


def test_retake_refuses_a_replaced_claim(gh):
    clock = Clock()
    claims = _claims(clock, sleep=lambda s: None)
    claim = claims.acquire("box:42:r1", "implement", 60)
    clock.now = 5000.0
    _claims(Clock(5000.0)).acquire("other:1:r0", "start", 60)
    with pytest.raises(ClaimTaken, match="other:1:r0"):
        claims.retake(claim, 60)


def test_retake_refuses_when_a_rival_posts_during_the_wait(gh):
    """A rival read our claim as expired before our edit, and posts a claim
    that replaces it while we wait: it wins."""
    clock = Clock()
    claims = _claims(clock, sleep=lambda s: None)
    claim = claims.acquire("box:42:r1", "implement", 60)
    ours = claims._ids["box:42:r1"]
    clock.now += 3600
    theirs = work_local.new_claim(
        "other:1:r0", "start", clock.now + 60, lambda p: STARTED
    )
    theirs = replace(theirs, extra={"replaces": str(ours)})

    def rival_posts(seconds):
        wg.Comments(wg.Gh(), REPO).create(7, wc.claim_body(theirs))

    claims.sleep = rival_posts
    with pytest.raises(ClaimTaken, match="other:1:r0"):
        claims.retake(claim, 60)


def test_retake_refuses_a_released_claim(gh):
    clock = Clock()
    claims = _claims(clock, sleep=lambda s: None)
    claim = claims.acquire("box:42:r1", "implement", 60)
    claims.release(claim)
    clock.now += 3600
    with pytest.raises(ClaimTaken):
        _claims(clock, sleep=lambda s: None).retake(claim, 60)


def test_retake_retries_while_github_is_unreachable_after_a_wake(gh, monkeypatch):
    clock = Clock()
    waits: list[float] = []
    claims = _claims(clock, sleep=waits.append)
    claim = claims.acquire("box:42:r1", "implement", 60)
    clock.now += 3600
    real_list = wg.Comments.list
    down = {"left": 2}

    def flaky(self, number):
        if down["left"]:
            down["left"] -= 1
            raise wg.GhError("could not resolve host: api.github.com")
        return real_list(self, number)

    monkeypatch.setattr(wg.Comments, "list", flaky)
    assert claims.retake(claim, 60).expires == clock.now + 60
    assert waits[:2] == list(wc.RETAKE_WAITS[:2])


def test_retake_fails_closed_when_github_stays_down(gh, monkeypatch):
    claims = _claims(sleep=lambda s: None)
    claim = claims.acquire("box:42:r1", "implement", 60)

    def down(self, number):
        raise wg.GhError("could not resolve host: api.github.com")

    monkeypatch.setattr(wg.Comments, "list", down)
    with pytest.raises(HiveError, match="could not take this ticket's claim back"):
        claims.retake(claim, 60)


def test_retake_refuses_when_a_rival_took_and_released_it_during_the_wait(gh):
    """The rival's takeover deleted our comment, and its release names no
    replaced claim: ours is gone, so it is not ours to extend."""
    clock = Clock()
    claims = _claims(clock, sleep=lambda s: None)
    claim = claims.acquire("box:42:r1", "implement", 60)
    clock.now += 3600

    def rival_takes_and_releases(seconds):
        rival = _claims(Clock(clock.now + 1000))  # sees ours expired
        taken = rival.acquire("other:1:r0", "start", 60)
        rival.release(taken)

    claims.sleep = rival_takes_and_releases
    with pytest.raises(ClaimTaken, match="held by nobody"):
        claims.retake(claim, 60)


def test_held_shows_a_dead_runners_claim_with_its_session(gh):
    """`read()` hides it; a resume needs its step and session (and an
    expired take's marks)."""
    claims = _claims()
    claim = claims.acquire("box:42:r1", "implement", 60)
    claims.renew(claim, 60, session_id="sess-a")
    dead = _claims(alive=lambda pid: False)
    assert dead.read() is None
    held = dead.held()
    assert (held.owner, held.step, held.session_id) == (
        "box:42:r1",
        "implement",
        "sess-a",
    )
    late = _claims(Clock(5000.0))
    assert late.read() is None and late.held().owner == "box:42:r1"


def test_held_is_none_after_a_release_and_the_new_claim_after_a_takeover(gh):
    claims = _claims()
    claims.release(claims.acquire("box:42:r1", "start", 60))
    assert _claims().held() is None
    _claims().acquire("other:1:r0", "implement", 60)
    late = _claims(Clock(5000.0))
    late.acquire("box:43:r2", "start", 60)
    assert late.held().owner == "box:43:r2"


def test_a_dead_runner_of_this_mac_is_stale_after_a_rename(gh, renamed_mac):
    """Ticket local:27: no `host` given, the claim names the Mac by its old
    gethostname()."""
    _claims(host=None).acquire("mac.local:999999:r", "plan", 600)
    here = _claims(host=None, alive=lambda pid: False)
    held = here.held()  # read() shows only live claims
    assert held is not None and here.stale(held) and here.read() is None
