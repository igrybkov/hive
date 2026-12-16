"""Which session a step launch continues: a dead runner's step carries its
session once; an answer keeps its own path (services/work_sessions.py)."""

from __future__ import annotations

import os
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes import HOST

from hive_cli.agents.run_claude import ClaudeRunner
from hive_cli.agents.runner import StepRequest
from hive_cli.core import hostid
from hive_cli.services import work_local, work_sessions
from hive_cli.work.artifacts import Artifact, ArtifactMeta
from hive_cli.work.ports import Claim


def _claim(owner=f"{HOST}:999999:r", step="implement", session_id="s1"):
    return Claim(owner=owner, step=step, expires=0, session_id=session_id)


def _artifact(session_id):
    meta = ArtifactMeta(
        ticket="local:1", workflow="t", step="implement", kind="agent", round=1,
        attempt=1, outcome="needs_input", session_id=session_id,
    )  # fmt: skip
    return Artifact(meta=meta, body="")


def test_a_dead_runners_one_step_carries_its_session():
    assert work_sessions.crashed_session(_claim(), []) == {"implement": "s1"}


@pytest.mark.parametrize(
    "claim",
    [
        None,
        _claim(owner="elsewhere:999999:r"),
        _claim(step="a, b"),
        _claim(step="start"),
        _claim(step=""),
        _claim(session_id=None),
        _claim(owner=f"{HOST}:chat:abc"),
    ],
)
def test_nothing_is_carried_when_the_claim_cannot_tell(claim):
    assert work_sessions.crashed_session(claim, []) == {}


def test_a_hostname_change_mid_run_keeps_the_claim_this_hosts(monkeypatch):
    """Ticket local:27: gethostname() changed between writing the claim and
    reading it back (a Mac's DHCP name), and the claim looked foreign."""
    monkeypatch.setattr(hostid, "_stable", lambda: "mac")
    monkeypatch.setattr(socket, "gethostname", lambda: "mac.local")
    owner = work_local.owner_id("r").replace(f":{os.getpid()}:", ":999999:")
    monkeypatch.setattr(socket, "gethostname", lambda: "dhcp-10-0-0-7")
    assert work_sessions.crashed_session(_claim(owner=owner), []) == {"implement": "s1"}


def test_an_older_hives_claim_of_this_mac_is_still_this_hosts(renamed_mac):
    carried = {"implement": "s1"}
    assert (
        work_sessions.crashed_session(_claim(owner="mac.local:999999:r"), []) == carried
    )
    assert (
        work_sessions.crashed_session(_claim(owner="Mac.local:999999:r"), []) == carried
    )
    assert work_sessions.crashed_session(_claim(owner="pod:999999:r"), []) == {}


def test_a_finished_steps_lingering_session_is_not_carried():
    assert work_sessions.crashed_session(_claim(), [_artifact("s1")]) == {}
    assert work_sessions.crashed_session(_claim(), [_artifact("other")]) == {
        "implement": "s1"
    }


def _run(answer=None):
    return SimpleNamespace(
        path="implement", round=1, attempt=2, answer=answer,
        resume=None, resume_session=None,
    )  # fmt: skip


def _env(**kw):
    kw.setdefault("crashed", {"implement": "s1"})
    kw.setdefault("sessions", {})
    return SimpleNamespace(carried={}, **kw)


def test_a_crashed_session_is_continued_once():
    runner, req = ClaudeRunner(), StepRequest(Path("/wt"), "do it")
    env = _env()
    argv, resumed = work_sessions.agent_argv(env, _run(), runner, req)
    assert resumed == "s1"
    assert argv == runner.resume_argv(req, "s1", work_sessions.CONTINUE, headless=True)
    again, resumed = work_sessions.agent_argv(env, _run(), runner, req)
    assert resumed is None
    assert again == runner.headless_argv(req)


def test_an_answer_ignores_the_crashed_session():
    runner, req = ClaudeRunner(), StepRequest(Path("/wt"), "do it")
    env = _env(sessions={"implement": "own"})
    argv, resumed = work_sessions.agent_argv(env, _run(answer="a"), runner, req)
    assert resumed == "own"
    message = work_sessions.ANSWER.format(answer="a")
    assert argv == runner.resume_argv(req, "own", message, headless=True)
    assert env.crashed == {"implement": "s1"}


# ---------------------------------------------------------------------------
# StepBeat: the claim's session is the session of the one step it names
# ---------------------------------------------------------------------------


def _beat(tmp_path):
    from hive_cli.services import work_local

    claims = work_local.LocalClaims(tmp_path)
    claim = claims.acquire(f"{HOST}:{os.getpid()}:r", "start", 600)
    return claims, work_sessions.StepBeat(claims, claim)


def _session(beat, step, sid):
    from hive_cli.agents.runner import AgentEvent

    beat.on_event(step, AgentEvent("session", session_id=sid))


def test_a_claim_narrowed_to_one_step_names_that_steps_session(tmp_path):
    claims, beat = _beat(tmp_path)
    beat.renew(step="a, b")
    _session(beat, "a", "sess-a")
    _session(beat, "b", "sess-b")  # reported last, then b finishes first
    assert claims.read().session_id == "sess-b"
    beat.renew(step="a")
    claim = claims.read()
    assert (claim.step, claim.session_id) == ("a", "sess-a")
    dead = replace_owner(claim)
    assert work_sessions.crashed_session(dead, []) == {"a": "sess-a"}


def test_parallel_steps_running_carry_each_ones_session(tmp_path):
    claims, beat = _beat(tmp_path)
    beat.renew(step="a, b")
    _session(beat, "a", "sess-a")
    _session(beat, "b", "sess-b")
    fresh = work_local.LocalClaims(tmp_path).read()  # what a new run reads
    assert work_sessions.crashed_session(replace_owner(fresh), []) == {
        "a": "sess-a",
        "b": "sess-b",
    }
    assert fresh.session_id == "sess-b"  # the latest, for one-step readers


def test_a_finished_siblings_session_leaves_the_map(tmp_path):
    claims, beat = _beat(tmp_path)
    beat.renew(step="a, b")
    _session(beat, "a", "sess-a")
    _session(beat, "b", "sess-b")
    beat.renew(step="a")
    claim = claims.read()
    assert work_sessions.crashed_session(replace_owner(claim), []) == {"a": "sess-a"}
    assert "sess-b" not in claim.extra[work_sessions.SESSIONS]


def test_a_session_write_that_loses_the_claim_stops_the_launch(tmp_path):
    from hive_cli.core.errors import HiveError

    claims, beat = _beat(tmp_path)
    beat.renew(step="a")
    other = work_local.LocalClaims(tmp_path)
    other.path.unlink()  # taken over (released, then another run's)
    other.acquire(f"{HOST}:1:other", "a", 600)
    with pytest.raises(HiveError, match="stopped"):
        beat.session("a", "sess-a")


def test_a_new_batch_does_not_keep_the_last_steps_session(tmp_path):
    claims, beat = _beat(tmp_path)
    beat.renew(step="a")
    _session(beat, "a", "sess-a")
    beat.renew(step="b")
    assert claims.read().session_id is None
    beat.session("b", "sess-b")  # known before its agent starts
    assert claims.read().session_id == "sess-b"


def replace_owner(claim):
    """The claim as a dead runner of this host left it."""
    import dataclasses

    return dataclasses.replace(claim, owner=f"{HOST}:999999:r")


def test_last_claim_asks_held_when_the_store_has_it():
    held = _claim()

    class Hidden:
        def read(self):
            return None

        def held(self):
            return held

    class File:
        def read(self):
            return held

    assert work_sessions.last_claim(Hidden()) is held
    assert work_sessions.last_claim(File()) is held


def test_the_claims_map_counts_only_the_steps_it_names():
    claim = Claim(
        owner=f"{HOST}:999999:r", step="a", expires=0, session_id=None,
        extra={work_sessions.SESSIONS: '{"a": "s1", "gone": "s2"}'},
    )  # fmt: skip
    assert work_sessions.crashed_session(claim, []) == {"a": "s1"}
    broken = Claim(
        owner=f"{HOST}:999999:r", step="a", expires=0, session_id="s3",
        extra={work_sessions.SESSIONS: "not json"},
    )  # fmt: skip
    assert work_sessions.crashed_session(broken, []) == {"a": "s3"}


def test_a_step_named_start_carries_its_session_from_the_map():
    claim = Claim(
        owner=f"{HOST}:999999:r", step="start", expires=0, session_id="s1",
        extra={work_sessions.SESSIONS: '{"start": "s1"}'},
    )  # fmt: skip
    assert work_sessions.crashed_session(claim, []) == {"start": "s1"}


def test_a_running_start_step_is_carried_through_step_beat(tmp_path):
    claims, beat = _beat(tmp_path)
    beat.renew(step="start")
    _session(beat, "start", "sess-s")
    dead = replace_owner(claims.read())
    assert work_sessions.crashed_session(dead, []) == {"start": "sess-s"}


class _Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def test_a_session_reported_after_the_lease_expired_survives_the_retake(tmp_path):
    import json

    clock = _Clock()
    claims = work_local.LocalClaims(
        tmp_path, clock, host="box", alive=lambda p: True, started=lambda p: "s"
    )
    beat = work_sessions.StepBeat(claims, claims.acquire("box:1:r", "start", 60), 60)
    beat.renew(step="a, b")
    _session(beat, "a", "sess-a")
    clock.now += 3600  # the lease ran out (asleep)
    _session(beat, "b", "sess-b")  # reported just after
    assert beat.lost is None
    stored = work_local.LocalClaims(tmp_path, clock, host="box").read()
    assert json.loads(stored.extra[work_sessions.SESSIONS]) == {
        "a": "sess-a",
        "b": "sess-b",
    }
