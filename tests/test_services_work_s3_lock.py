"""The s3 admission lease (work_s3_lock) against FakeS3: create, wait,
take over, release, carry recent admits, probe If-Match. A list cell is
the clock; `pause` fakes move it. No network, no boto3."""

from __future__ import annotations

import json

import pytest
from fake_s3 import FakeS3

from hive_cli.config.work import S3StoreConfig
from hive_cli.core.errors import HiveError
from hive_cli.services import work_s3, work_s3_lock
from hive_cli.services.work_s3_lock import Admitted, S3AdmissionLock

KEY = "hive/.hive-admission/acme--widgets.json"
T0 = 1_000_000.0


def _cfg() -> S3StoreConfig:
    return S3StoreConfig(bucket="b", prefix="hive/")


class Clock:
    def __init__(self, now: float = T0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advancing(self, seconds: float = 2.0):
        """A `pause` that lets time pass and never stops the wait."""
        calls = []

        def pause(wait: float) -> bool:
            calls.append(wait)
            self.now += seconds
            return False

        pause.calls = calls
        return pause


def _lock(s3, holder, clock, pause=None) -> S3AdmissionLock:
    return S3AdmissionLock(
        s3, "b", KEY, holder=holder, clock=clock, pause=pause or clock.advancing()
    )


def _body(s3) -> dict:
    return json.loads(s3.objects[("b", KEY)])


def test_the_first_acquire_creates_the_lease_with_if_none_match():
    s3, clock = FakeS3(), Clock()
    lease = _lock(s3, "pod-a", clock).acquire()
    assert lease is not None and lease.holder == "pod-a" and lease.recent == ()
    body = _body(s3)
    assert body["state"] == "held" and body["holder"] == "pod-a"
    assert body["expires"] == T0 + work_s3_lock.LEASE_TTL
    assert s3.puts == [{"Key": KEY, "IfNoneMatch": "*", "IfMatch": None}]
    assert lease.etag == s3.etag(KEY)


def test_a_live_lease_makes_another_host_wait_until_it_expires():
    s3, clock = FakeS3(), Clock()
    _lock(s3, "pod-a", clock).acquire()
    pause = clock.advancing(2.0)
    lease = _lock(s3, "pod-b", clock, pause).acquire()
    assert lease is not None and _body(s3)["holder"] == "pod-b"
    assert clock.now == T0 + work_s3_lock.LEASE_TTL  # expired at that moment
    assert len(pause.calls) == work_s3_lock.LEASE_TTL / 2
    assert all(p["IfNoneMatch"] or p["IfMatch"] for p in s3.puts)


def test_a_lease_that_never_expires_here_fails_after_the_wait():
    """A holder whose clock runs far ahead: B gives up with a HiveError."""
    s3, clock = FakeS3(), Clock()
    ahead = Clock(T0 + 10_000)
    _lock(s3, "pod-a", ahead).acquire()
    held = s3.objects[("b", KEY)]
    with pytest.raises(HiveError, match="still held by pod-a after 122s"):
        _lock(s3, "pod-b", clock, clock.advancing(2.0)).acquire()
    assert s3.objects[("b", KEY)] == held


def test_release_writes_free_with_if_match_and_the_next_host_takes_it():
    s3, clock = FakeS3(), Clock()
    a = _lock(s3, "pod-a", clock)
    lease = a.acquire()
    assert a.release(lease, [])
    assert _body(s3)["state"] == "free"
    assert s3.puts[-1]["IfMatch"] == lease.etag
    free = s3.etag(KEY)
    b_lease = _lock(s3, "pod-b", clock).acquire()
    assert b_lease is not None and _body(s3)["holder"] == "pod-b"
    assert s3.puts[-1]["IfMatch"] == free


def test_a_stale_lease_is_taken_over_and_the_old_holder_release_fails_quietly():
    s3, clock = FakeS3(), Clock()
    a = _lock(s3, "pod-a", clock)
    a_lease = a.acquire()
    clock.now += work_s3_lock.LEASE_TTL + 1
    b_lease = _lock(s3, "pod-b", clock).acquire()
    assert b_lease is not None
    assert a.release(a_lease, [Admitted("11", clock.now)]) is False
    body = _body(s3)
    assert body["state"] == "held" and body["holder"] == "pod-b"


def test_two_hosts_taking_over_one_stale_lease_one_wins():
    s3, clock = FakeS3(), Clock()
    _lock(s3, "pod-a", clock).acquire()
    clock.now += work_s3_lock.LEASE_TTL + 1
    c = _lock(s3, "pod-c", clock)
    fired = []

    def race(put):
        if put["IfMatch"] and not fired:  # B's takeover: C lands first
            fired.append(put)
            assert c.acquire() is not None

    s3.before_put = race
    pause = clock.advancing(0.0)
    b = _lock(s3, "pod-b", clock, lambda wait: (pause(wait), True)[1])
    assert b.acquire() is None  # it saw C's live lease and waited
    assert fired and pause.calls == [work_s3_lock.RETRY]
    assert _body(s3)["holder"] == "pod-c"


def test_admitted_tickets_carry_over_and_age_out():
    s3, clock = FakeS3(), Clock()
    a = _lock(s3, "pod-a", clock)
    a.release(a.acquire(), [Admitted("11", T0)])
    clock.now = T0 + 10
    b_lease = _lock(s3, "pod-b", clock).acquire()
    assert b_lease.recent == (Admitted("11", T0),)
    # B dies holding it: the stale lease's recent list is carried over too.
    clock.now += work_s3_lock.LEASE_TTL + 1
    c = _lock(s3, "pod-c", clock)
    c_lease = c.acquire()
    assert c_lease.recent == (Admitted("11", T0),)
    c.release(c_lease, [*c_lease.recent, Admitted("12", clock.now)])
    clock.now = T0 + work_s3_lock.RECENT + 1
    d_lease = _lock(s3, "pod-d", clock).acquire()
    assert [x.ticket for x in d_lease.recent] == ["12"]


def test_an_unreadable_lease_is_taken_over():
    s3, clock = FakeS3(), Clock()
    s3.objects[("b", KEY)] = b"not json"
    lease = _lock(s3, "pod-a", clock).acquire()
    assert lease is not None and _body(s3)["holder"] == "pod-a"


def test_a_stopping_loop_stops_waiting():
    s3, clock = FakeS3(), Clock()
    _lock(s3, "pod-a", clock).acquire()
    puts = len(s3.puts)
    assert _lock(s3, "pod-b", clock, lambda wait: True).acquire() is None
    assert len(s3.puts) == puts + 1  # only its create, refused


def test_a_lease_that_changes_hands_restarts_the_wait():
    s3, clock = FakeS3(), Clock()
    holders = iter(f"pod-{n}" for n in range(200))
    first = _lock(s3, next(holders), clock)
    leases = [first, first.acquire()]

    def pause(wait: float) -> bool:
        clock.now += 30  # every 30 s another host takes its turn
        lock, lease = leases
        lock.release(lease, [])
        nxt = _lock(s3, next(holders), clock)
        leases[:] = [nxt, nxt.acquire()]
        return clock.now > T0 + 600

    assert _lock(s3, "pod-b", clock, pause).acquire() is None  # no HiveError


@pytest.fixture
def cache(tmp_path):
    return tmp_path / "probes.json"


def test_the_if_match_probe_passes_on_an_honoring_bucket_and_is_cached(cache):
    s3 = FakeS3()
    assert work_s3_lock.probe_if_match(s3, _cfg(), cache) is None
    calls = len(s3.calls)
    assert work_s3_lock.probe_if_match(s3, _cfg(), cache) is None
    assert len(s3.calls) == calls
    endpoint = s3.meta.endpoint_url
    assert work_s3.probe_passes(cache) == {f"{endpoint}|b|if-match"}
    assert not [k for k in s3.keys() if ".hive-probe" in k]


@pytest.mark.parametrize(
    ("mode", "why"), [("ignore", "overwrote"), ("reject", "NotImplemented")]
)
def test_the_if_match_probe_names_why_for_ignore_and_reject(cache, mode, why):
    s3 = FakeS3(if_match=mode)
    reason = work_s3_lock.probe_if_match(s3, _cfg(), cache)
    assert reason is not None and why in reason
    assert not cache.exists() or work_s3.probe_passes(cache) == set()
    assert not [k for k in s3.keys() if ".hive-probe" in k]


def test_a_warm_none_match_cache_does_not_skip_the_if_match_probe(cache):
    s3 = FakeS3()
    cache.write_text(json.dumps([f"{s3.meta.endpoint_url}|b"]))
    assert work_s3_lock.probe_if_match(s3, _cfg(), cache) is None
    assert any(p["IfMatch"] for p in s3.puts)


def test_open_lock_warns_once_and_returns_none_without_if_match(cache, monkeypatch):
    s3 = FakeS3(if_match="reject")
    monkeypatch.setattr(work_s3, "make_client", lambda cfg, env: s3)
    monkeypatch.setattr(work_s3, "probe_cache", lambda: cache)
    seen: list[str] = []
    got = work_s3_lock.open_lock(
        _cfg(), {}, "acme--widgets", pause=lambda w: True, warn=seen.append
    )
    assert got is None
    assert len(seen) == 1 and "If-Match" in seen[0] and "--max" in seen[0]
    monkeypatch.setattr(work_s3, "make_client", lambda cfg, env: FakeS3())
    lock = work_s3_lock.open_lock(
        _cfg(), {}, "acme--widgets", pause=lambda w: True, warn=seen.append
    )
    assert lock is not None and lock.key == KEY and len(seen) == 1


def test_a_conflicting_write_is_a_lost_race_and_retried():
    """S3 answers concurrent conditional writes with 409: try again."""
    s3, clock = FakeS3(), Clock()
    s3.faults = [(409, "ConditionalRequestConflict")]
    pause = clock.advancing()
    lease = _lock(s3, "pod-a", clock, pause).acquire()
    assert lease is not None and _body(s3)["holder"] == "pod-a"
    assert s3.faults == [] and len(pause.calls) == 1


def test_a_probe_that_cannot_tell_raises_and_caches_nothing(cache, monkeypatch):
    """A 503 says nothing about If-Match: no lock-less fallback, no warning."""
    s3 = FakeS3()
    s3.faults = [(503, "SlowDown")]
    monkeypatch.setattr(work_s3, "make_client", lambda cfg, env: s3)
    monkeypatch.setattr(work_s3, "probe_cache", lambda: cache)
    seen: list[str] = []
    with pytest.raises(HiveError, match="could not probe s3://b for If-Match"):
        work_s3_lock.open_lock(_cfg(), {}, "x", pause=lambda w: True, warn=seen.append)
    assert seen == [] and work_s3.probe_passes(cache) == set()
    assert not [k for k in s3.keys() if ".hive-probe" in k]
    lock = work_s3_lock.open_lock(
        _cfg(), {}, "x", pause=lambda w: True, warn=seen.append
    )
    assert lock is not None and seen == []


def test_a_bare_400_on_if_match_counts_as_not_honored(cache):
    s3 = FakeS3()
    s3.faults = [(400, "BadRequest")]
    reason = work_s3_lock.probe_if_match(s3, _cfg(), cache)
    assert reason is not None and "HTTP 400" in reason


def test_renew_extends_the_lease_and_fails_once_it_is_taken_over():
    s3, clock = FakeS3(), Clock()
    a = _lock(s3, "pod-a", clock)
    lease = a.acquire()
    assert lease.renew_at == T0 + work_s3_lock.LEASE_TTL / 2
    clock.now += 70
    renewed = a.renew(lease, [Admitted("11", clock.now)])
    assert renewed is not None and renewed.etag == s3.etag(KEY)
    body = _body(s3)
    assert body["expires"] == clock.now + work_s3_lock.LEASE_TTL
    assert body["recent"] == [{"ticket": "11", "at": clock.now}]
    clock.now += work_s3_lock.LEASE_TTL + 1
    assert _lock(s3, "pod-b", clock).acquire() is not None
    assert a.renew(renewed, []) is None
    assert _body(s3)["holder"] == "pod-b"


TRANSIENT = [
    "RequestTimeout",
    "SlowDown",
    "InternalError",
    "ServiceUnavailable",
    "Throttling",
    "ThrottlingException",
    "RequestTimeTooSkewed",
]


@pytest.mark.parametrize("code", TRANSIENT)
@pytest.mark.parametrize(
    "before", [[], [(412, "PreconditionFailed")]], ids=["wrong-etag", "right-etag"]
)
def test_a_transient_400_in_the_probe_cannot_tell_and_raises(cache, code, before):
    """Some stores send a timeout or throttling as a 400: that says nothing
    about If-Match, so the probe must not fall back to running unlocked."""
    s3 = FakeS3()
    s3.faults = [*before, (400, code)]
    with pytest.raises(HiveError, match="could not probe s3://b for If-Match"):
        work_s3_lock.probe_if_match(s3, _cfg(), cache)
    assert work_s3.probe_passes(cache) == set()


def test_record_lists_the_new_admit_and_extends_the_lease():
    s3, clock = FakeS3(), Clock()
    a = _lock(s3, "pod-a", clock)
    lease = a.acquire()
    clock.now += 10
    got = a.record(lease, [Admitted("11", clock.now)])
    assert got is not None and got.etag == s3.etag(KEY)
    assert got.renew_at == clock.now + work_s3_lock.LEASE_TTL / 2
    body = _body(s3)
    assert body["state"] == "held" and body["holder"] == "pod-a"
    assert body["expires"] == clock.now + work_s3_lock.LEASE_TTL
    assert body["recent"] == [{"ticket": "11", "at": clock.now}]
    assert s3.puts[-1]["IfMatch"] == lease.etag


@pytest.mark.parametrize("fault", [(412, "PreconditionFailed"), (500, "InternalError")])
def test_record_is_none_when_the_write_is_not_confirmed(fault):
    s3, clock = FakeS3(), Clock()
    a = _lock(s3, "pod-a", clock)
    lease = a.acquire()
    s3.faults = [fault]
    assert a.record(lease, [Admitted("11", clock.now)]) is None
