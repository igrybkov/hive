"""ui/tui/work_model.py: the board's runs table, from run events (pure)."""

from __future__ import annotations

import pytest

from hive_cli.services.work_runs import RunRow
from hive_cli.ui.tui import work_model
from hive_cli.work.events import WorkEvent

T = "local:7"


def ev(kind, **kw):
    return WorkEvent(T, kind, **kw)


def one(rows):
    (row,) = rows.values()
    return row


def test_step_started_creates_the_row_and_marks_it_running():
    rows = work_model.apply({}, ev("step_started", workflow="dev", step="impl"))
    row = one(rows)
    assert (row.ticket, row.workflow, row.step, row.running, row.status) == (
        T,
        "dev",
        "impl",
        True,
        "in-progress",
    )


def test_step_finished_sets_round_outcome_and_adds_cost():
    rows = work_model.apply({}, ev("step_started", step="a"))
    rows = work_model.apply(
        rows, ev("step_finished", step="a", round=2, outcome="fail", cost_usd=0.5)
    )
    rows = work_model.apply(
        rows, ev("step_finished", step="a", round=3, outcome="pass", cost_usd=0.25)
    )
    row = one(rows)
    assert (row.round, row.outcome, row.cost_usd) == (3, "pass", 0.75)


def test_question_and_decision():
    rows = work_model.apply({}, ev("decision", step="r", finding="F2"))
    assert one(rows).question == "decision: F2"
    rows = work_model.apply(rows, ev("question", step="a", text="Which?"))
    assert one(rows).question == "Which?"
    rows = work_model.apply(rows, ev("decision", step="r", finding="F3"))
    assert one(rows).question == "Which?"  # a question wins
    rows = work_model.apply(rows, ev("step_started", step="a"))
    assert one(rows).question == ""


def test_pr_ready_exhausted_and_state_changed():
    rows = work_model.apply({}, ev("pr_ready", step="ready"))
    assert one(rows).outcome == "PR ready"
    rows = work_model.apply(rows, ev("exhausted", step="verify"))
    assert one(rows).outcome == "exhausted"
    rows = work_model.apply(rows, ev("state_changed", state="review"))
    assert one(rows).state == "review"


@pytest.mark.parametrize("status", ["done", "failed", "ready"])
def test_run_ended_with_a_final_status_drops_the_row(status):
    rows = work_model.apply({}, ev("step_started", step="a"))
    assert work_model.apply(rows, ev("run_ended", status=status)) == {}


def test_run_ended_waiting_keeps_the_row_not_running():
    rows = work_model.apply({}, ev("step_started", step="a"))
    row = one(work_model.apply(rows, ev("run_ended", status="needs-input")))
    assert (row.status, row.running) == ("needs-input", False)


def test_identity_is_returned_on_a_no_op():
    rows = work_model.apply({}, ev("step_started", step="a"))
    assert work_model.apply(rows, ev("step_started", step="a")) is rows
    empty: dict = {}
    assert work_model.apply(empty, ev("run_ended", status="done")) is empty


def test_ticket_keys_are_case_insensitive():
    rows = work_model.from_list([RunRow(ticket="gh:Owner/Repo#1")])
    rows = work_model.apply(
        rows, WorkEvent("gh:owner/repo#1", "step_started", step="a")
    )
    assert len(rows) == 1


def test_cells():
    row = RunRow(
        ticket=T,
        workflow="dev",
        state="development",
        step="impl",
        round=2,
        outcome="pass",
        cost_usd=0.42,
        status="in-progress",
        question="q" * 100,
        running=True,
    )
    cells = work_model.cells(row)
    assert cells[:6] == (T, "dev", "development/impl", "2", "pass ▶", "$0.42")
    assert len(cells[6]) == work_model.QUESTION_MAX
    assert len(cells) == len(work_model.RUN_COLUMNS)
