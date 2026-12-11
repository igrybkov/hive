"""work_restart.plan: when a stopped run restarts, and where."""

from __future__ import annotations

import pytest
import yaml

from hive_cli.core.errors import HiveError
from hive_cli.services.work_restart import plan
from hive_cli.work.artifacts import ArtifactMeta
from hive_cli.work.models import Workflow

FLOW = Workflow.model_validate(
    yaml.safe_load(
        """
steps:
  - {name: implement, prompt: x}
  - name: verify
    loop: {max: 2}
    steps:
      - {name: lint, shell: ruff check .}
      - {name: test, shell: pytest}
"""
    )
)
PRINTS = {"implement": "i1", "verify/lint": "l1", "verify/test": "p1"}


def meta(
    step, outcome, fingerprint=None, tree=None, created="2026-12-10T10:00:00Z", round_=1
):
    kind = "shell" if "/" in step else "agent"
    return ArtifactMeta(
        ticket="local:1",
        workflow="t",
        step=step,
        kind=kind,
        round=round_,
        attempt=1,
        outcome=outcome,
        fingerprint=fingerprint,
        tree=tree,
        created=created,
    )


# Interrupted mid-run: lint failed round 1, round 2 has not run yet.
STOPPED = [
    meta("implement", "pass", "i1", "t1", "2026-12-10T10:00:00Z"),
    meta("verify/lint", "fail", "l1", "t1", "2026-12-10T10:01:00Z"),
]
# Interrupted with lint passed, before the next check of the block ran.
PASSED_LINT = [meta("verify/lint", "pass", "l1", "t1", "2026-12-10T10:01:00Z")]
MIDWAY = [*STOPPED[:1], *PASSED_LINT]
# Stopped for a human: lint failed both rounds.
EXHAUSTED = [
    *STOPPED,
    meta("verify/lint", "fail", "l1", "t1", "2026-12-10T10:02:00Z", round_=2),
]


def test_nothing_changed_and_nothing_failed():
    assert plan(FLOW, STOPPED[:1], PRINTS, "t1").restart_from is None


def test_an_interrupted_run_with_a_failure_retries_its_block():
    chosen = plan(FLOW, STOPPED, PRINTS, "t1")
    assert chosen.restart_from == "verify"
    assert chosen.reason == "retrying, it was interrupted after a failure"


def test_a_stopped_run_retries_where_it_stopped():
    chosen = plan(FLOW, EXHAUSTED, PRINTS, "t1")
    assert chosen.restart_from == "verify"
    assert chosen.reason == "retrying, it stopped (verify: failed 2 rounds)"


def test_changed_check_restarts_its_block():
    chosen = plan(
        FLOW, STOPPED[:1] + PASSED_LINT, {**PRINTS, "verify/lint": "l2"}, "t1"
    )
    assert (chosen.restart_from, chosen.reason) == ("verify", "verify/lint changed")


def test_repo_change_restarts_where_the_run_stands():
    chosen = plan(FLOW, MIDWAY, PRINTS, "t2")
    assert chosen.restart_from == "verify"
    assert chosen.reason == "the repo changed since the last step"


def test_changed_passed_step_only_warns():
    chosen = plan(FLOW, MIDWAY, {**PRINTS, "implement": "i2"}, "t1")
    assert chosen.restart_from is None
    assert chosen.warnings == [
        "implement changed since it passed; rerun it with --from implement"
    ]


def test_old_artifacts_without_marks_count_as_unchanged():
    old = [meta("implement", "pass"), meta("verify/lint", "pass")]
    assert plan(FLOW, old, {"implement": "x", "verify/lint": "y"}, "t9") == plan(
        FLOW, [], {}, ""
    )


def test_a_done_run_never_restarts_by_itself():
    done = [*MIDWAY, meta("verify/test", "pass", "p1", "t1", "2026-12-10T10:02:00Z")]
    assert plan(FLOW, done, {**PRINTS, "verify/lint": "l2"}, "t2").restart_from is None


def test_from_takes_the_top_level_step():
    assert plan(FLOW, STOPPED, PRINTS, "t1", from_step="verify/lint").restart_from == (
        "verify"
    )


def test_from_an_unknown_step():
    with pytest.raises(HiveError, match="top-level steps: implement, verify"):
        plan(FLOW, STOPPED, PRINTS, "t1", from_step="nope")


def test_an_open_question_is_never_restarted_away():
    asked = [STOPPED[0], meta("verify/lint", "needs_input", "l1", "t1")]
    chosen = plan(FLOW, asked, {**PRINTS, "verify/lint": "l2"}, "t2")
    assert chosen.restart_from is None
    assert chosen.warnings == ["waiting for an answer at verify/lint"]


def test_an_answered_question_is_not_waiting():
    asked = [STOPPED[0], meta("verify/lint", "needs_input", "l1", "t1")]
    chosen = plan(FLOW, asked, PRINTS, "t1", answers={("verify/lint", 1, 1): "yes"})
    assert chosen == plan(FLOW, [], {}, "")


def test_an_answered_question_is_never_restarted_away():
    # The agent errored once, then asked on its retry. Answering it must
    # resume that session, not rerun the block as "interrupted after a
    # failure" or for a changed repo.
    errored = meta("verify/lint", "error", "l1", "t1")
    asked = meta("verify/lint", "needs_input", "l1", "t1").model_copy(
        update={"attempt": 2}
    )
    chosen = plan(
        FLOW,
        [STOPPED[0], errored, asked],
        PRINTS,
        "t2",
        answers={("verify/lint", 1, 2): "yes"},
    )
    assert chosen.restart_from is None
    assert chosen.warnings == []


def test_a_stop_is_not_a_failure_to_retry():
    # Stopped mid-block after lint passed: continuing keeps lint's pass.
    stopped = meta("verify/test", "error", "p1", "t1").model_copy(
        update={"error_kind": "stopped"}
    )
    chosen = plan(FLOW, [*MIDWAY, stopped], PRINTS, "t1")
    assert chosen.restart_from is None


def test_a_stop_after_a_retried_error_is_not_a_failure_either():
    # test errored once, its retry was stopped: the old error is history.
    errored = meta("verify/test", "error", "p1", "t1")
    stopped = meta("verify/test", "error", "p1", "t1").model_copy(
        update={"attempt": 2, "error_kind": "stopped"}
    )
    chosen = plan(FLOW, [*MIDWAY, errored, stopped], PRINTS, "t1")
    assert chosen.restart_from is None
