"""Runs in flight, as rows for the status board.

Local tickets only, from local files: the ticket folder, claim files and
run folders. One artifacts read per ticket in flight, nothing for the
rest. Module-level imports stay light: the board imports `RunRow` before
its first paint; the reads import what they need when they run.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

IN_FLIGHT = frozenset({"in-progress", "needs-input", "needs-human"})
_STATUSES = frozenset({"ready", "done", "failed", *IN_FLIGHT})


@dataclass(frozen=True)
class RunRow:
    ticket: str
    title: str = ""
    workflow: str = ""
    state: str = ""
    step: str = ""
    round: int = 0
    outcome: str = ""
    cost_usd: float = 0.0
    status: str = ""
    question: str = ""
    running: bool = False


def _pending_question(metas: list[Any], answers: dict) -> str:
    """The newest question nobody answered yet."""
    asked = [m for m in metas if m.outcome == "needs_input" and m.key not in answers]
    latest = max(asked, key=lambda m: m.created, default=None)
    return (latest.question or "") if latest else ""


def _state_of(ticket: Any) -> str:
    """A `states:` ticket's state; a plain ticket's `state` is its status."""
    state = ticket.state or ""
    return "" if state in _STATUSES else state


def _row(ticket: Any, run_dir: Path, running: bool) -> RunRow:
    from ..work.artifacts import RECORD_KINDS
    from ..work.events import split_step
    from . import work_local

    store = work_local.LocalStore(run_dir)
    metas = [a.meta for a in store.all()]
    steps = [m for m in metas if m.kind not in RECORD_KINDS]
    last = max(steps, key=lambda m: m.created, default=None)
    state, step = split_step(last.step) if last else ("", "")
    question = ""
    if ticket.status == "needs-input":
        question = _pending_question(steps, store.answers())
    return RunRow(
        ticket=ticket.ref,
        title=ticket.title,
        workflow=ticket.workflow or (last.workflow if last else ""),
        state=_state_of(ticket) or state,
        step=step,
        round=last.round if last else 0,
        outcome=last.outcome if last else "",
        cost_usd=sum(m.cost_usd or 0.0 for m in metas),
        status=ticket.status,
        question=question,
        running=running,
    )


def in_flight(main_repo: Path) -> list[RunRow]:
    """Local tickets in flight: an in-flight status, or a live claim."""
    from ..core.errors import HiveError
    from . import work_chat, work_sources

    try:
        root, tickets = work_sources.local_sources(main_repo)
        found = tickets.list()
    except HiveError:
        return []
    rows = []
    for ticket in found:
        claims = tickets.claims(ticket.id)
        claim = claims.read()
        live = claim is not None and not claims.stale(claim)
        if ticket.status not in IN_FLIGHT and not live:
            continue
        running = live and not work_chat.is_chat(claim)
        rows.append(_row(ticket, root / "runs" / ticket.id, running))
    return rows
