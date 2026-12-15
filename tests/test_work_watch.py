"""`hive work watch`: live events from the control socket, polling when no
runner publishes, and `--until-stop`."""

from __future__ import annotations

import os
import threading
import time

import pytest
from conftest import CycloptsTestRunner

from hive_cli.app import app
from hive_cli.core.errors import HiveError
from hive_cli.services import work_events, work_watch
from hive_cli.services.facts import ControlServer
from hive_cli.services.work_events import HUB
from hive_cli.services.work_watch import Note
from hive_cli.work.artifacts import ArtifactMeta
from hive_cli.work.events import Snapshot, WorkEvent

T = "local:7"


@pytest.fixture(autouse=True)
def fresh_hub():
    HUB.reset()
    yield
    HUB.reset()


@pytest.fixture
def control(short_tmp):
    srv = ControlServer(short_tmp / "control.sock", pane_id="3", facts=dict)
    srv.start()
    yield srv
    srv.close()


def meta(step, attempt=1, outcome="pass"):
    return ArtifactMeta(
        ticket=T,
        workflow="dev",
        step=step,
        kind="agent",
        round=1,
        attempt=attempt,
        outcome=outcome,
    )


def snap(*metas, held=True, running=(), status="in-progress"):
    return Snapshot(status, "", held, frozenset(running), tuple(metas), "dev")


class Takes:
    """A scripted `take`: the next snapshot each call, the last one after."""

    def __init__(self, *snaps, ticket=T):
        self.snaps, self.ticket, self.calls = list(snaps), ticket, 0

    def __call__(self):
        self.calls += 1
        item = self.snaps.pop(0) if len(self.snaps) > 1 else self.snaps[0]
        return self.ticket, item


def collect(gen, n, timeout=5.0):
    """The first n items, from a thread so a stuck watch fails the test."""
    out: list = []
    done = threading.Event()

    def run():
        for item in gen:
            out.append(item)
            if len(out) >= n:
                break
        done.set()

    threading.Thread(target=run, daemon=True).start()
    assert done.wait(timeout), f"got only {out}"
    return out


def events_only(items):
    return [i for i in items if isinstance(i, WorkEvent)]


def publish(kind="step_started", ticket=T, **kw):
    HUB.publish({**WorkEvent(ticket, kind, **kw).to_dict(), "pid": os.getpid()})


def _wait_subscribed(n=1):
    for _ in range(100):
        if len(HUB._subs) >= n:
            return
        time.sleep(0.02)
    raise AssertionError("watch never subscribed")


def test_live_events_are_printed_one_line_each(control):
    cancel = threading.Event()
    gen = work_watch.watch(
        T,
        None,
        sock=control.sock_path,
        take=Takes(snap()),
        ready=frozenset(),
        poll_s=60,
        cancel=cancel,
    )
    out: list = []

    def run():
        for item in gen:
            out.append(item)

    threading.Thread(target=run, daemon=True).start()
    _wait_subscribed()
    HUB.publish({"ticket": T, "kind": "hello", "pid": os.getpid()})
    publish(step="impl")
    publish("step_finished", step="impl", round=1, attempt=1, outcome="pass")
    for _ in range(100):
        if len(events_only(out)) >= 2:
            break
        time.sleep(0.02)
    cancel.set()
    assert [e.kind for e in events_only(out)] == ["step_started", "step_finished"]
    assert Note(f"{T}: live") in out


def test_without_a_socket_polls_and_prints_diff_events():
    takes = Takes(snap(), snap(running=["impl"]), snap(meta("impl"), running=[]))
    gen = work_watch.watch(
        T, None, sock=None, take=takes, ready=frozenset(), poll_s=0.05
    )
    items = collect(gen, 3)
    assert isinstance(items[0], Note) and "checking every" in items[0].text
    assert [(e.kind, e.step) for e in events_only(items)] == [
        ("step_started", "impl"),
        ("step_finished", "impl"),
    ]


def test_switches_to_live_when_a_runner_says_hello_and_back_to_polling_on_bye(
    control,
):
    takes = Takes(snap())
    cancel = threading.Event()
    gen = work_watch.watch(
        T,
        None,
        sock=control.sock_path,
        take=takes,
        ready=frozenset(),
        poll_s=0.1,
        cancel=cancel,
    )
    out: list = []
    threading.Thread(target=lambda: out.extend(gen), daemon=True).start()
    _wait_subscribed()
    HUB.publish({"ticket": T, "kind": "hello", "pid": os.getpid()})
    publish("step_finished", step="impl", round=1, attempt=1, outcome="pass")
    time.sleep(0.3)
    calls_live = takes.calls
    time.sleep(0.3)
    assert takes.calls == calls_live  # no reads while a runner publishes
    # The runner stored it too; polling must not print it again.
    takes.snaps = [snap(meta("impl"))]
    HUB.publish({"ticket": T, "kind": "bye", "pid": os.getpid()})
    time.sleep(0.5)
    cancel.set()
    finished = [e for e in events_only(out) if e.kind == "step_finished"]
    assert len(finished) == 1
    notes = [n.text for n in out if isinstance(n, Note)]
    assert notes[-1].endswith("checking every 0.1 s")
    assert f"{T}: live" in notes


def test_a_second_visit_of_a_state_prints_its_result_again():
    first, second = meta("build@1/build"), meta("build@2/build", outcome="fail")
    takes = Takes(snap(), snap(first), snap(first, second))
    gen = work_watch.watch(
        T, None, sock=None, take=takes, ready=frozenset(), poll_s=0.05
    )
    items = events_only(collect(gen, 3))
    assert [(e.visit, e.outcome) for e in items] == [(1, "pass"), (2, "fail")]


def test_a_pushed_then_polled_visit_result_prints_once():
    watch = work_watch._Watch(T, snap(), Takes(snap()), frozenset(), 60)
    watch.live = True
    pushed = WorkEvent(
        T, "step_finished", state="build", visit=2, step="build", round=1, attempt=1
    )
    assert watch.on_message({"type": "event", **pushed.to_dict()}) == [pushed]
    watch.take = Takes(snap(meta("build@2/build")))
    assert watch.poll() == []


def test_until_stop_exits_after_run_ended(control):
    gen = work_watch.watch(
        T,
        None,
        until_stop=True,
        sock=control.sock_path,
        take=Takes(snap()),
        ready=frozenset(),
        poll_s=60,
    )
    out: list = []
    done = threading.Event()

    def run():
        out.extend(gen)
        done.set()

    threading.Thread(target=run, daemon=True).start()
    _wait_subscribed()
    publish("run_ended", status="ready", text="plan recorded by the chat")
    assert done.wait(3)
    assert events_only(out)[-1].kind == "run_ended"


def test_until_stop_ends_on_a_polled_run_ended():
    takes = Takes(snap(), snap(held=False, status="needs-human"))
    gen = work_watch.watch(
        T, None, until_stop=True, sock=None, take=takes, ready=frozenset(), poll_s=0.05
    )
    items = list(gen)
    assert events_only(items)[-1].status == "needs-human"


def test_until_stop_exits_at_once_when_not_held():
    gen = work_watch.watch(
        T,
        None,
        until_stop=True,
        sock=None,
        take=Takes(snap(held=False, status="ready")),
    )
    (ev,) = list(gen)
    assert (ev.kind, ev.status, ev.text) == ("run_ended", "ready", "not running")


def test_github_ref_is_matched_canonically(control):
    takes = Takes(snap(), ticket="gh:owner/repo#10")
    cancel = threading.Event()
    gen = work_watch.watch(
        "#10",
        None,
        sock=control.sock_path,
        take=takes,
        ready=frozenset(),
        poll_s=60,
        cancel=cancel,
    )
    out: list = []
    threading.Thread(target=lambda: out.extend(gen), daemon=True).start()
    _wait_subscribed()
    publish(ticket="gh:Owner/Repo#10", step="impl")
    for _ in range(100):
        if events_only(out):
            break
        time.sleep(0.02)
    cancel.set()
    assert [e.step for e in events_only(out)] == ["impl"]


def test_poll_floor_constant_is_30s():
    assert work_watch.POLL_S == 30.0


def test_snapshot_reads_a_local_ticket(temp_git_repo):
    from hive_cli.services import work_local

    root = work_local.work_root(temp_git_repo)
    work_local.LocalTickets(root / "tickets").create("Add greeting", "Say hi.")
    ref, got = work_watch.snapshot("local:1", temp_git_repo)
    assert ref == "local:1"
    assert (got.status, got.held, got.metas) == ("ready", False, ())


GH = "gh:o/r#10"
SHIP = """
defaults: {agent: claude}
states:
  ship:
    steps:
      - {name: impl, prompt: x}
      - {name: ready, action: mark_pr_ready}
    next: done
"""


def test_remote_run_of_another_workflow_gets_its_pr_ready_steps(monkeypatch):
    """A GitHub ticket stores no workflow: the watch starts with the label's
    (top-level `ready`), then takes the one the first artifact names."""
    asked = []

    def ready_steps(ref, main_repo, workflow=""):
        asked.append(workflow)
        return {"": frozenset({("", "ready")}), "ship": frozenset({("ship", "ready")})}[
            workflow
        ]

    monkeypatch.setattr(work_watch, "ready_steps", ready_steps)
    done = ArtifactMeta(
        ticket=GH,
        workflow="ship",
        step="ship@1/ready",
        kind="action",
        round=1,
        attempt=1,
        outcome="pass",
    )
    first = Snapshot("in-progress", "", True, frozenset(), (), "")
    later = Snapshot("in-progress", "ship", True, frozenset(), (done,), "ship")
    gen = work_watch.watch(
        GH, None, sock=None, take=Takes(first, later, ticket=GH), poll_s=0.05
    )
    items = events_only(collect(gen, 3))
    assert [e.kind for e in items] == ["step_finished", "pr_ready"]
    assert asked == ["", "ship"]


def test_ready_steps_loads_the_named_workflow(temp_git_repo):
    from hive_cli.services import work_local

    root = work_local.work_root(temp_git_repo)
    work_local.LocalTickets(root / "tickets").create("Add greeting", "Say hi.")
    wf = temp_git_repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ship.yml").write_text(SHIP)
    got = work_watch.ready_steps("local:1", temp_git_repo, "ship")
    assert got == frozenset({("ship", "ready")})


def test_snapshot_names_the_workflow_its_artifacts_record():
    metas = (meta("a"),)
    assert work_watch._recorded(metas) == "dev"
    assert work_watch._recorded(()) == ""


def test_cli_watch_prints_lines_and_until_stop_exits_0(monkeypatch, temp_git_repo):
    seen = {}

    def fake(ref, root, until_stop=False):
        seen["until_stop"] = until_stop
        yield Note("local:7: live")
        yield WorkEvent(T, "run_ended", status="ready", text="done", at=0.0)

    monkeypatch.setattr(work_watch, "watch", fake)
    result = CycloptsTestRunner().invoke(app, ["work", "watch", T, "--until-stop"])
    assert result.exit_code == 0, result.output
    assert seen["until_stop"] is True
    assert "■ run stopped: ready: done" in result.output


def test_cli_watch_unknown_ticket_fails_with_hint(monkeypatch, temp_git_repo):
    def fake(ref, root, until_stop=False):
        raise HiveError("no ticket local:99", hint="see `hive work list`")
        yield  # pragma: no cover

    monkeypatch.setattr(work_watch, "watch", fake)
    result = CycloptsTestRunner().invoke(app, ["work", "watch", "local:99"])
    assert result.exit_code == 1
    assert "no ticket local:99" in result.output
    assert "hive work list" in result.output


def test_no_socket_in_tests_by_default():
    assert work_events.control_sock() is None
