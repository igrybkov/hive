"""advance(): the pure run engine, driven by scripted outcomes.

`drive()` plays the runner: it asks `advance` what to run, writes one
artifact per run from a script, and repeats until the run finishes or waits.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
import yaml

from hive_cli.config.work import WorkConfig
from hive_cli.work import engine as _engine
from hive_cli.work.artifacts import ArtifactMeta, Finding
from hive_cli.work.common import parse_duration
from hive_cli.work.engine import (
    RESTART_STEP,
    Next,
    advance,
    current,
    frontier,
    open_questions,
)
from hive_cli.work.models import Workflow

Script = Callable[[str, int, int], str]  # (path, round, attempt) -> outcome


def wf(text: str) -> Workflow:
    return Workflow.model_validate(yaml.safe_load(text))


def meta(path, round_, attempt, outcome, kind="agent", findings=()):
    return ArtifactMeta(
        ticket="local:1",
        workflow="t",
        step=path,
        kind=kind,
        round=round_,
        attempt=attempt,
        outcome=outcome,
        findings=list(findings),
    )


def drive(workflow: Workflow, script: Script, limit: int = 50):
    artifacts: list[ArtifactMeta] = []
    log: list[tuple[str, int, int]] = []
    for _ in range(limit):
        nxt = advance(workflow, artifacts)
        assert advance(workflow, artifacts) == nxt  # idempotent
        if nxt.finished or not nxt.runs:
            return nxt, log, artifacts
        for run in nxt.runs:
            outcome = script(run.path, run.round, run.attempt)
            log.append((run.path, run.round, run.attempt))
            artifacts.append(meta(run.path, run.round, run.attempt, outcome, run.kind))
    raise AssertionError("run did not settle")


def always(outcome: str) -> Script:
    return lambda path, r, a: outcome


VERIFY = """
steps:
  - {name: implement, prompt: x}
  - name: verify
    loop:
      max: 3
      fix: {resume: implement, prompt: fix it}
    steps:
      - name: checks
        parallel:
          - {name: test, shell: make test}
          - {name: review, prompt: review}
      - {name: gate, shell: "true"}
  - {name: ready, action: mark_pr_ready}
"""


def test_passes_first_time():
    nxt, log, _ = drive(wf(VERIFY), always("pass"))
    assert nxt == Next(finished="done", reason="every step passed")
    assert [p for p, _, _ in log] == [
        "implement",
        "verify/checks/test",
        "verify/checks/review",
        "verify/gate",
        "ready",
    ]


def test_parallel_children_start_together():
    nxt = advance(wf(VERIFY), [meta("implement", 1, 1, "pass")])
    assert [r.path for r in nxt.runs] == ["verify/checks/test", "verify/checks/review"]


def test_fails_tests_once_then_fixed():
    def script(path, r, a):
        return "fail" if (path, r) == ("verify/checks/test", 1) else "pass"

    nxt, log, _ = drive(wf(VERIFY), script)
    assert nxt.finished == "done"
    assert ("verify/fix", 1, 1) in log
    assert ("verify/checks/test", 2, 1) in log
    # Round 1's gate never ran: the failed parallel block ended the body.
    assert ("verify/gate", 1, 1) not in log


def test_fixer_gets_batched_feedback_and_resume_target():
    workflow = wf(VERIFY)
    arts = [
        meta("implement", 1, 1, "pass"),
        meta("verify/checks/test", 1, 1, "fail", "shell"),
        meta("verify/checks/review", 1, 1, "fail"),
    ]
    summaries = {("verify/checks/test", 1, 1): "2 tests failed"}
    (run,) = advance(workflow, arts, summaries=summaries).runs
    assert (run.path, run.kind, run.round, run.resume) == (
        "verify/fix",
        "fix",
        1,
        "implement",
    )
    assert [f.step for f in run.feedback] == [
        "verify/checks/test",
        "verify/checks/review",
    ]
    assert run.feedback[0].summary == "2 tests failed"


def test_exhausts_max():
    def script(path, r, a):
        return "fail" if path == "verify/checks/test" else "pass"

    nxt, log, _ = drive(wf(VERIFY), script)
    assert nxt.finished == "needs-human"
    assert nxt.reason == "verify: failed 3 rounds"
    assert [x for x in log if x[0] == "verify/fix"] == [
        ("verify/fix", 1, 1),
        ("verify/fix", 2, 1),
    ]


def test_on_exhausted_fail_fails_the_run():
    text = VERIFY.replace("max: 3", "max: 2\n      on_exhausted: fail")
    nxt, _, _ = drive(wf(text), lambda p, r, a: "fail" if "test" in p else "pass")
    assert nxt.finished == "failed"


def _finding(severity="critical", fid="F1"):
    return Finding(id=fid, path="a.py", severity=severity, body="bad")


def test_stop_if_no_progress():
    text = VERIFY.replace("max: 3", "max: 5\n      stop_if_no_progress: true")
    workflow = wf(text)
    arts = [meta("implement", 1, 1, "pass")]
    for r in (1, 2):
        arts += [
            meta("verify/checks/test", r, 1, "pass", "shell"),
            meta("verify/checks/review", r, 1, "fail", findings=[_finding()]),
        ]
        if r == 1:
            arts.append(meta("verify/fix", 1, 1, "pass", "fix"))
    nxt = advance(workflow, arts)
    assert nxt.finished == "needs-human"
    assert nxt.reason == "verify: no progress"


def _dismissed(severity="critical", fid="F1"):
    return _finding(severity, fid).model_copy(update={"status": "dismissed"})


def _no_progress_run(round2_findings):
    arts = [meta("implement", 1, 1, "pass")]
    arts += [
        meta("verify/checks/test", 1, 1, "pass", "shell"),
        meta(
            "verify/checks/review",
            1,
            1,
            "fail",
            findings=[_finding(fid="F1"), _finding(fid="F2")],
        ),
        meta("verify/fix", 1, 1, "pass", "fix"),
        meta("verify/checks/test", 2, 1, "pass", "shell"),
        meta("verify/checks/review", 2, 1, "fail", findings=round2_findings),
    ]
    text = VERIFY.replace("max: 3", "max: 5\n      stop_if_no_progress: true")
    return advance(wf(text), arts)


def test_without_a_dismissal_there_is_no_progress():
    nxt = _no_progress_run([_finding(fid="F1"), _finding(fid="F2")])
    assert nxt.reason == "verify: no progress"


def test_a_dismissed_finding_counts_as_progress():
    (run,) = _no_progress_run([_finding(fid="F1"), _dismissed(fid="F2")]).runs
    assert (run.path, run.round) == ("verify/fix", 2)
    # the fixer gets only what still counts
    (fb,) = run.feedback
    assert [f.id for f in fb.shown] == ["F1"]
    assert [f.id for f in fb.findings] == ["F1", "F2"]


def test_a_failed_step_with_all_findings_dismissed_counts_zero():
    arts = [
        meta("implement", 1, 1, "pass"),
        meta("verify/checks/test", 1, 1, "pass", "shell"),
        meta("verify/checks/review", 1, 1, "fail", findings=[_finding()]),
        meta("verify/fix", 1, 1, "pass", "fix"),
        meta("verify/checks/test", 2, 1, "pass", "shell"),
        meta("verify/checks/review", 2, 1, "fail", findings=[_dismissed()]),
    ]
    text = VERIFY.replace("max: 3", "max: 5\n      stop_if_no_progress: true")
    (run,) = advance(wf(text), arts).runs
    assert (run.path, run.round) == ("verify/fix", 2)


def test_a_failed_step_with_no_findings_still_counts_one():
    assert _engine._problem_count([_engine.Feedback("s", "agent", "")]) == 1
    nits = _engine.Feedback("s", "agent", "", (_dismissed("nit"),))
    assert _engine._problem_count([nits]) == 1


def test_progress_keeps_looping():
    text = VERIFY.replace("max: 3", "max: 5\n      stop_if_no_progress: true")
    arts = [
        meta("implement", 1, 1, "pass"),
        meta("verify/checks/test", 1, 1, "pass", "shell"),
        meta(
            "verify/checks/review",
            1,
            1,
            "fail",
            findings=[_finding(fid="F1"), _finding(fid="F2")],
        ),
        meta("verify/fix", 1, 1, "pass", "fix"),
        meta("verify/checks/test", 2, 1, "pass", "shell"),
        meta("verify/checks/review", 2, 1, "fail", findings=[_finding()]),
    ]
    (run,) = advance(wf(text), arts).runs
    assert (run.path, run.round) == ("verify/fix", 2)


def test_error_retries_without_using_a_round():
    def script(path, r, a):
        if path == "verify/checks/review" and a <= 2:
            return "error"
        return "pass"

    nxt, log, _ = drive(wf(VERIFY), script)
    assert nxt.finished == "done"
    reviews = [x for x in log if x[0] == "verify/checks/review"]
    assert reviews == [
        ("verify/checks/review", 1, 1),
        ("verify/checks/review", 1, 2),
        ("verify/checks/review", 1, 3),
    ]
    assert all(r == 1 for _, r, _ in log)


def test_errors_give_up_after_retries():
    nxt, log, _ = drive(wf("steps:\n  - {name: a, prompt: x}\n"), always("error"))
    assert nxt.finished == "needs-human"
    assert len(log) == 4  # first try + 3 retries


def _with(found, path, outcome, **kw):
    """Append one more attempt of `path` (round 1) to `found`."""
    attempt = 1 + sum(1 for m in found if m.step == path)
    found.append(meta(path, 1, attempt, outcome).model_copy(update=kw))
    return found


def test_deterministic_errors_skip_retries():
    workflow = wf("steps:\n  - {name: a, prompt: x}\n")
    for kind in ("startup", "bad_flag"):
        nxt = advance(workflow, _with([], "a", "error", error_kind=kind))
        assert nxt.finished == "needs-human"
        assert nxt.reason == f"a: {kind} error, not retried"


def test_usage_limit_with_reset_time_does_not_use_retries():
    workflow = wf("steps:\n  - {name: a, prompt: x}\n")
    found: list[ArtifactMeta] = []
    for _ in range(6):
        _with(
            found,
            "a",
            "error",
            error_kind="usage_limit",
            retry_at="2026-12-10T20:00:00Z",
        )
    nxt = advance(workflow, found)
    assert [(r.path, r.attempt) for r in nxt.runs] == [("a", 7)]


def test_usage_limit_without_reset_time_does_not_use_error_retries():
    workflow = wf("steps:\n  - {name: a, prompt: x}\n")
    found: list[ArtifactMeta] = []
    for _ in range(4):
        _with(found, "a", "error", error_kind="usage_limit")
    nxt = advance(workflow, found, error_retries=3)
    assert nxt.finished is None
    assert [(r.path, r.attempt) for r in nxt.runs] == [("a", 5)]


def test_usage_limit_without_reset_time_stops_after_its_own_budget():
    workflow = wf("steps:\n  - {name: a, prompt: x}\n")
    budget = _engine.LIMIT_GUESSES
    found: list[ArtifactMeta] = []
    for _ in range(budget):
        _with(found, "a", "error", error_kind="usage_limit")
    nxt = advance(workflow, found)
    assert [(r.path, r.attempt) for r in nxt.runs] == [("a", budget + 1)]
    _with(found, "a", "error", error_kind="usage_limit")
    nxt = advance(workflow, found)
    assert nxt.finished == "needs-human"
    assert nxt.reason == f"a: usage limit with no reset time after {budget + 1} tries"


def test_guessed_limits_and_errors_have_separate_budgets():
    workflow = wf("steps:\n  - {name: a, prompt: x}\n")
    found: list[ArtifactMeta] = []
    for n in range(_engine.LIMIT_GUESSES):
        _with(found, "a", "error", error_kind="usage_limit")
        if n < 3:
            _with(found, "a", "error")
    nxt = advance(workflow, found, error_retries=3)
    assert nxt.finished is None and len(nxt.runs) == 1
    _with(found, "a", "error")
    nxt = advance(workflow, found, error_retries=3)
    assert nxt.finished == "needs-human"
    assert nxt.reason == "a: still failing with errors after 4 tries"


def test_step_that_exits_without_done_fails_the_run():
    # The runner records a step that exits without `hive work done` as fail.
    workflow = wf("steps:\n  - {name: a, prompt: x}\n  - {name: b, prompt: y}\n")
    nxt, log, _ = drive(workflow, lambda p, r, a: "fail" if p == "a" else "pass")
    assert nxt.finished == "failed"
    assert nxt.reason == "failed: a"
    assert log == [("a", 1, 1)]


def test_retry_flaky_shell():
    workflow = wf("steps:\n  - {name: t, shell: make, retry_flaky: 1}\n")
    nxt, log, _ = drive(workflow, lambda p, r, a: "fail" if a == 1 else "pass")
    assert nxt.finished == "done"
    assert log == [("t", 1, 1), ("t", 1, 2)]


def test_needs_input_waits_and_answer_continues():
    workflow = wf("steps:\n  - {name: plan, prompt: x}\n  - {name: b, shell: y}\n")
    arts = [meta("plan", 1, 1, "needs_input")]
    nxt = advance(workflow, arts)
    assert nxt == Next(waiting=("plan",))
    arts.append(meta("plan", 1, 2, "pass"))
    (run,) = advance(workflow, arts).runs
    assert run.path == "b"


def test_parallel_waits_for_all_even_after_a_failure():
    workflow = wf(
        "steps:\n  - name: p\n    parallel:\n"
        "      - {name: a, shell: x}\n      - {name: b, shell: y}\n"
    )
    nxt = advance(workflow, [meta("p/a", 1, 1, "fail", "shell")])
    assert [r.path for r in nxt.runs] == ["p/b"]
    nxt = advance(
        workflow,
        [meta("p/a", 1, 1, "fail", "shell"), meta("p/b", 1, 1, "pass", "shell")],
    )
    assert nxt.finished == "failed"


# --- restarts: a changed workflow or repo reruns the block where the run stood


def restart(epoch: int, step: str) -> ArtifactMeta:
    return ArtifactMeta(
        ticket="local:1",
        workflow="t",
        step=RESTART_STEP,
        kind="restart",
        round=1,
        attempt=epoch,
        epoch=epoch,
        restart_from=step,
        outcome="pass",
    )


def drive_from(workflow: Workflow, artifacts, script: Script, epoch: int):
    """drive(), continuing from `artifacts` and writing into `epoch`."""
    artifacts = list(artifacts)
    log: list[tuple[str, int, int]] = []
    for _ in range(50):
        nxt = advance(workflow, artifacts)
        if nxt.finished or not nxt.runs:
            return nxt, log
        for run in nxt.runs:
            outcome = script(run.path, run.round, run.attempt)
            log.append((run.path, run.round, run.attempt))
            item = meta(run.path, run.round, run.attempt, outcome, run.kind)
            artifacts.append(item.model_copy(update={"epoch": epoch}))
    raise AssertionError("run did not settle")


def exhausted_run():
    """VERIFY with tests that never pass: needs-human after 3 rounds."""
    script = lambda p, r, a: "fail" if p == "verify/checks/test" else "pass"  # noqa: E731
    nxt, _, artifacts = drive(wf(VERIFY), script)
    assert nxt.finished == "needs-human"
    return artifacts


def test_restart_reruns_the_block_with_fresh_rounds_and_keeps_earlier_steps():
    artifacts = [*exhausted_run(), restart(2, "verify")]
    nxt, log = drive_from(wf(VERIFY), artifacts, always("pass"), epoch=2)
    assert nxt.finished == "done"
    # implement is kept; verify starts at round 1 again, and attempts continue
    # after the old ones so no artifact key is reused.
    assert log[:3] == [
        ("verify/checks/test", 1, 2),
        ("verify/checks/review", 1, 2),
        ("verify/gate", 1, 1),
    ]
    assert ("implement", 1, 2) not in log


def test_a_restarted_loop_gets_max_rounds_again():
    artifacts = [*exhausted_run(), restart(2, "verify")]
    script = lambda p, r, a: "fail" if p == "verify/checks/test" else "pass"  # noqa: E731
    nxt, log = drive_from(wf(VERIFY), artifacts, script, epoch=2)
    assert nxt.finished == "needs-human"
    assert {r for p, r, _ in log if p == "verify/checks/test"} == {1, 2, 3}


def test_restart_from_the_first_step_reruns_everything():
    _, _, artifacts = drive(wf(VERIFY), always("pass"))
    nxt, log = drive_from(
        wf(VERIFY), [*artifacts, restart(2, "implement")], always("pass"), epoch=2
    )
    assert nxt.finished == "done"
    assert log[0] == ("implement", 1, 2)
    assert ("ready", 1, 2) in log


def test_restart_resets_the_error_count():
    flow = wf("steps:\n  - {name: a, shell: x}\n")
    _, _, artifacts = drive(flow, always("error"))
    assert advance(flow, artifacts).finished == "needs-human"
    nxt = advance(flow, [*artifacts, restart(2, "a")])
    assert [(r.path, r.attempt) for r in nxt.runs] == [("a", 5)]


def test_later_restarts_keep_what_an_earlier_one_kept():
    _, _, artifacts = drive(wf(VERIFY), always("pass"))
    marks = [restart(2, "ready"), restart(3, "ready")]
    nxt = advance(wf(VERIFY), [*artifacts, *marks])
    assert [r.path for r in nxt.runs] == ["ready"]


def test_unknown_restart_step_reruns_everything():
    _, _, artifacts = drive(wf(VERIFY), always("pass"))
    nxt = advance(wf(VERIFY), [*artifacts, restart(2, "gone")])
    assert [r.path for r in nxt.runs] == ["implement"]


def test_a_workflow_loop_restarts_whole():
    flow = wf(
        "loop: {max: 2}\nsteps:\n  - {name: a, shell: x}\n  - {name: b, shell: y}\n"
    )
    _, _, artifacts = drive(flow, always("pass"))
    nxt = advance(flow, [*artifacts, restart(2, "b")])
    assert [r.path for r in nxt.runs] == ["a"]


def test_frontier_is_the_top_level_step_where_the_run_stands():
    assert frontier(wf(VERIFY), []) == "implement"
    assert frontier(wf(VERIFY), exhausted_run()) == "verify"
    _, _, done = drive(wf(VERIFY), always("pass"))
    assert frontier(wf(VERIFY), done) is None


def test_current_drops_stale_artifacts_and_restart_records():
    old = exhausted_run()
    kept = current(wf(VERIFY), [*old, restart(2, "verify")])
    assert [m.step for m in kept] == ["implement"]


# --- resume: self: a looped agent step continues its own session


LOOPED = """
steps:
  - name: verify
    loop: {max: 3}
    steps:
      - {name: review, prompt: review, resume: self}
"""


def said(path, round_, attempt, outcome, session, **kw):
    """An agent artifact that recorded a session id."""
    item = meta(path, round_, attempt, outcome)
    return item.model_copy(update={"session_id": session, **kw})


def test_round_one_starts_fresh():
    (run,) = advance(wf(LOOPED), []).runs
    assert (run.round, run.resume_session) == (1, None)


def test_a_later_round_resumes_the_newest_earlier_round():
    artifacts = [said("verify/review", 1, 1, "fail", "s1")]
    (run,) = advance(wf(LOOPED), artifacts).runs
    assert (run.round, run.resume_session) == (2, "s1")
    artifacts.append(said("verify/review", 2, 1, "fail", "s2"))
    (run,) = advance(wf(LOOPED), artifacts).runs
    assert (run.round, run.resume_session) == (3, "s2")


def test_a_retry_in_the_same_round_resumes_the_earlier_round_not_the_crash():
    artifacts = [
        said("verify/review", 1, 1, "fail", "s1"),
        said("verify/review", 2, 1, "error", "crashed"),
    ]
    (run,) = advance(wf(LOOPED), artifacts).runs
    assert (run.round, run.attempt, run.resume_session) == (2, 2, "s1")


def test_without_resume_self_every_round_starts_fresh():
    flow = wf(LOOPED.replace(", resume: self", ""))
    (run,) = advance(flow, [said("verify/review", 1, 1, "fail", "s1")]).runs
    assert (run.round, run.resume_session) == (2, None)


def test_a_restart_drops_the_old_sessions():
    old = [
        said("verify/review", 1, 1, "fail", "s1"),
        said("verify/review", 2, 1, "fail", "s2"),
    ]
    artifacts = [*old, restart(2, "verify")]
    (run,) = advance(wf(LOOPED), artifacts).runs
    assert (run.round, run.resume_session) == (1, None)
    fresh = said("verify/review", 1, 2, "fail", "s3").model_copy(update={"epoch": 2})
    (run,) = advance(wf(LOOPED), [*artifacts, fresh]).runs
    assert (run.round, run.resume_session) == (2, "s3")


def test_a_session_of_another_agent_is_not_resumed():
    flow = wf(LOOPED.replace("resume: self", "resume: self, agent: codex"))
    artifacts = [said("verify/review", 1, 1, "fail", "s1", agent="claude")]
    (run,) = advance(flow, artifacts).runs
    assert (run.round, run.resume_session) == (2, None)
    artifacts = [said("verify/review", 1, 1, "fail", "s1", agent="codex")]
    (run,) = advance(flow, artifacts).runs
    assert run.resume_session == "s1"


# ---------------------------------------------------------------------------
# Answers (needs_input) and stopped steps
# ---------------------------------------------------------------------------

TWO = "steps:\n  - {name: plan, prompt: x}\n  - {name: b, shell: y}\n"


def test_answered_question_runs_the_next_attempt_with_the_answer():
    arts = [meta("plan", 1, 1, "needs_input")]
    (run,) = advance(wf(TWO), arts, answers={("plan", 1, 1): "use sqlite"}).runs
    assert (run.path, run.attempt, run.answer) == ("plan", 2, "use sqlite")
    assert run.resume is None  # resume is the fixer's link to another step


def test_unanswered_question_keeps_waiting():
    arts = [meta("plan", 1, 1, "needs_input")]
    assert advance(wf(TWO), arts, answers={}) == Next(waiting=("plan",))


def test_asked_again_waits_on_the_new_attempt():
    arts = [meta("plan", 1, 1, "needs_input"), meta("plan", 1, 2, "needs_input")]
    old = {("plan", 1, 1): "first answer"}
    assert advance(wf(TWO), arts, answers=old) == Next(waiting=("plan",))
    both = {**old, ("plan", 1, 2): "second answer"}
    (run,) = advance(wf(TWO), arts, answers=both).runs
    assert (run.attempt, run.answer) == (3, "second answer")


def test_answers_do_not_count_as_error_retries():
    arts = [meta("plan", 1, a, "needs_input") for a in range(1, 6)]
    answers = {("plan", 1, a): "go" for a in range(1, 6)}
    (run,) = advance(wf(TWO), arts, answers=answers, error_retries=1).runs
    assert run.attempt == 6


def test_a_fixer_that_asks_gets_its_answer_not_the_resume_target():
    arts = [
        meta("implement", 1, 1, "pass"),
        meta("verify/checks/test", 1, 1, "fail", "shell"),
        meta("verify/checks/review", 1, 1, "pass"),
        meta("verify/fix", 1, 1, "needs_input", "fix"),
    ]
    (run,) = advance(wf(VERIFY), arts, answers={("verify/fix", 1, 1): "yes"}).runs
    assert (run.path, run.attempt, run.answer) == ("verify/fix", 2, "yes")
    assert run.resume == "implement"  # unchanged: the executor picks the session


def test_parallel_sibling_runs_while_one_step_waits():
    arts = [
        meta("implement", 1, 1, "pass"),
        meta("verify/checks/review", 1, 1, "needs_input"),
    ]
    nxt = advance(wf(VERIFY), arts)
    assert [r.path for r in nxt.runs] == ["verify/checks/test"]
    assert nxt.waiting == ("verify/checks/review",)


def test_stopped_attempts_do_not_count_as_errors():
    workflow = wf("steps:\n  - {name: a, prompt: x}\n")
    found: list[ArtifactMeta] = []
    for _ in range(5):
        _with(found, "a", "error", error_kind="stopped")
    nxt = advance(workflow, found, error_retries=1)
    assert [(r.path, r.attempt, r.answer) for r in nxt.runs] == [("a", 6, None)]
    # Real errors after stops still count, and only they do.
    _with(found, "a", "error")
    _with(found, "a", "error")
    assert advance(workflow, found, error_retries=1).finished == "needs-human"


# --- open questions: what `hive work answer` and `attach` may pick

B_STEPS = "      - {name: plan, prompt: p}\n      - {name: implement, prompt: i}\n"
ASKING_LOOP = (
    "steps:\n  - name: v\n    loop: {max: 3}\n    steps:\n"
    "      - {name: check, prompt: c}\n"
)


def test_open_questions_are_the_waiting_attempts():
    arts = [meta("plan", 1, 1, "pass"), meta("plan", 1, 2, "needs_input")]
    (asked,) = open_questions(wf(TWO), arts)
    assert asked.key == ("plan", 1, 2)
    assert open_questions(wf(TWO), arts, answers={("plan", 1, 2): "x"}) == []


def test_a_question_a_restart_dropped_is_not_open():
    flow = wf("steps:\n  - name: b\n    steps:\n" + B_STEPS)
    arts = [meta("b/plan", 1, 1, "pass"), meta("b/implement", 1, 1, "needs_input")]
    assert [m.step for m in open_questions(flow, arts)] == ["b/implement"]
    # Rerun from b: plan is pending again, the old question no longer counts.
    assert open_questions(flow, [*arts, restart(2, "b")]) == []


def test_an_old_epochs_higher_round_does_not_hide_a_new_question():
    flow = wf(ASKING_LOOP)
    old = meta("v/check", 3, 1, "fail", "shell")
    new = meta("v/check", 1, 2, "needs_input").model_copy(update={"epoch": 2})
    (asked,) = open_questions(flow, [old, restart(2, "v"), new])
    assert asked.key == ("v/check", 1, 2)


def test_the_open_question_is_in_the_current_round():
    flow = wf(ASKING_LOOP.replace("loop: {max: 3}", "loop: {max: 3, fix: {prompt: f}}"))
    arts = [
        meta("v/check", 1, 1, "fail"),
        meta("v/check", 1, 2, "fail"),
        meta("v/fix", 1, 1, "pass", "fix"),
        meta("v/check", 2, 1, "needs_input"),
    ]
    (asked,) = open_questions(flow, arts, answers={})
    assert asked.key == ("v/check", 2, 1)


# --- an answer is delivered until an attempt after it ends normally


def _answered_then(*later):
    arts = [meta("plan", 1, 1, "needs_input")]
    for n, (outcome, kind) in enumerate(later, start=2):
        arts.append(meta("plan", 1, n, outcome).model_copy(update={"error_kind": kind}))
    return arts


def test_an_answer_whose_delivery_was_stopped_is_sent_again():
    arts = _answered_then(("error", "stopped"))
    (run,) = advance(wf(TWO), arts, answers={("plan", 1, 1): "use sqlite"}).runs
    assert (run.attempt, run.answer) == (3, "use sqlite")


def test_an_answer_whose_delivery_crashed_is_sent_again():
    arts = _answered_then(("error", None), ("error", "timeout"))
    (run,) = advance(wf(TWO), arts, answers={("plan", 1, 1): "go"}).runs
    assert (run.attempt, run.answer) == (4, "go")


def test_errors_after_an_answer_still_count_as_retries():
    arts = _answered_then(("error", None), ("error", None))
    nxt = advance(wf(TWO), arts, answers={("plan", 1, 1): "go"}, error_retries=1)
    assert nxt.finished == "needs-human"


def test_a_delivered_answer_is_not_sent_again():
    arts = _answered_then(("fail", None))
    nxt = advance(wf(TWO), arts, answers={("plan", 1, 1): "go"})
    assert nxt.finished == "failed"
    # Asked again after the answer: the new question waits for its own.
    again = _answered_then(("needs_input", None), ("error", None))
    (run,) = advance(wf(TWO), again, answers={("plan", 1, 1): "go"}).runs
    assert run.answer is None


def _tries(*outcomes, **extra):
    return [
        meta("s", 1, i + 1, o).model_copy(update=extra if o == "error" else {})
        for i, o in enumerate(outcomes)
    ]


@pytest.mark.parametrize(
    ("tries", "wait"),
    [
        ([], 0.0),
        (_tries("fail"), 0.0),
        (_tries("error"), 30.0),
        (_tries("error", "error"), 120.0),
        (_tries("error", "error", "error", "error"), 300.0),
        (_tries("error", "pass"), 0.0),  # the last try decides
        (_tries("error", error_kind="stopped"), 0.0),  # a stop never counts
        (_tries("error", retry_at="2026-01-01T00:00:00Z"), 0.0),  # a limit waits
        (_tries("error", error_kind="usage_limit"), 1800.0),  # no reset: a guess
        (_tries("error", "error", "error", error_kind="usage_limit"), 1800.0),
        (_tries(*["error"] * 5, error_kind="usage_limit"), 1800.0),  # past retries
        (
            _tries("error", error_kind="usage_limit", retry_at="2026-01-01T00:00:00Z"),
            0.0,
        ),
        # A rate limit is a plain error: the short waits, never the guess.
        (_tries("error", error_kind="rate_limit"), 30.0),
        (_tries("error", "error", error_kind="rate_limit"), 120.0),
        (_tries("error", "error", "error", error_kind="rate_limit"), 300.0),
        (
            _tries("error", error_kind="rate_limit", retry_at="2026-01-01T00:00:00Z"),
            0.0,
        ),
    ],
)
def test_backoff(tries, wait):
    assert _engine.backoff([("s", 1)], tries) == wait


def test_backoff_limit_wait_is_the_callers():
    tries = _tries("error", error_kind="usage_limit")
    assert _engine.backoff([("s", 1)], tries, limit_wait=600.0) == 600.0


def test_backoff_after_guessed_limits_counts_only_errors():
    tries = [
        *_tries("error", "error", error_kind="usage_limit"),
        meta("s", 1, 3, "error"),
    ]
    assert _engine.backoff([("s", 1)], tries) == 30.0


@pytest.mark.parametrize(
    ("tries", "guessed", "counts"),
    [
        (_tries("error", error_kind="usage_limit"), True, False),
        (
            _tries("error", error_kind="usage_limit", retry_at="2026-01-01T00:00:00Z"),
            False,
            False,
        ),
        (_tries("error"), False, True),
        (_tries("error", error_kind="rate_limit"), False, True),
        (
            [meta("s", 1, 1, "pass").model_copy(update={"error_kind": "usage_limit"})],
            False,
            False,
        ),
    ],
)
def test_guessed_limit_and_counts_as_error(tries, guessed, counts):
    assert _engine.guessed_limit(tries[0]) is guessed
    assert _engine.counts_as_error(tries[0]) is counts


def test_limit_guesses_spread_the_default_cap():
    cap = parse_duration(WorkConfig.model_fields["usage_limit_max_wait"].default)
    assert _engine.LIMIT_GUESSES * _engine.LIMIT_WAIT == cap


@pytest.mark.parametrize(
    ("tries", "unknown"),
    [
        (_tries("error", error_kind="usage_limit"), True),
        (_tries("error"), False),
        (
            _tries("error", error_kind="usage_limit", retry_at="2026-01-01T00:00:00Z"),
            False,
        ),
        (_tries("error", "pass", error_kind="usage_limit"), False),
        (_tries("error", error_kind="rate_limit"), False),
    ],
)
def test_unknown_limit(tries, unknown):
    assert _engine.unknown_limit([("s", 1)], tries) is unknown


@pytest.mark.parametrize(
    ("kind", "retry_at", "paused"),
    [
        ("usage_limit", "1970-01-12T14:00:00Z", True),
        ("rate_limit", "1970-01-12T14:00:00Z", True),
        ("usage_limit", None, False),
        ("rate_limit", None, False),
    ],
)
def test_agent_pauses_for_any_limit_with_a_reset_time(kind, retry_at, paused):
    m = meta("s", 1, 1, "error").model_copy(
        update={"error_kind": kind, "retry_at": retry_at, "agent": "claude"}
    )
    assert ("claude" in _engine.agent_pauses([m], now=0.0)) is paused


def test_rate_limits_without_reset_time_use_error_retries():
    tries = _tries(*["error"] * 4, error_kind="rate_limit")
    assert _engine.out_of_tries(tries[:3], 3) is None
    assert _engine.out_of_tries(tries, 3) == "still failing with errors after 4 tries"


def test_a_commit_error_stops_for_a_human_and_is_not_retried():
    workflow = wf("steps:\n  - {name: a, prompt: x}\n  - {name: b, prompt: y}\n")
    found = _with([], "a", "error", error_kind="commit", kept_outcome="pass")
    nxt = advance(workflow, found)
    assert nxt.finished == "needs-human" and not nxt.runs
    assert nxt.reason.startswith("a: hive could not commit its work")


def test_an_old_commit_error_without_a_kept_outcome_is_retried():
    """Records from before kept_outcome: a plain error retry, as before."""
    workflow = wf("steps:\n  - {name: a, prompt: x}\n")
    nxt = advance(workflow, _with([], "a", "error", error_kind="commit"))
    assert nxt.finished is None and [r.attempt for r in nxt.runs] == [2]


# -- exhausted: which loop ran out (for the `exhausted` event) ---------------


def test_loop_max_sets_exhausted_to_the_loop_path():
    nxt, _, _ = drive(wf(VERIFY), lambda p, r, a: "fail" if "test" in p else "pass")
    assert nxt.exhausted == "verify"


def test_no_progress_sets_exhausted():
    text = VERIFY.replace("max: 3", "max: 5\n      stop_if_no_progress: true")
    arts = [meta("implement", 1, 1, "pass")]
    for r in (1, 2):
        arts += [
            meta("verify/checks/test", r, 1, "pass", "shell"),
            meta("verify/checks/review", r, 1, "fail", findings=[_finding()]),
        ]
        if r == 1:
            arts.append(meta("verify/fix", 1, 1, "pass", "fix"))
    assert advance(wf(text), arts).exhausted == "verify"


def test_on_exhausted_fail_does_not_set_it():
    text = VERIFY.replace("max: 3", "max: 2\n      on_exhausted: fail")
    nxt, _, _ = drive(wf(text), lambda p, r, a: "fail" if "test" in p else "pass")
    assert nxt.exhausted == ""


def test_exhausted_survives_parallel_merge():
    text = """
steps:
  - name: both
    parallel:
      - name: inner
        loop: {max: 2}
        steps:
          - {name: test, shell: make test}
      - {name: other, shell: "true"}
"""
    nxt, _, _ = drive(wf(text), lambda p, r, a: "fail" if "test" in p else "pass")
    assert nxt.finished == "needs-human"
    assert nxt.exhausted == "both/inner"


def test_other_stops_leave_exhausted_empty():
    nxt, _, _ = drive(wf(VERIFY), always("error"))
    assert nxt.finished == "needs-human"
    assert nxt.exhausted == ""


# "No progress" compares where the problems are, not only how many.

NOPROG = VERIFY.replace("max: 3", "max: 5\n      stop_if_no_progress: true")


def _f(path, severity="major", fid="F1"):
    return Finding(id=fid, path=path, severity=severity, body="bad")


def _two_rounds(round1, round2_review):
    """implement passed; round 1 per `round1`, fixed; round 2's test passed
    and its review attempts are `round2_review`."""
    arts = [meta("implement", 1, 1, "pass"), *round1]
    arts.append(meta("verify/fix", 1, 1, "pass", "fix"))
    arts.append(meta("verify/checks/test", 2, 1, "pass", "shell"))
    return arts + round2_review


def _review_round(findings, round_=1):
    return [
        meta("verify/checks/test", round_, 1, "pass", "shell"),
        meta("verify/checks/review", round_, 1, "fail", findings=findings),
    ]


def test_a_new_blocking_finding_elsewhere_counts_as_progress():
    minor = _f("src/x.py", "minor", "F2")
    arts = _two_rounds(
        _review_round([_f("tests/a.py"), minor]),
        [
            meta(
                "verify/checks/review", 2, 1, "fail", findings=[_f("tests/b.py"), minor]
            )
        ],
    )
    (run,) = advance(wf(NOPROG), arts).runs
    assert (run.path, run.round) == ("verify/fix", 2)
    assert "tests/b.py" in [f.path for fb in run.feedback for f in fb.findings]


def test_errored_attempts_then_a_new_finding_is_progress():
    limit = {"error_kind": "usage_limit"}
    errored = [
        meta("verify/checks/review", 2, a, "error").model_copy(update=limit)
        for a in (1, 2, 3)
    ]
    review = meta("verify/checks/review", 2, 4, "fail", findings=[_f("tests/b.py")])
    arts = _two_rounds(_review_round([_f("tests/a.py")]), [*errored, review])
    (run,) = advance(wf(NOPROG), arts, error_retries=3).runs
    assert (run.path, run.round) == ("verify/fix", 2)


def test_the_old_problems_plus_a_new_one_is_no_progress():
    arts = _two_rounds(
        _review_round([_f("a.py")]),
        [
            meta(
                "verify/checks/review",
                2,
                1,
                "fail",
                findings=[_f("a.py"), _f("b.py", fid="F2")],
            )
        ],
    )
    assert advance(wf(NOPROG), arts).reason == "verify: no progress"


def test_a_shell_step_failing_again_is_no_progress():
    arts = [
        meta("implement", 1, 1, "pass"),
        meta("verify/checks/test", 1, 1, "fail", "shell"),
        meta("verify/checks/review", 1, 1, "pass"),
        meta("verify/fix", 1, 1, "pass", "fix"),
        meta("verify/checks/test", 2, 1, "fail", "shell"),
        meta("verify/checks/review", 2, 1, "pass"),
    ]
    assert advance(wf(NOPROG), arts).reason == "verify: no progress"


def test_problem_keys():
    keys = _engine._problem_keys
    found = (_f("a.py"), _f("b.py", "minor", "F2"), _dismissed(fid="F3"))
    assert keys([_engine.Feedback("s", "agent", "", found)]) == frozenset(
        {("s", "a.py")}
    )
    assert keys([_engine.Feedback("s", "agent", "")]) == frozenset({("s", "")})
    assert keys([_engine.Feedback("s", "agent", "", (_dismissed(),))]) == frozenset()
