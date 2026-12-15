"""The ticket tab's viewer panes: the follow socket, `Viewers`, `hive work
follow` and its lines (services/work_tab_panes.py, ui/views/work_panes.py).
Real sockets under the short XDG_RUNTIME_DIR conftest sets; mux calls go
to FakeMux."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from conftest import CycloptsTestRunner
from fakes import FakeMux

from hive_cli.agents.runner import AgentEvent
from hive_cli.app import app
from hive_cli.core.errors import HiveError
from hive_cli.mux.base import PaneInfo
from hive_cli.services import work_tab_panes as panes
from hive_cli.state import client
from hive_cli.state.server import JsonLineServer
from hive_cli.ui.views import work_panes


def _pane(pid, tab, title, *, exited=False):
    return PaneInfo(pid, tab, title, "", "", False, exited, False)


# ---------------------------------------------------------------------------
# client.stream
# ---------------------------------------------------------------------------


class _Three(JsonLineServer):
    def greeting(self):
        return {"type": "hello"}

    def handle(self, msg, conn):
        for n in (1, 2):
            conn.send({"type": "n", "n": n})
            conn.send({"type": "ping"})
        conn.send({"type": "n", "n": 3, "echo": msg["op"]})
        return None  # the connection closes: EOF


def test_stream_yields_messages_in_order_without_pings(short_tmp):
    with _Three(short_tmp / "s.sock") as server:
        got = list(client.stream(server.sock_path, {"op": "go"}))
    assert [m["n"] for m in got] == [1, 2, 3]
    assert got[-1]["echo"] == "go"


def test_stream_raises_when_nobody_listens(short_tmp):
    with pytest.raises(OSError):
        list(client.stream(short_tmp / "none.sock", {"op": "go"}))


# ---------------------------------------------------------------------------
# FollowServer
# ---------------------------------------------------------------------------


def _msg(step, n):
    return {"type": "event", "step": step, "kind": "message", "text": str(n)}


def test_a_follower_gets_the_kept_messages_then_live_ones_then_eof(short_tmp):
    server = panes.FollowServer(short_tmp / "f.sock")
    server.start()
    try:
        for n in range(panes.KEEP + 5):
            server.publish("a", _msg("a", n))
        server.publish("b", _msg("b", "other"))
        got: list[dict] = []
        reader = threading.Thread(
            target=lambda: got.extend(
                client.stream(server.sock_path, {"op": "follow", "step": "a"})
            )
        )
        reader.start()
        _wait(lambda: len(got) >= panes.KEEP)
        server.publish("a", _msg("a", "live"))
        server.publish("b", _msg("b", "live"))
        _wait(lambda: len(got) == panes.KEEP + 1)
    finally:
        server.close()
    reader.join(timeout=5)
    assert not reader.is_alive()  # EOF on close
    texts = [m["text"] for m in got]
    assert texts[0] == "5"  # the oldest were dropped
    assert texts[-1] == "live"
    assert all(m["step"] == "a" for m in got)


def _wait(cond, timeout=5.0):
    import time

    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def test_event_message_skips_other_events():
    assert panes.event_message("a", AgentEvent("other", "x")) is None
    msg = panes.event_message("a", AgentEvent("result", "ok", cost_usd=0.5))
    assert msg == {
        "type": "event",
        "step": "a",
        "kind": "result",
        "text": "ok",
        "failed": False,
        "cost_usd": 0.5,
    }


# ---------------------------------------------------------------------------
# Viewers
# ---------------------------------------------------------------------------


def _viewers(tmp_path, mux, **kw):
    return panes.Viewers(
        "local:1", tmp_path, mux, "t9", cwd=tmp_path, hive="/bin/hive", **kw
    )


def test_one_viewer_pane_per_step_from_many_threads(tmp_path):
    mux = FakeMux()
    with _viewers(tmp_path, mux) as v:

        def emit(step):
            for _ in range(20):
                v.on_event(step, AgentEvent("tool", "Bash ls"))

        threads = [
            threading.Thread(target=emit, args=(s,)) for s in ("a", "b", "a", "b")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    opened = mux.named("new_pane")
    assert sorted(c[1][0][-1] for c in opened) == ["a", "b"]
    for call in opened:
        argv = call[1][0]
        assert argv[:5] == ("/bin/hive", "work", "follow", "local:1", "--step")
        assert call[2]["focus"] is False
        assert call[2]["tab_id"] == "t9"


def test_an_exited_viewer_of_an_earlier_run_is_closed_first(tmp_path):
    mux = FakeMux(
        panes=[
            _pane("5", "t9", "implement", exited=True),
            _pane("6", "t9", "review", exited=False),
            _pane("7", "t2", "implement", exited=True),
        ]
    )
    with _viewers(tmp_path, mux) as v:
        v.on_event("implement", AgentEvent("message", "hi"))
        v.on_event("review", AgentEvent("message", "hi"))
    assert mux.named("close_pane") == [("close_pane", ("5",), {})]
    ops = [c[0] for c in mux.calls if c[0] in ("close_pane", "new_pane")]
    assert ops[:2] == ["close_pane", "new_pane"]


def test_a_live_socket_is_left_alone_and_viewers_are_skipped(tmp_path):
    path = panes.follow_sock(tmp_path, "local:1")
    other = panes.FollowServer(path)
    other.start()
    try:
        mux = FakeMux()
        lines: list[str] = []
        with _viewers(tmp_path, mux, progress=lines.append) as v:
            v.on_event("implement", AgentEvent("message", "hi"))
        assert not mux.named("new_pane")
        assert any("another run of local:1" in line for line in lines)
        assert path.exists()
        assert client.send(path, {"op": "ping"}) == {"type": "pong"}
    finally:
        other.close()


def test_a_failing_pane_never_reaches_the_runner(tmp_path):
    mux = FakeMux()

    def boom(*a, **kw):
        raise RuntimeError("zellij is gone")

    mux.new_pane = boom
    lines: list[str] = []
    with _viewers(tmp_path, mux, progress=lines.append) as v:
        v.on_event("a", AgentEvent("message", "hi"))
        v.on_event("b", AgentEvent("message", "hi"))
    assert lines == ["warning: step panes: zellij is gone"]


# ---------------------------------------------------------------------------
# hive work follow
# ---------------------------------------------------------------------------


def test_follow_prints_the_steps_events_until_the_run_ends(temp_git_repo):
    from hive_cli.git import get_main_repo

    root = get_main_repo()
    server = panes.FollowServer(panes.follow_sock(root, "local:1"))
    server.start()
    server.publish(
        "implement",
        panes.event_message("implement", AgentEvent("tool", "Bash: uv run pytest")),
    )
    server.publish(
        "implement",
        panes.event_message("implement", AgentEvent("result", "done", cost_usd=0.5)),
    )
    threading.Timer(0.5, server.close).start()
    result = CycloptsTestRunner().invoke(
        app, ["work", "follow", "local:1", "--step", "implement"]
    )
    assert result.exit_code == 0, result.output
    assert "⚙ Bash: uv run pytest" in result.output
    assert "✓ done ($0.50)" in result.output
    assert "the run ended" in result.output


def test_follow_without_a_run_fails(temp_git_repo):
    result = CycloptsTestRunner().invoke(
        app, ["work", "follow", "local:1", "--step", "implement"]
    )
    assert result.exit_code == 1
    assert "no run of local:1 serves this tab now" in result.output


def test_follow_service_raises_without_a_socket(tmp_path):
    with pytest.raises(HiveError):
        list(panes.follow(Path(tmp_path), "local:9", "a"))


# ---------------------------------------------------------------------------
# event_line
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("msg", "line"),
    [
        ({"kind": "message", "text": "hello"}, "› hello\n"),
        ({"kind": "tool", "text": "Read a.py"}, "⚙ Read a.py\n"),
        ({"kind": "error", "text": "boom"}, "! boom\n"),
        ({"kind": "session", "text": "abc"}, "● session abc\n"),
        ({"kind": "result", "text": "ok", "cost_usd": 0.421}, "✓ ok ($0.42)\n"),
        ({"kind": "result", "text": "no", "failed": True}, "✗ no\n"),
        ({"kind": "message", "text": "one\ntwo"}, "› one\n  two\n"),
    ],
)
def test_event_line(msg, line):
    assert work_panes.event_line(msg) == line


# ---------------------------------------------------------------------------
# A step pane on its saved session (`hive work resume`)
# ---------------------------------------------------------------------------


class _Taken:
    ticket = "local:1"
    take_id = "t1"
    worktree = Path("/wt")
    prompt = "plan it"


def _split(argv):
    """(env K=V pairs, the command after them)."""
    assert argv[:2] == ["/usr/bin/env", "-i"]
    pairs = {}
    for i, item in enumerate(argv[2:], start=2):
        if "=" not in item or item.startswith("-") or item == "claude":
            return pairs, argv[i:]
        key, _, value = item.partition("=")
        pairs[key] = value
    raise AssertionError("no command")


def test_a_resumed_step_pane_has_the_same_env_and_flags():
    env = {"PATH": "/bin", "HOME": "/home/u", "GH_TOKEN": "x", "HIVE_WORK_STEP": "s"}
    sid = "5f0c9a4e-1111-4222-8333-944455556666"
    first = panes.step_pane_argv(_Taken(), env, sid)
    again = panes.resume_pane_argv("local:1", "t1", sid, Path("/wt"), env)
    env1, cmd1 = _split(first)
    env2, cmd2 = _split(again)
    assert set(env1) == set(env2)
    assert "GH_TOKEN" not in env2 and "HIVE_WORK_STEP" not in env2
    for key in ("HIVE_TAKE_TICKET", "HIVE_TAKE_ID", "HIVE_TAKE_SESSION"):
        assert env1[key] == env2[key]
    assert env2["HIVE_TAKE_SESSION"] == sid
    assert cmd1[:3] == ["claude", "--session-id", sid]
    assert cmd2[:3] == ["claude", "--resume", sid]
    assert "--session-id" not in cmd2
    # The same flags; the first pane ends with `-- <prompt>`, a resume with none.
    assert cmd1[3:-2] == cmd2[3:]
    assert cmd1[-2] == "--"


def test_pane_marks_name_the_session_the_mux_session_and_the_boot():
    assert panes.pane_marks("s", "mux", "boot") == {
        "pane_session": "s",
        "mux_session": "mux",
        "boot": "boot",
    }


def test_the_boot_mark_is_when_pid_1_started(monkeypatch):
    monkeypatch.setattr(panes.work_local, "process_started", lambda pid: f"t{pid}")
    assert panes.boot_mark() == "t1"
