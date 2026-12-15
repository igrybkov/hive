"""work/events.py: run events from artifacts and snapshots (pure)."""

from __future__ import annotations

import yaml

from hive_cli.work import events
from hive_cli.work.artifacts import ArtifactMeta, Finding, StateMove
from hive_cli.work.events import Snapshot, WorkEvent
from hive_cli.work.models import Workflow

T = "local:7"
NONE: frozenset[str] = frozenset()


def meta(step="implement", outcome="pass", kind="agent", round_=1, attempt=1, **kw):
    return ArtifactMeta(
        ticket=T,
        workflow="dev",
        step=step,
        kind=kind,
        round=round_,
        attempt=attempt,
        outcome=outcome,
        **kw,
    )


def kinds(evs):
    return [e.kind for e in evs]


def test_finished_step_gives_one_event_with_outcome_and_cost():
    (ev,) = events.from_artifact(T, meta(cost_usd=0.42), NONE)
    assert ev.kind == "step_finished"
    assert (ev.step, ev.outcome, ev.cost_usd, ev.round, ev.attempt) == (
        "implement",
        "pass",
        0.42,
        1,
        1,
    )
    assert ev.workflow == "dev" and ev.ticket == T


def test_error_kind_is_the_text_of_a_finished_error():
    (ev,) = events.from_artifact(T, meta(outcome="error", error_kind="timeout"), NONE)
    assert ev.text == "timeout"


def test_needs_input_gives_finished_and_question_with_options():
    m = meta(outcome="needs_input", question="Which DB?", options=["pg", "sqlite"])
    evs = events.from_artifact(T, m, NONE)
    assert kinds(evs) == ["step_finished", "question"]
    assert evs[1].text == "Which DB?"
    assert evs[1].options == ("pg", "sqlite")


def test_open_needs_decision_finding_gives_decision_event():
    f = Finding(
        id="F2", path="src/x.py", severity="major", body="why", needs_decision=True
    )
    gone = f.model_copy(update={"id": "F3", "status": "dismissed"})
    evs = events.from_artifact(T, meta(outcome="fail", findings=[f, gone]), NONE)
    assert kinds(evs) == ["step_finished", "decision"]
    assert evs[1].finding == "F2"
    assert evs[1].text == "[major] src/x.py: why"


GH = "gh:o/r#10"


def test_pass_of_a_mark_pr_ready_step_gives_pr_ready():
    ready = frozenset({("", "ready")})
    ok = events.from_artifact(GH, meta("ready", kind="action"), ready)
    assert kinds(ok) == ["step_finished", "pr_ready"]
    failed = events.from_artifact(GH, meta("ready", "fail", kind="action"), ready)
    assert kinds(failed) == ["step_finished"]
    other = events.from_artifact(GH, meta("open", kind="action"), ready)
    assert kinds(other) == ["step_finished"]


def test_a_local_ticket_skips_mark_pr_ready_so_no_pr_ready():
    ready = frozenset({("", "ready")})
    evs = events.from_artifact(T, meta("ready", kind="action"), ready)
    assert kinds(evs) == ["step_finished"]


def test_a_step_named_like_the_ready_step_elsewhere_is_not_pr_ready():
    ready = frozenset({("ship", "ready")})
    nested = events.from_artifact(GH, meta("ship@1/check/ready", kind="action"), ready)
    other_state = events.from_artifact(GH, meta("dev@1/ready", kind="action"), ready)
    agent = events.from_artifact(GH, meta("ship@1/ready"), ready)
    assert kinds(nested) == kinds(other_state) == kinds(agent) == ["step_finished"]


def _record(capped=False):
    move = StateMove(from_="dev", to="review", visit=1, by="agent", capped=capped)
    return meta("@state", kind="state", state_move=move)


def test_state_record_gives_state_changed():
    (ev,) = events.from_artifact(T, _record(), NONE)
    assert ev.kind == "state_changed"
    assert (ev.state, ev.status, ev.text) == ("review", "dev", "by agent")


def test_capped_state_record_also_gives_exhausted():
    evs = events.from_artifact(T, _record(capped=True), NONE)
    assert kinds(evs) == ["state_changed", "exhausted"]
    assert evs[1].text == "cycle cap reached"


def test_restart_record_gives_nothing():
    m = meta("@restart", kind="restart", restart_from="verify")
    assert events.from_artifact(T, m, NONE) == []


def test_state_artifact_step_is_split_into_state_and_path():
    (ev,) = events.from_artifact(T, meta("development@2/verify/test"), NONE)
    assert (ev.state, ev.step) == ("development", "verify/test")
    assert events.split_step("plain/path") == ("", "plain/path")


def test_pr_ready_of_a_state_step_matches_its_state_and_path():
    evs = events.from_artifact(
        GH, meta("ship@1/ready", kind="action"), frozenset({("ship", "ready")})
    )
    assert kinds(evs) == ["step_finished", "pr_ready"]


def test_started_lists_only_new_steps():
    evs = events.started(T, "dev", "", frozenset({"a"}), frozenset({"a", "b", "c"}))
    assert [(e.kind, e.step) for e in evs] == [
        ("step_started", "b"),
        ("step_started", "c"),
    ]


def test_started_splits_state_keys():
    (ev,) = events.started(T, "dev", "", NONE, frozenset({"dev@1/implement"}))
    assert (ev.state, ev.step) == ("dev", "implement")


def snap(*metas, held=False, running=(), status="in-progress", state=""):
    return Snapshot(status, state, held, frozenset(running), tuple(metas), "dev")


def test_diff_new_artifacts_in_created_order():
    old = meta("a", created="2026-01-01T00:00:00Z")
    late = meta("c", created="2026-01-01T00:00:09Z")
    early = meta("b", created="2026-01-01T00:00:05Z")
    evs = events.diff(T, snap(old), snap(old, late, early), NONE)
    assert [e.step for e in evs] == ["b", "c"]


def test_diff_held_to_free_gives_run_ended_with_status_and_state():
    evs = events.diff(
        T,
        snap(held=True, running=["x"]),
        snap(status="needs-human", state="review"),
        NONE,
    )
    (ev,) = evs
    assert ev.kind == "run_ended"
    assert (ev.status, ev.state) == ("needs-human", "review")


def test_diff_gives_started_while_held():
    evs = events.diff(T, snap(held=True), snap(held=True, running=["impl"]), NONE)
    assert [(e.kind, e.step) for e in evs] == [("step_started", "impl")]


def test_text_is_cut_to_text_max():
    m = meta(outcome="needs_input", question="q" * 5000)
    evs = events.from_artifact(T, m, NONE)
    assert len(evs[1].text) == events.TEXT_MAX
    back = WorkEvent.from_dict({"ticket": T, "kind": "question", "text": "x" * 5000})
    assert back is not None and len(back.text) == events.TEXT_MAX


def test_from_dict_rejects_unknown_kind_and_bad_types():
    assert WorkEvent.from_dict({"ticket": T, "kind": "nope"}) is None
    assert WorkEvent.from_dict({"kind": "question"}) is None
    assert WorkEvent.from_dict({"ticket": T, "kind": "question", "round": "1"}) is None
    assert WorkEvent.from_dict({"ticket": T, "kind": "question", "round": True}) is None
    assert (
        WorkEvent.from_dict({"ticket": T, "kind": "question", "options": [1]}) is None
    )
    assert WorkEvent.from_dict("text") is None
    ok = WorkEvent.from_dict({"ticket": T, "kind": "question", "pid": 3, "seq": 1})
    assert ok is not None  # unknown keys are ignored


def test_round_trip():
    ev = WorkEvent(
        T,
        "question",
        workflow="dev",
        step="a",
        round=2,
        attempt=1,
        cost_usd=1.5,
        text="q",
        options=("x", "y"),
        at=12.0,
    )
    assert WorkEvent.from_dict(ev.to_dict()) == ev


def test_key_matches_pushed_and_polled_events():
    a = WorkEvent(T, "step_finished", step="a", round=1, attempt=1, at=1.0)
    b = WorkEvent(T, "step_finished", step="a", round=1, attempt=1, at=9.0)
    assert a.key() == b.key()


def test_two_visits_of_one_state_have_different_keys():
    (a,) = events.from_artifact(T, meta("build@1/build"), NONE)
    (b,) = events.from_artifact(T, meta("build@2/build"), NONE)
    assert (a.state, a.visit, a.step) == ("build", 1, "build")
    assert b.visit == 2
    assert a.key() != b.key()


def test_started_keeps_the_visit():
    (ev,) = events.started(T, "dev", "", NONE, frozenset({"build@3/build"}))
    assert (ev.state, ev.visit, ev.step) == ("build", 3, "build")


def test_pr_ready_steps_walks_steps_parallel_loops_and_state_pipelines():
    steps = Workflow.model_validate(
        yaml.safe_load("""
steps:
  - {name: impl, prompt: x}
  - name: verify
    loop: {max: 2}
    steps:
      - name: both
        parallel:
          - {name: go, action: mark_pr_ready}
          - {name: t, shell: "true"}
  - {name: open, action: open_pr}
""")
    )
    assert events.pr_ready_steps(steps) == frozenset({("", "verify/both/go")})
    states = Workflow.model_validate(
        yaml.safe_load("""
defaults: {agent: claude}
states:
  dev:
    steps:
      - {name: impl, prompt: x}
      - {name: ready, action: mark_pr_ready}
    next: review
  review: {human: true, moves: [dev, done]}
""")
    )
    assert events.pr_ready_steps(states) == frozenset({("dev", "ready")})
