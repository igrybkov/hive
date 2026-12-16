"""Local tickets, artifact store and claims."""

from __future__ import annotations

import os

import pytest

from hive_cli.core.errors import HiveError
from hive_cli.services import work_local
from hive_cli.services.work_local import LocalClaims, LocalStore, LocalTickets
from hive_cli.work.artifacts import Artifact, ArtifactMeta, Finding


class TestTickets:
    def test_create_get_status_list(self, tmp_path):
        src = LocalTickets(tmp_path / "tickets")
        first = src.create("Add login", "Users need it.", labels=("feature",))
        second = src.create("Fix bug", "Crash.")
        assert (first.id, first.ref, second.id) == ("1", "local:1", "2")
        assert src.get("1").labels == ("feature",)
        src.set_status("1", "in-progress")
        again = src.get("1")
        assert (again.status, again.body, again.labels) == (
            "in-progress",
            "Users need it.",
            ("feature",),
        )
        assert [t.id for t in src.list("ready")] == ["2"]

    def test_plain_markdown_without_frontmatter(self, tmp_path):
        (tmp_path / "idea.md").write_text("Just text.\n")
        ticket = LocalTickets(tmp_path).get("idea")
        assert (ticket.title, ticket.body, ticket.status) == (
            "idea",
            "Just text.",
            "ready",
        )

    def test_missing(self, tmp_path):
        with pytest.raises(HiveError, match="no local ticket"):
            LocalTickets(tmp_path).get("9")


def _artifact(step="implement", r=1, a=1, outcome="pass"):
    return Artifact(
        meta=ArtifactMeta(
            ticket="local:1",
            workflow="default",
            step=step,
            kind="agent",
            round=r,
            attempt=a,
            outcome=outcome,
            findings=[Finding(id="F1", path="a.py", severity="major", body="x")],
        ),
        body="## Summary\nDid it.\n",
    )


class TestStore:
    def test_put_all_and_log(self, tmp_path):
        store = LocalStore(tmp_path / "run")
        where = store.put(_artifact("verify/test", 2, 1), log="full log\n")
        assert where.endswith("verify/test/2-1.md")
        (back,) = store.all()
        assert back.meta.key == ("verify/test", 2, 1)
        assert back.meta.findings[0].id == "F1"
        assert back.body == "## Summary\nDid it.\n"
        assert store.log("verify/test", 2, 1) == "full log\n"

    def test_immutable(self, tmp_path):
        store = LocalStore(tmp_path)
        store.put(_artifact())
        with pytest.raises(FileExistsError):
            store.put(_artifact(outcome="fail"))

    def test_skips_unreadable_files(self, tmp_path):
        store = LocalStore(tmp_path)
        store.put(_artifact())
        (tmp_path / "junk").mkdir()
        (tmp_path / "junk" / "1-1.md").write_text("no frontmatter")
        assert len(store.all()) == 1


def _claims(tmp_path, **kw):
    """Claims on host "here" with fake process facts (no real `ps`)."""
    procs = kw.pop("procs", {})  # pid -> start time; missing: dead
    return LocalClaims(
        tmp_path,
        host="here",
        alive=lambda pid: pid in procs,
        started=lambda pid: procs.get(pid),
        **kw,
    )


class TestClaims:
    def test_acquire_conflict_expiry_takeover(self, tmp_path):
        now = [1000.0]
        claims = _claims(tmp_path, clock=lambda: now[0])
        mine = claims.acquire("a:1:r", "plan", ttl=60)
        with pytest.raises(HiveError, match="claimed by a:1:r"):
            claims.acquire("b:2:r", "plan", ttl=60)
        now[0] += 61
        theirs = claims.acquire("b:2:r", "plan", ttl=60)
        assert claims.read().owner == "b:2:r"
        with pytest.raises(HiveError, match="taken over"):
            claims.renew(mine, ttl=60)
        claims.release(mine)  # not ours any more: a no-op
        assert claims.read() == theirs

    def test_same_host_dead_pid_is_stale(self, tmp_path):
        procs = {10: "Mon Dec 7 09:00:00 2026", 20: "Thu Dec 10 09:00:00 2026"}
        claims = _claims(tmp_path, procs=procs)
        claims.acquire("here:10:r", "plan", ttl=600)
        assert claims.read().started == "Mon Dec 7 09:00:00 2026"
        with pytest.raises(HiveError, match="claimed by here:10:r"):
            claims.acquire("here:20:s", "plan", ttl=600)
        del procs[10]
        assert claims.acquire("here:20:s", "plan", ttl=600).owner == "here:20:s"

    def test_same_host_reused_pid_is_stale(self, tmp_path):
        procs = {10: "Mon Dec 7 09:00:00 2026", 20: "x"}
        claims = _claims(tmp_path, procs=procs)
        claims.acquire("here:10:r", "plan", ttl=600)
        procs[10] = "Thu Dec 10 08:00:00 2026"  # after a reboot, another process
        assert claims.acquire("here:20:s", "plan", ttl=600).owner == "here:20:s"

    def test_unknown_start_time_is_not_stale(self, tmp_path):
        procs = {10: "t0", 20: "x"}
        claims = _claims(tmp_path, procs=procs)
        claims.acquire("here:10:r", "plan", ttl=600)
        claims.alive = lambda pid: True
        claims.started = lambda pid: None  # ps timed out
        with pytest.raises(HiveError, match="claimed by here:10:r"):
            claims.acquire("here:20:s", "plan", ttl=600)

    def test_other_host_keeps_the_expiry_rule(self, tmp_path):
        claims = _claims(tmp_path, procs={20: "x"})
        claims.acquire("there:10:r", "plan", ttl=600)
        with pytest.raises(HiveError, match="claimed by there:10:r"):
            claims.acquire("here:20:s", "plan", ttl=600)

    def test_old_claim_without_start_time_uses_pid_liveness(self, tmp_path):
        procs = {10: "a", 20: "b"}
        claims = _claims(tmp_path, procs=procs)
        claims.path.write_text(
            '{"owner": "here:10:r", "step": "plan", "expires": 9999999999}'
        )
        with pytest.raises(HiveError):
            claims.acquire("here:20:s", "plan", ttl=600)
        del procs[10]
        assert claims.acquire("here:20:s", "plan", ttl=600).owner == "here:20:s"

    def test_renew_keeps_the_start_time(self, tmp_path):
        claims = _claims(tmp_path, procs={10: "t0"})
        claim = claims.acquire("here:10:r", "plan", ttl=60)
        assert claims.renew(claim, 60, step="build").started == "t0"
        assert claims.read().started == "t0"

    def test_renew_records_session_and_release(self, tmp_path):
        claims = _claims(tmp_path)
        claim = claims.acquire("a:1:r", "plan", ttl=60)
        claim = claims.renew(claim, ttl=60, step="implement", session_id="s-1")
        assert (claims.read().step, claims.read().session_id) == ("implement", "s-1")
        claims.release(claim)
        assert claims.read() is None

    def test_same_owner_can_reacquire(self, tmp_path):
        claims = LocalClaims(tmp_path)
        claims.acquire("a:1:r", "plan", ttl=60)
        assert claims.acquire("a:1:r", "plan", ttl=60).owner == "a:1:r"


def test_process_started_reads_ps():
    import os

    from hive_cli.services.work_local import process_started

    assert process_started(os.getpid())
    assert process_started(2**22 + 12345) is None


def test_ticket_keeps_its_workflow_across_status_changes(tmp_path):
    src = LocalTickets(tmp_path)
    src.create("A", "b")
    assert src.get("1").workflow is None
    src.set_status("1", "in-progress", workflow="t")
    src.set_status("1", "needs-input")
    assert (src.get("1").status, src.get("1").workflow) == ("needs-input", "t")


def test_claim_changes_are_serialized(tmp_path, monkeypatch):
    """B's acquire waits while A writes, then sees A's claim. Without the
    lock, B reads a missing or half-written file and takes the ticket too."""
    import threading

    a = _claims(tmp_path, procs={1: "t", 2: "t"})
    b = _claims(tmp_path, procs={1: "t", 2: "t"})
    writing, finish = threading.Event(), threading.Event()
    real_write = LocalClaims._write

    def slow_write(self, claim):
        if claim.owner.startswith("here:1:"):
            writing.set()
            finish.wait(10)
        real_write(self, claim)

    monkeypatch.setattr(LocalClaims, "_write", slow_write)
    out = {}

    def take(claims, owner):
        try:
            out[owner] = claims.acquire(owner, "start", ttl=600).owner
        except HiveError as exc:
            out[owner] = str(exc)

    first = threading.Thread(target=take, args=(a, "here:1:a"))
    first.start()
    assert writing.wait(10)
    second = threading.Thread(target=take, args=(b, "here:2:b"))
    second.start()
    second.join(0.3)
    assert second.is_alive()  # blocked on A's lock
    finish.set()
    first.join(10)
    second.join(10)
    assert out["here:1:a"] == "here:1:a"
    assert "claimed by here:1:a" in out["here:2:b"]


# --- a claim that expired while the machine slept


class _Clock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def _sleeper(tmp_path):
    from hive_cli.services.work_local import Heartbeat

    clock = _Clock()
    claims = LocalClaims(
        tmp_path, clock, host="box", alive=lambda p: True, started=lambda p: "s"
    )
    lines: list[str] = []
    claim = claims.acquire("box:1:r", "implement", 60)
    beat = Heartbeat(claims, claim, ttl=60, progress=lines.append)
    clock.now += 3600  # the lid closed for an hour
    return clock, claims, beat, lines


def test_heartbeat_takes_back_its_expired_claim_after_a_clock_jump(tmp_path):
    clock, claims, beat, lines = _sleeper(tmp_path)
    beat.check()
    held = claims.read()
    assert (held.owner, held.expires) == ("box:1:r", clock.now + 60)
    assert beat.claim.expires == clock.now + 60 and beat.lost is None
    assert any("took it back" in line for line in lines)


def test_heartbeat_stops_when_another_owner_took_the_expired_claim(tmp_path):
    clock, claims, beat, _ = _sleeper(tmp_path)
    LocalClaims(
        tmp_path, clock, host="box", alive=lambda p: True, started=lambda p: "s"
    ).acquire("box:2:x", "start", 60)
    with pytest.raises(HiveError, match="held by box:2:x"):
        beat.check()
    assert beat.lost is not None
    assert claims.read().owner == "box:2:x"


def test_heartbeat_stops_when_the_expired_claim_was_released(tmp_path):
    _, claims, beat, _ = _sleeper(tmp_path)
    claims.path.unlink()
    with pytest.raises(HiveError, match="released"):
        beat.check()
    assert claims.read() is None  # never written back


def test_renew_after_a_clock_jump_does_not_deadlock(tmp_path):
    clock, claims, beat, _ = _sleeper(tmp_path)
    beat.renew(step="verify")
    assert claims.read().step == "verify"
    assert claims.read().expires == clock.now + 60


def test_a_heartbeat_on_a_store_without_retake_stops_as_before(tmp_path):
    from hive_cli.services.work_local import Heartbeat

    clock, claims, _, _ = _sleeper(tmp_path)

    class Plain:  # a claim store from before retake
        def __init__(self, inner):
            self.inner, self.clock = inner, inner.clock

        def renew(self, claim, ttl, **kw):
            return self.inner.renew(claim, ttl, **kw)

    beat = Heartbeat(Plain(claims), claims.read(), ttl=60)
    clock.now += 3600
    with pytest.raises(HiveError, match="claim expired: it could not be renewed"):
        beat.check()


def test_a_clock_jump_inside_a_renewal_takes_the_claim_back(tmp_path):
    """The check before the renewal saw a live lease; the machine slept
    during the call, and the store refused a late extension."""
    from hive_cli.services.work_local import Heartbeat

    clock = _Clock()
    claims = LocalClaims(
        tmp_path, clock, host="box", alive=lambda p: True, started=lambda p: "s"
    )
    claim = claims.acquire("box:1:r", "implement", 60)
    jumps = {"left": 1}
    real_renew = claims.renew

    def renew(claim, ttl, **changes):
        if jumps["left"]:
            jumps["left"] -= 1
            clock.now += 3600
            raise HiveError("could not renew this ticket's claim before it expired")
        return real_renew(claim, ttl, **changes)

    claims.renew = renew
    beat = Heartbeat(claims, claim, ttl=60)
    beat.renew(step="verify")
    assert beat.lost is None
    assert (claims.read().step, claims.read().expires) == ("verify", clock.now + 60)


def test_a_dead_runner_of_this_mac_is_stale_after_a_rename(tmp_path, renamed_mac):
    """Ticket local:27: the claim names the Mac by its old gethostname()."""
    claims = LocalClaims(tmp_path, alive=lambda pid: False, started=lambda pid: "s")
    claims.acquire("mac.local:999999:r", "plan", ttl=600)
    assert claims.stale(claims.read())


def test_owner_id_names_the_mac_by_its_stable_name(renamed_mac):
    assert work_local.owner_id("r") == f"mac:{os.getpid()}:r"
