"""services/work_events.py: the hub on the control socket, the `events`
stream, the runner's publisher, and where it publishes."""

from __future__ import annotations

import os
import queue
import threading
import time
from pathlib import Path

import pytest
from fakes import FakeMux

from hive_cli.core import paths
from hive_cli.core.errors import HiveError
from hive_cli.services import registry, work_events
from hive_cli.services.facts import ControlServer
from hive_cli.services.work_events import HUB, Publisher
from hive_cli.state import client
from hive_cli.work.events import WorkEvent

T = "local:7"


@pytest.fixture(autouse=True)
def fresh_hub(monkeypatch):
    HUB.reset()
    monkeypatch.setattr(work_events, "PING_S", 0.2)
    yield
    HUB.reset()


@pytest.fixture
def control(short_tmp):
    srv = ControlServer(short_tmp / "control.sock", pane_id="3", facts=dict)
    srv.start()
    yield srv
    srv.close()


def ev(kind="step_started", ticket=T, pid=None, **kw):
    return {**WorkEvent(ticket, kind, **kw).to_dict(), "pid": pid or os.getpid()}


def presence(kind, ticket=T, pid=None):
    return {"ticket": ticket, "kind": kind, "pid": pid or os.getpid()}


class Reader:
    """Reads an `events` stream on a thread into a queue."""

    def __init__(self, sock: Path, ticket: str | None):
        self.got: queue.Queue = queue.Queue()
        self.ended = threading.Event()
        self._t = threading.Thread(target=self._run, args=(sock, ticket), daemon=True)
        self._t.start()

    def _run(self, sock, ticket):
        try:
            for msg in client.stream(sock, {"op": "events", "ticket": ticket}):
                self.got.put(msg)
        finally:
            self.ended.set()

    def next(self, timeout=2.0, skip_status=False):
        while True:
            msg = self.got.get(timeout=timeout)
            if not (skip_status and msg.get("type") == "status"):
                return msg

    def none(self, wait=0.3):
        try:
            msg = self.got.get(timeout=wait)
        except queue.Empty:
            return True
        raise AssertionError(f"unexpected {msg}")


def _call(sock, name, **args):
    return client.send(sock, {"op": "call", "name": name, "args": args}, timeout=2)


def test_publish_op_is_registered_and_fans_out_to_a_ticket_subscriber(control):
    registry.load_all()
    assert "work.publish" in registry.OPS and "work.events" in registry.OPS
    reader = Reader(control.sock_path, T)
    assert reader.next()["type"] == "status"
    reply = _call(control.sock_path, "work.publish", event=ev(step="impl"))
    assert reply == {"type": "result", "value": True}
    got = reader.next()
    assert (got["type"], got["kind"], got["step"]) == ("event", "step_started", "impl")


def test_subscriber_of_all_tickets_gets_every_ticket(control):
    reader = Reader(control.sock_path, None)
    reader.next()
    HUB.publish(ev(ticket="local:1"))
    HUB.publish(ev(ticket="gh:o/r#2"))
    assert reader.next(skip_status=True)["ticket"] == "local:1"
    assert reader.next(skip_status=True)["ticket"] == "gh:o/r#2"


def test_subscriber_of_another_ticket_gets_nothing(control):
    reader = Reader(control.sock_path, "local:1")
    reader.next()
    HUB.publish(ev(ticket="local:2"))
    assert reader.none()


def test_ticket_match_is_case_insensitive(control):
    reader = Reader(control.sock_path, "gh:Owner/Repo#10")
    reader.next()
    HUB.publish(ev(ticket="gh:owner/repo#10"))
    assert reader.next()["kind"] == "step_started"


def test_first_message_is_status_and_hello_bye_flip_publishing(control):
    reader = Reader(control.sock_path, T)
    assert reader.next() == {"type": "status", "ticket": T, "publishing": False}
    HUB.publish(presence("hello"))
    assert reader.next()["publishing"] is True
    HUB.publish(presence("bye"))
    assert reader.next()["publishing"] is False


def test_dead_publisher_pid_reads_as_not_publishing(control):
    dead = 9_999_999  # above any pid_max
    HUB.publish(presence("hello", pid=dead))
    assert HUB.publishing(T) is False
    reader = Reader(control.sock_path, T)
    assert reader.next()["publishing"] is False


def test_a_publisher_that_dies_flips_status_on_a_ping_tick(control, monkeypatch):
    alive = {"v": True}
    monkeypatch.setattr(work_events, "_alive", lambda pid: alive["v"])
    HUB.publish(presence("hello", pid=4242))
    reader = Reader(control.sock_path, T)
    assert reader.next()["publishing"] is True
    alive["v"] = False
    assert reader.next(timeout=3)["publishing"] is False


def test_hub_drops_invalid_events_and_bounds_memory(monkeypatch):
    assert HUB.publish({"kind": "step_started", "pid": 1}) is False
    assert HUB.publish({"ticket": T, "kind": "nope", "pid": 1}) is False
    assert HUB.publish({"ticket": T, "kind": "step_started"}) is False
    assert HUB.publish({"ticket": T, "kind": "step_started", "pid": True}) is False
    big = ev(text="x")
    big["extra"] = "y" * (work_events.MAX_EVENT_BYTES + 1)
    assert HUB.publish(big) is False
    for i in range(work_events.PER_TICKET + 5):
        HUB.publish(ev(step=f"s{i}"))
    assert len(HUB.recent(T, 0)) == work_events.PER_TICKET
    for i in range(work_events.MAX_TICKETS + 3):
        HUB.publish(ev(ticket=f"local:{100 + i}"))
    assert HUB.recent(T, 0) == []  # the oldest ticket went
    assert len(HUB.recent(f"local:{100 + work_events.MAX_TICKETS + 2}", 0)) == 1


def test_events_op_returns_recent_since_cursor(control):
    HUB.publish(ev(step="a"))
    HUB.publish(presence("hello"))
    first = _call(control.sock_path, "work.events", ticket=T)["value"]
    assert [e["step"] for e in first["events"]] == ["a"]
    assert first["publishing"] == [T]
    HUB.publish(ev(step="b"))
    later = _call(control.sock_path, "work.events", ticket=T, since=first["last"])
    assert [e["step"] for e in later["value"]["events"]] == ["b"]


def test_control_server_events_op_streams_and_ends_on_close(short_tmp):
    srv = ControlServer(short_tmp / "c.sock", pane_id="3", facts=dict)
    srv.start()
    reader = Reader(srv.sock_path, T)
    reader.next()
    HUB.publish(ev())
    assert reader.next()["kind"] == "step_started"
    srv.close()
    assert reader.ended.wait(3)


def test_other_control_ops_still_work(control):
    assert client.send(control.sock_path, {"op": "ping"}) == {"type": "pong"}


def test_publisher_never_raises_when_no_socket(short_tmp):
    pub = Publisher(short_tmp / "missing.sock", T)
    pub.emit(WorkEvent(T, "step_started", step="a"))
    started = time.monotonic()
    pub.close()
    assert time.monotonic() - started < 1.5


def test_publisher_sends_hello_events_bye_in_order(tmp_path):
    sent = []
    pub = Publisher(
        tmp_path / "x.sock",
        T,
        pid=7,
        send=lambda sock, msg, timeout: sent.append(msg["args"]["event"]),
    )
    pub.emit(WorkEvent(T, "step_started", step="a"))
    pub.close()
    assert [m["kind"] for m in sent] == ["hello", "step_started", "bye"]
    assert all(m["pid"] == 7 and m["ticket"] == T for m in sent)


def test_publisher_send_errors_are_swallowed(tmp_path):
    def boom(sock, msg, timeout):
        raise RuntimeError("down")

    pub = Publisher(tmp_path / "x.sock", T, send=boom)
    pub.emit(WorkEvent(T, "step_started"))
    pub.close()


def test_publisher_drops_when_queue_full(tmp_path, monkeypatch):
    monkeypatch.setattr(work_events, "QUEUE_MAX", 3)
    gate = threading.Event()
    sent = []

    def slow(sock, msg, timeout):
        gate.wait(2)
        sent.append(msg["args"]["event"]["kind"])

    pub = Publisher(tmp_path / "x.sock", T, send=slow)
    started = time.monotonic()
    for _ in range(50):
        pub.emit(WorkEvent(T, "step_started"))
    assert time.monotonic() - started < 0.5  # never blocks
    gate.set()
    pub.close()
    assert len(sent) <= 5


def test_control_sock_prefers_HIVE_TAKE_EVENTS_then_mux_session_then_none(
    monkeypatch, tmp_path
):
    take = tmp_path / "take.sock"
    monkeypatch.setattr(work_events.muxes, "get_mux", lambda: FakeMux(session="s"))
    assert work_events.control_sock({"HIVE_TAKE_EVENTS": str(take)}) == take
    assert work_events.control_sock({}) == paths.control_sock("s")
    monkeypatch.setattr(work_events.muxes, "get_mux", lambda: None)
    assert work_events.control_sock({}) is None

    def broken():
        raise HiveError("bad mux")

    monkeypatch.setattr(work_events.muxes, "get_mux", broken)
    assert work_events.control_sock({}) is None


def test_no_mux_in_tests_means_no_control_sock():
    assert work_events.control_sock() is None
