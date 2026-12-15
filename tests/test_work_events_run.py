"""A run publishes its events (services/work_events.RunEvents), a chat's
`done` publishes too, and a step pane learns where to publish."""

from __future__ import annotations

import dataclasses
import shutil
import subprocess
import threading
import types
import uuid
from pathlib import Path

import pytest
import yaml
from conftest import CycloptsTestRunner
from fakes import FakeMux
from test_work_run import WORKFLOW, FakeAgent

from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
from hive_cli.services import work_events, work_local, work_run, work_tab_panes
from hive_cli.services.facts import ControlServer
from hive_cli.services.work_events import HUB, RunEvents
from hive_cli.state import client
from hive_cli.work.artifacts import ArtifactMeta
from hive_cli.work.engine import Next
from hive_cli.work.models import Workflow

STATES = Path(__file__).parent / "fixtures" / "work" / "states"


class FakePublisher:
    def __init__(self, fail=False):
        self.events = []
        self.fail = fail
        self.closed = False

    def emit(self, event):
        if self.fail:
            raise RuntimeError("down")
        self.events.append(event)

    def close(self):
        self.closed = True

    def kinds(self):
        return [e.kind for e in self.events]

    def of(self, kind):
        return [e for e in self.events if e.kind == kind]


@pytest.fixture(autouse=True)
def fresh_hub():
    HUB.reset()
    yield
    HUB.reset()


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees):
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"], cwd=temp_git_repo, check=True
    )
    wf = temp_git_repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    (wf / "t.yml").write_text(WORKFLOW)
    for name in ("review", "loop", "interactive"):
        shutil.copy(STATES / f"{name}.yml", wf / f"{name}.yml")
    root = work_local.work_root(temp_git_repo)
    work_local.LocalTickets(root / "tickets").create("Add greeting", "Say hi.")
    return temp_git_repo


def _run(repo, agent, workflow="t", pub=None, **kw):
    kw.setdefault("headless", True)
    kw.setdefault("sleep", lambda s: None)
    events = RunEvents(pub) if pub is not None else work_events.NO_EVENTS
    opts = work_run.Options(
        workflow=workflow, runners=RUNNERS, launch=agent, events=events, **kw
    )
    return work_run.run("local:1", repo, opts)


PLAIN = """
steps:
  - {name: implement, agent: claude, prompt: "Do it"}
"""


def _plain(repo, text=PLAIN, name="p"):
    (repo / ".hive" / "workflows" / f"{name}.yml").write_text(text)
    return name


def test_a_passing_plain_run_publishes_started_finished_and_run_ended_done(repo):
    pub = FakePublisher()
    report = _run(repo, FakeAgent(), _plain(repo), pub)
    assert report.finished == "done"
    assert pub.kinds() == ["step_started", "step_finished", "run_ended"]
    started, finished, ended = pub.events
    assert (started.step, started.ticket, started.workflow) == (
        "implement",
        "local:1",
        "p",
    )
    assert (finished.outcome, finished.cost_usd) == ("pass", 0.5)
    assert (ended.status, ended.text) == ("done", "every step passed")


def test_a_question_publishes_question_then_run_ended_needs_input(repo):
    from hive_cli.agents.runner import StepResult

    def ask(runner, argv, *, cwd, env, timeout, on_event, **kw):
        out = Path(env["HIVE_WORK_OUTBOX"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            '{"verdict": "ask", "question": "Which?", "options": ["a", "b"]}'
        )
        return StepResult(exit_code=0, session_id="s", got_result=True)

    pub = FakePublisher()
    _run(repo, ask, _plain(repo), pub)
    assert pub.kinds() == ["step_started", "step_finished", "question", "run_ended"]
    question = pub.of("question")[0]
    assert (question.text, question.options) == ("Which?", ("a", "b"))
    assert pub.of("run_ended")[0].status == "needs-input"


def test_a_finding_that_needs_a_decision_publishes_decision(repo):
    from hive_cli.agents.runner import StepResult

    def review(runner, argv, *, cwd, env, timeout, on_event, **kw):
        out = Path(env["HIVE_WORK_OUTBOX"])
        out.parent.mkdir(parents=True, exist_ok=True)
        note = {
            "verdict": "pass",
            "summary": "ok",
            "findings": [
                {
                    "id": "F1",
                    "path": "a.py",
                    "severity": "major",
                    "body": "pick one",
                    "needs_decision": True,
                }
            ],
        }
        import json

        out.write_text(json.dumps(note))
        return StepResult(exit_code=0, session_id="s", got_result=True)

    pub = FakePublisher()
    _run(repo, review, _plain(repo), pub)
    [decision] = pub.of("decision")
    assert decision.text == "[major] a.py: pick one"
    assert decision.finding


LOOP = """
steps:
  - name: verify
    loop: {max: 2}
    steps:
      - {name: test, shell: "false"}
"""


def test_an_exhausted_loop_publishes_exhausted_with_the_loop_path(repo):
    pub = FakePublisher()
    report = _run(repo, FakeAgent(), _plain(repo, LOOP, "l"), pub)
    assert report.finished == "needs-human"
    [ex] = pub.of("exhausted")
    assert (ex.step, ex.text) == ("verify", "failed 2 rounds")
    assert pub.kinds()[-1] == "run_ended"
    assert pub.of("run_ended")[0].status == "needs-human"


def test_a_states_run_publishes_state_changed_and_state_tagged_steps(repo):
    pub = FakePublisher()
    report = _run(repo, FakeAgent(), "review", pub)
    assert report.state == "review"
    changes = [(e.status, e.state) for e in pub.of("state_changed")]
    assert changes == [("", "planning"), ("planning", "review")]
    [started] = pub.of("step_started")
    assert (started.state, started.step) == ("planning", "planning")
    [finished] = pub.of("step_finished")
    assert (finished.state, finished.step) == ("planning", "planning")
    ended = pub.of("run_ended")[0]
    assert ended.state == "review"
    assert ended.status not in ("ready", "in-progress")  # waits for a person


def test_cycle_cap_publishes_exhausted(repo):
    pub = FakePublisher()
    _run(repo, FakeAgent(verdicts={"check": "fail"}), "loop", pub)
    [ex] = pub.of("exhausted")
    assert (ex.state, ex.text) == ("needs-human", "cycle cap reached")
    assert pub.of("run_ended")[0].status == "needs-human"
    starts = [(e.state, e.visit, e.step) for e in pub.of("step_started")]
    ends = [(e.state, e.visit, e.step) for e in pub.of("step_finished")]
    assert starts == ends
    assert max(v for _, v, _ in starts) > 1  # the cycle visits a state again


def _stored_ready(ref):
    """What RunEvents publishes for a passed `mark_pr_ready` of `ref`."""
    model = Workflow.model_validate(
        yaml.safe_load("steps:\n  - {name: ready, action: mark_pr_ready}\n")
    )
    pub = FakePublisher()
    ev = RunEvents(pub)

    @dataclasses.dataclass
    class Sources:
        ticket: object
        tickets: object
        claims: object
        store: object

    ticket = types.SimpleNamespace(ref=ref)
    ev.observe(Sources(ticket, None, None, lambda *a: (None, None)))
    ev.bind("t", model)
    meta = ArtifactMeta(
        ticket=ref,
        workflow="t",
        step="ready",
        kind="action",
        round=1,
        attempt=1,
        outcome="pass",
    )
    ev.stored(meta)
    return pub.kinds()


def test_pr_ready_published_for_mark_pr_ready_pass_on_a_forge():
    assert _stored_ready("gh:o/r#1") == ["step_finished", "pr_ready"]


def test_a_local_run_skips_mark_pr_ready_and_publishes_no_pr_ready(repo):
    pub = FakePublisher()
    text = PLAIN + "  - {name: ready, action: mark_pr_ready}\n"
    report = _run(repo, FakeAgent(), _plain(repo, text, "r"), pub)
    assert report.finished == "done"
    assert [e.step for e in pub.of("step_finished")] == ["implement", "ready"]
    assert pub.of("pr_ready") == []
    assert _stored_ready("local:1") == ["step_finished"]


def test_halted_without_exhaustion_publishes_nothing():
    pub = FakePublisher()
    ev = RunEvents(pub)
    ev.observed = True
    ev.halted(Next(finished="needs-human", reason="x"))
    assert pub.events == []


def test_no_mux_no_publisher_and_no_behaviour_change(repo):
    opts = work_run.Options(workflow="t")
    with work_events.for_run(opts) as got:
        assert got is opts
    report = _run(repo, FakeAgent(), _plain(repo))
    assert report.finished == "done"
    assert not [t for t in threading.enumerate() if t.name == "hive-work-events"]


def test_in_a_mux_session_the_run_publishes_to_the_control_socket(
    repo, monkeypatch, short_tmp
):
    sock = short_tmp / "control.sock"
    monkeypatch.setenv("HIVE_TAKE_EVENTS", str(sock))
    srv = ControlServer(sock, pane_id="1", facts=dict)
    srv.start()
    try:
        report = _run(repo, FakeAgent(), _plain(repo))
    finally:
        srv.close()
    assert report.finished == "done"
    kinds = [e["kind"] for e in HUB.recent("local:1", 0)]
    assert kinds == ["step_started", "step_finished", "run_ended"]
    assert HUB.publishing("local:1") is False  # said bye


def test_a_crash_after_open_publishes_run_ended_error_and_reraises(repo, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("kaput")

    monkeypatch.setattr(work_run, "_drive", boom)
    pub = FakePublisher()
    with pytest.raises(RuntimeError):
        _run(repo, FakeAgent(), _plain(repo), pub)
    [ended] = pub.of("run_ended")
    assert (ended.status, ended.text) == ("error", "kaput")


def test_publisher_failure_never_fails_the_run(repo):
    report = _run(repo, FakeAgent(), _plain(repo), FakePublisher(fail=True))
    assert report.finished == "done"


def test_chat_finish_publishes_step_finished_and_run_ended(
    repo, monkeypatch, short_tmp
):
    from test_work_tab_run import TabMux

    from hive_cli.services import work_tab

    fake = TabMux()
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: fake)
    opts = work_run.Options(
        workflow="interactive",
        runners=RUNNERS,
        launch=FakeAgent(),
        headless=False,
        sleep=lambda s: None,
    )
    monkeypatch.setenv("HIVE_TICKET_TAB", "local:1")
    got = work_tab.run_here(
        "local:1",
        repo,
        opts,
        lambda o: work_run.run("local:1", repo, o),
        hive="/bin/hive",
    )
    taken = got.pane
    assert taken is not None
    sock = short_tmp / "control.sock"
    srv = ControlServer(sock, pane_id="1", facts=dict)
    srv.start()
    seen = []
    ready = threading.Event()

    def read():
        for msg in client.stream(sock, {"op": "events", "ticket": "local:1"}):
            if msg["type"] == "status":
                ready.set()
                continue
            seen.append(msg)
            if msg["kind"] == "run_ended":
                return

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    assert ready.wait(2)
    monkeypatch.chdir(taken.worktree)
    monkeypatch.setenv("HIVE_TAKE_TICKET", "local:1")
    monkeypatch.setenv("HIVE_TAKE_ID", taken.take_id)
    monkeypatch.setenv("HIVE_TAKE_SESSION", str(uuid.uuid4()))
    monkeypatch.setenv("HIVE_TAKE_EVENTS", str(sock))
    summary = repo / "summary.md"
    summary.write_text("Planned.\n")
    try:
        result = CycloptsTestRunner().invoke(
            app, ["work", "done", "--verdict", "pass", "--summary", str(summary)]
        )
        assert result.exit_code == 0, result.output
        reader.join(3)
    finally:
        srv.close()
    assert [m["kind"] for m in seen] == ["step_finished", "run_ended"]
    assert seen[0]["state"] == "planning"
    assert seen[1]["status"] == "ready"
    assert "recorded by the chat" in seen[1]["text"]


class Taken:
    ticket = "local:1"
    take_id = "abc"
    worktree = Path("/tmp")
    prompt = "go"


def _names(argv):
    names = set()
    for item in argv[2:]:
        if "=" not in item or item.startswith("-"):
            break
        names.add(item.partition("=")[0])
    return names


def test_step_pane_env_names_HIVE_TAKE_EVENTS(monkeypatch):
    monkeypatch.setattr(work_events.muxes, "get_mux", lambda: FakeMux(session="s"))
    argv = work_tab_panes.step_pane_argv(Taken(), {"PATH": "/bin"}, "sid")
    assert "HIVE_TAKE_EVENTS" in _names(argv)


def test_step_pane_env_has_no_HIVE_TAKE_EVENTS_without_a_session():
    argv = work_tab_panes.step_pane_argv(Taken(), {"PATH": "/bin"}, "sid")
    assert "HIVE_TAKE_EVENTS" not in _names(argv)
