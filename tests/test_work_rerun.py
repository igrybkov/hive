"""work/rerun.py: which needs-human stops a rerun continues, where `--from`
runs in a states ticket, and what the needs-human line says to run. Pure."""

from __future__ import annotations

import pytest
import yaml

from hive_cli.core.errors import HiveError
from hive_cli.work import engine, rerun, states
from hive_cli.work.artifacts import ArtifactMeta, Finding, StateMove
from hive_cli.work.ledger import Ledger
from hive_cli.work.models import Workflow

FLOW = Workflow.model_validate(
    yaml.safe_load(
        """
defaults: {agent: claude}
states:
  plan-review: {human: true, moves: [development]}
  development:
    steps:
      - {name: implement, prompt: i}
      - name: verify
        loop: {max: 2, stop_if_no_progress: true}
        steps:
          - name: checks
            parallel:
              - {name: lint, shell: "true"}
              - {name: review, agent: codex, prompt: r}
    next: done
"""
    )
)
PIPE = states.state_pipeline(FLOW, "development")
REVIEW = "verify/checks/review"


def m(step, round_, attempt, outcome, error_kind=None, retry_at=None, **kw):
    kw.setdefault("kind", "agent")
    return ArtifactMeta(
        ticket="local:1",
        workflow="w",
        step=step,
        round=round_,
        attempt=attempt,
        outcome=outcome,
        error_kind=error_kind,
        retry_at=retry_at,
        **kw,
    )


def ledger(*rows) -> Ledger:
    metas = []
    for n, row in enumerate(rows, start=1):
        frm, to, visit, by, *rest = row
        move = StateMove(
            from_=frm, to=to, visit=visit, by=by, capped=bool(rest and rest[0])
        )
        metas.append(
            ArtifactMeta(
                ticket="local:1",
                workflow="w",
                step="@state",
                kind="state",
                round=1,
                attempt=n,
                outcome="pass",
                state_move=move,
            )
        )
    return Ledger(metas)


def base():
    return [
        m("implement", 1, 1, "pass"),
        m("verify/checks/lint", 1, 1, "pass", kind="shell"),
    ]


def errors(*kinds, round_=1):
    return [m(REVIEW, round_, n, "error", k) for n, k in enumerate(kinds, start=1)]


def in_visit(metas, state="development", visit=1):
    return [x.model_copy(update={"step": f"{state}@{visit}/{x.step}"}) for x in metas]


STARTED = (None, "development", 1, "start")
LEFT = ("development", "needs-human", 1, "agent")
BACK = ("needs-human", "development", 2, "human")


# --- limit_stopped -----------------------------------------------------------


def test_usage_limits_that_ran_out_of_retries_are_a_limit_stop():
    metas = base() + errors(*["usage_limit"] * (engine.LIMIT_GUESSES + 1))
    assert engine.advance(PIPE, metas, error_retries=3).finished == "needs-human"
    assert rerun.limit_stopped(PIPE, metas, 3) is True


def test_rate_limits_count_as_limits():
    metas = base() + errors(*["rate_limit"] * 4)
    assert rerun.limit_stopped(PIPE, metas, 3) is True


def test_a_limit_mixed_with_another_error_is_not():
    metas = base() + errors("rate_limit", "timeout", "rate_limit", "rate_limit")
    assert rerun.limit_stopped(PIPE, metas, 3) is False


def test_a_guessed_limit_beside_errors_out_of_retries_is_not():
    kinds = ("timeout", "usage_limit", "timeout", "timeout", "timeout")
    assert rerun.limit_stopped(PIPE, base() + errors(*kinds), 3) is False


def test_guessed_limits_out_of_budget_beside_another_error_are_a_limit_stop():
    kinds = ("timeout", *["usage_limit"] * (engine.LIMIT_GUESSES + 1))
    assert rerun.limit_stopped(PIPE, base() + errors(*kinds), 3) is True


def test_a_fatal_error_is_not():
    metas = base() + errors("startup")
    assert rerun.limit_stopped(PIPE, metas, 3) is False


def test_loop_exhaustion_is_not():
    bad = [Finding(id="F1", path="a.py", severity="major", body="bad")]
    metas = base() + [
        m(REVIEW, 1, 1, "fail", findings=bad),
        m("verify/fix", 1, 1, "pass", kind="fix"),
        m("verify/checks/lint", 2, 1, "pass", kind="shell"),
        m(REVIEW, 2, 1, "fail", findings=bad),
    ]
    assert rerun.limit_stopped(PIPE, metas, 3) is False


def test_waiting_on_a_limit_reset_is_a_limit_stop():
    metas = base() + [
        m(REVIEW, 1, 1, "error", "usage_limit", retry_at="2999-01-01T00:00:00Z")
    ]
    assert rerun.limit_stopped(PIPE, metas, 3) is True


def test_a_visit_that_never_ran_is_not():
    assert rerun.limit_stopped(PIPE, [m("implement", 1, 1, "pass")], 3) is False


# --- came_from ---------------------------------------------------------------


def test_came_from():
    assert rerun.came_from(FLOW, ledger(STARTED, LEFT)) == "development"
    human = ("development", "needs-human", 1, "human")
    assert rerun.came_from(FLOW, ledger(STARTED, human)) is None
    capped = ("development", "needs-human", 1, "agent", True)
    assert rerun.came_from(FLOW, ledger(STARTED, capped)) is None
    review = (None, "plan-review", 1, "start")
    from_human = ("plan-review", "needs-human", 1, "agent")
    assert rerun.came_from(FLOW, ledger(review, from_human)) is None
    assert rerun.came_from(FLOW, ledger(STARTED)) is None


# --- from_target -------------------------------------------------------------


def test_from_target_restarts_in_place_when_the_visit_has_results():
    metas = in_visit([m("implement", 1, 1, "pass")])
    target = rerun.from_target(
        FLOW, ledger(STARTED), metas, "development", "verify", "local:1"
    )
    assert target is None


def test_from_target_goes_back_to_the_newest_earlier_visit():
    metas = in_visit(base())
    target = rerun.from_target(
        FLOW, ledger(STARTED, LEFT, BACK), metas, "development", "verify", "local:1"
    )
    assert target == ("development", 1)


def test_from_target_first_step_in_an_empty_visit_just_runs():
    metas = in_visit(base())
    target = rerun.from_target(
        FLOW, ledger(STARTED, LEFT, BACK), metas, "development", "implement", "local:1"
    )
    assert target is None


def test_from_target_from_needs_human_goes_to_the_state_it_came_from():
    metas = in_visit(base())
    target = rerun.from_target(
        FLOW, ledger(STARTED, LEFT), metas, "needs-human", REVIEW, "local:1"
    )
    assert target == ("development", 1)


def test_from_target_refuses_an_unknown_step():
    with pytest.raises(HiveError, match='no step "nope" in state development'):
        rerun.from_target(FLOW, ledger(STARTED), [], "development", "nope", "local:1")


def test_from_target_refuses_a_human_state():
    review = (None, "plan-review", 1, "start")
    with pytest.raises(HiveError, match="where hive runs no steps"):
        rerun.from_target(FLOW, ledger(review), [], "plan-review", "verify", "local:1")


def test_from_target_refuses_without_earlier_results():
    with pytest.raises(HiveError, match="no results of the steps before verify"):
        rerun.from_target(FLOW, ledger(STARTED), [], "development", "verify", "local:1")


# --- hint --------------------------------------------------------------------


def test_hint_names_the_step_and_the_state():
    metas = in_visit(base() + errors(*["cli"] * 4))
    text = rerun.hint(FLOW, ledger(STARTED, LEFT), metas, "local:1")
    assert "`hive work local:1 --from verify` reruns development from verify" in text
    assert "`hive work move local:1 development`" in text


def test_hint_without_a_source_state():
    human = ("development", "needs-human", 1, "human")
    text = rerun.hint(FLOW, ledger(STARTED, human), [], "local:1")
    assert text == "; move it on: `hive work move local:1 <state>`"


# --- Ledger.visit_of ---------------------------------------------------------


def test_visit_of():
    moves = ledger(STARTED, LEFT, BACK)
    assert moves.visit_of("development") == 2
    assert moves.visit_of("plan-review") is None


# --- Review round 1 ----------------------------------------------------------


def _restart(step, epoch):
    return m("@restart", 1, 1, "pass", kind="restart", restart_from=step, epoch=epoch)


def test_an_early_rerun_still_waits_on_the_limit_it_restarted_past():
    # A reset past the wait cap; an early rerun restarted verify (epoch 2)
    # and stopped again on the same pause, before launching anything.
    limited = m(REVIEW, 1, 1, "error", "usage_limit", retry_at="2999-01-01T00:00:00Z")
    metas = base() + [limited, _restart("verify", 2)]
    assert rerun.limit_stopped(PIPE, metas, 3) is True


def test_a_pending_run_whose_agent_another_step_paused_waits_on_a_limit():
    # The pause belongs to the agent: review has no tries of its own, but
    # implement's limit (a reset time) pauses claude.
    flow = Workflow.model_validate(
        yaml.safe_load(
            "defaults: {agent: claude}\n"
            "steps: [{name: implement, prompt: i}, {name: review, prompt: r}]\n"
        )
    )
    reset = "2999-01-01T00:00:00Z"
    limited = m("implement", 1, 1, "error", "usage_limit", retry_at=reset)
    metas = [limited.model_copy(update={"agent": "claude"})]
    metas.append(m("implement", 1, 2, "pass"))
    assert rerun.limit_stopped(flow, metas, 3) is True
    assert rerun.limit_stopped(flow, metas[1:], 3) is False


def test_from_target_refuses_a_nested_path_the_state_lacks():
    metas = in_visit(base())
    with pytest.raises(HiveError, match='no step "implement/typo"'):
        rerun.from_target(
            FLOW, ledger(STARTED), metas, "development", "implement/typo", "local:1"
        )
    with pytest.raises(HiveError, match='no step "verify/checks/nope"'):
        rerun.from_target(
            FLOW, ledger(STARTED), metas, "development", "verify/checks/nope", "local:1"
        )


LOOPED = Workflow.model_validate(
    yaml.safe_load(
        """
defaults: {agent: claude}
states:
  development:
    loop: {max: 2, on_exhausted: needs-human}
    steps:
      - {name: implement, prompt: i}
      - {name: verify, prompt: v}
    next: done
"""
    )
)


def test_from_target_refuses_a_later_step_of_a_loop_over_the_whole_state():
    metas = in_visit([m("implement", 1, 1, "pass"), m("verify", 1, 1, "fail")])
    with pytest.raises(HiveError, match="loops over all its steps"):
        rerun.from_target(
            LOOPED, ledger(STARTED), metas, "development", "verify", "local:1"
        )
    assert (
        rerun.from_target(
            LOOPED, ledger(STARTED), metas, "development", "implement", "local:1"
        )
        is None
    )


def test_from_target_refuses_when_an_earlier_step_has_not_passed():
    stopped = m("implement", 1, 1, "error", "stopped")
    with pytest.raises(HiveError, match="implement has not passed in visit 1"):
        rerun.from_target(
            FLOW,
            ledger(STARTED),
            in_visit([stopped]),
            "development",
            "verify",
            "local:1",
        )


def test_from_target_refuses_an_earlier_visit_where_a_step_before_it_failed():
    metas = in_visit([m("implement", 1, 1, "fail")])
    with pytest.raises(HiveError, match="implement has not passed in visit 1"):
        rerun.from_target(
            FLOW, ledger(STARTED, LEFT), metas, "needs-human", "verify", "local:1"
        )


def test_an_entry_that_from_left_at_once_does_not_take_comments():
    def counted(*rows):
        metas = []
        for n, (frm, to, visit, by, comments) in enumerate(rows, start=1):
            move = StateMove(from_=frm, to=to, visit=visit, by=by, comments=comments)
            metas.append(
                ArtifactMeta(
                    ticket="local:1", workflow="w", step="@state", kind="state",
                    round=1, attempt=n, outcome="pass", state_move=move,
                )
            )  # fmt: skip
        return Ledger(metas)

    def is_agent(state):
        return state == "development"

    moved_back = counted(
        (None, "development", 1, "start", 0),
        ("development", "needs-human", 1, "agent", 0),
        ("needs-human", "development", 2, "human", 1),  # a person's move
        ("development", "development", 1, "human", 1),  # --from: back to 1
    )
    assert moved_back.comments_floor(is_agent) == 0
    plain = counted(
        (None, "development", 1, "start", 0),
        ("development", "needs-human", 1, "agent", 0),
        ("needs-human", "development", 2, "human", 1),
    )
    assert plain.comments_floor(is_agent) == 0
    again = counted(
        (None, "development", 1, "start", 0),
        ("development", "development", 2, "agent", 1),  # its outcome: again
        ("development", "needs-human", 2, "agent", 2),
    )
    assert again.comments_floor(is_agent) == 1


# --- Review round 2 ----------------------------------------------------------


def test_from_target_takes_a_pass_a_failed_commit_held():
    held = m("implement", 1, 1, "error", "commit", kept_outcome="pass")
    target = rerun.from_target(
        FLOW,
        ledger(STARTED, LEFT),
        in_visit([held]),
        "needs-human",
        "verify",
        "local:1",
    )
    assert target == ("development", 1)
    kept_fail = m("implement", 1, 1, "error", "commit", kept_outcome="fail")
    with pytest.raises(HiveError, match="implement has not passed"):
        rerun.from_target(
            FLOW, ledger(STARTED, LEFT), in_visit([kept_fail]), "needs-human",
            "verify", "local:1",
        )  # fmt: skip


FIXED = Workflow.model_validate(
    yaml.safe_load(
        """
defaults: {agent: codex}
steps:
  - {name: implement, agent: claude, prompt: i}
  - name: verify
    loop: {max: 3, fix: {resume: implement, prompt: fix it}}
    steps:
      - {name: review, agent: codex, prompt: r}
"""
    )
)


def test_a_fixer_paused_in_a_later_round_waits_on_a_limit_after_a_restart():
    # The default agent is codex, so only the resume lookup finds claude.
    # Round 2's fixer (claude, through resume: implement) hit a reset past
    # the cap; an early rerun restarted verify, codex reviewed and failed
    # round 1 again, and round 1's fixer waits on claude's pause.
    found = [Finding(id="F1", path="a.py", severity="major", body="bad")]
    reset = "2999-01-01T00:00:00Z"
    metas = [
        m("implement", 1, 1, "pass", agent="claude"),
        m("verify/review", 1, 1, "fail", agent="codex", findings=found),
        m("verify/fix", 1, 1, "pass", kind="fix", agent="claude"),
        m("verify/review", 2, 1, "fail", agent="codex", findings=found),
        m("verify/fix", 2, 1, "error", "usage_limit", retry_at=reset, kind="fix",
          agent="claude"),
        _restart("verify", 2),
        m("verify/review", 1, 2, "fail", agent="codex", findings=found, epoch=2),
    ]  # fmt: skip
    assert rerun.limit_stopped(FIXED, metas, 3) is True
