"""The status board's runs table: rows from run events. Pure.

`apply` folds one event into the rows (a new dict, or the same one when
nothing changed, so the reactive does not repaint). `cells` turns a row
into the table's text.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from ...services.work_runs import IN_FLIGHT, RunRow

if TYPE_CHECKING:
    from ...work.events import WorkEvent

RUN_COLUMNS = (
    ("ticket", "ticket"),
    ("workflow", "workflow"),
    ("step", "step"),
    ("round", "round"),
    ("outcome", "outcome"),
    ("cost", "cost"),
    ("question", "question"),
)
QUESTION_MAX = 60


def _changes(row: RunRow, ev: WorkEvent) -> dict[str, object]:
    kind = ev.kind
    if kind == "step_started":
        return {
            "step": ev.step,
            "state": ev.state or row.state,
            "running": True,
            "status": "in-progress",
            "question": "",
        }
    if kind == "step_finished":
        return {
            "step": ev.step,
            "state": ev.state or row.state,
            "round": ev.round,
            "outcome": ev.outcome,
            "cost_usd": row.cost_usd + (ev.cost_usd or 0.0),
        }
    if kind == "question":
        return {"question": ev.text}
    if kind == "decision":
        return {} if row.question else {"question": f"decision: {ev.finding}"}
    if kind == "pr_ready":
        return {"outcome": "PR ready"}
    if kind == "exhausted":
        return {"outcome": "exhausted"}
    if kind == "state_changed":
        return {"state": ev.state}
    return {"status": ev.status, "running": False}


def apply(rows: dict[str, RunRow], ev: WorkEvent) -> dict[str, RunRow]:
    """The rows after one event; `rows` itself when nothing changed."""
    key = ev.ticket.casefold()
    row = rows.get(key)
    if row is None:
        if ev.kind == "run_ended":
            return rows
        row = RunRow(ticket=ev.ticket, workflow=ev.workflow)
    if ev.kind == "run_ended" and ev.status not in IN_FLIGHT:
        return {k: v for k, v in rows.items() if k != key}
    new = replace(row, **_changes(row, ev))  # type: ignore[arg-type]
    if ev.workflow and not new.workflow:
        new = replace(new, workflow=ev.workflow)
    if rows.get(key) == new:
        return rows
    return {**rows, key: new}


def from_list(found: list[RunRow]) -> dict[str, RunRow]:
    return {row.ticket.casefold(): row for row in found}


def cells(row: RunRow) -> tuple[str, ...]:
    step = (
        f"{row.state}/{row.step}" if row.state and row.step else row.step or row.state
    )
    outcome = (
        f"{row.outcome or row.status} ▶" if row.running else row.outcome or row.status
    )
    question = row.question.replace("\n", " ")
    if len(question) > QUESTION_MAX:
        question = question[: QUESTION_MAX - 1] + "…"
    return (
        row.ticket,
        row.workflow,
        step,
        str(row.round) if row.round else "",
        outcome,
        f"${row.cost_usd:.2f}" if row.cost_usd else "",
        question,
    )
