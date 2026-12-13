"""A `states:` ticket on a platform board (GitHub): who moved it, which
signal fires, and the comments hive posts. work_states calls these with
its Drive; each one does nothing for a source without the optional method
(work/ports.PlatformBoard), so local tickets behave as before.

- `bind`: tell the source which labels are states.
- `moved_by`: a state change on the platform (also the state a ticket
  holds when it enters the workflow) counts when hive or a person with
  write access made it; any other is ignored with a warning, and the
  run's next state write puts the label back. When no event says who made
  it yet, the run stops before it writes a label, so a later run decides.
- `signal`: the first `on:` signal of the current human state that fired
  since the ticket entered it.
- `note`: one comment per recorded state change: the decision, the
  summary of the visit that ended, and what the next state needs.
  `recover_note` posts the last record's comment when a crash between
  the record and the post lost it.
- `post_questions`: a paused step's question as a comment; a writer's
  reply answers it (work/feedback.py).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..core.errors import HiveError
from ..work import feedback, signals, states
from ..work.ledger import STATE_STEP, Ledger
from ..work.models import BUILTIN_STATES, DONE, NEEDS_HUMAN, HumanState, Workflow


def bind(tickets: Any, model: Workflow) -> None:
    if bind_states := getattr(tickets, "bind_states", None):
        bind_states([*(model.states or {}), *BUILTIN_STATES])


def _label_of(tickets: Any) -> Callable[[str], str]:
    return getattr(tickets, "label_of", lambda state: state)


def refuse_unread(tickets: Any, model: Workflow) -> None:
    """A source that reads signals refuses a workflow with signal types it
    cannot read yet, before it writes anything."""
    if not hasattr(tickets, "signal_facts"):
        return
    for name, state in (model.states or {}).items():
        if isinstance(state, HumanState) and (types := signals.unread(state.on)):
            raise HiveError(
                f"state {name}: {', '.join(types)} signals are not read yet",
                hint="use issue_label or pr_review signals, or moves",
            )


def moved_by(d: Any, state: str) -> tuple[str, str | None] | None:
    """(why, when) the platform state differs from the last record ("moved
    by @login", the label event's time: signals count from then); None when
    the move does not count (warned)."""
    actor = getattr(d.tickets, "move_actor", None)
    if actor is None:
        return "moved by a person", None
    found = actor(d.ticket.id, state)
    label = _label_of(d.tickets)(state)
    if found is None:  # the events list may lag: stop before any label write
        raise HiveError(
            f"could not find who added {label} yet",
            hint="run again in a moment: GitHub lists the label event late",
        )
    login, counts, when = found
    if not counts:
        d.opts.progress(f"warning: ignored {label} by @{login}: no write access")
        return None
    return f"moved by @{login}", when or None


def _on(model: Workflow, state: str) -> dict[str, Any]:
    if state in BUILTIN_STATES:
        return {}
    return dict(getattr((model.states or {})[state], "on", None) or {})


def signal(d: Any, since: str | None) -> tuple[str, str] | None:
    """(target, reason) of the current human state's signal that fired."""
    facts = getattr(d.tickets, "signal_facts", None)
    if facts is None or not states.is_human(d.model, d.state):
        return None
    on = _on(d.model, d.state)
    return signals.fired(on, facts(d.ticket.id), since) if on else None


def _needs(d: Any, to: str) -> str:
    human = states.is_human(d.model, to)
    model = None if to in BUILTIN_STATES else (d.model.states or {})[to]
    moves = list(getattr(model, "moves", None) or []) if human else []
    if to == NEEDS_HUMAN:
        moves = states.allowed_moves(d.model, to)
    on = _on(d.model, to) if human else {}
    return feedback.needs(
        to,
        human=human,
        done=to == DONE,
        moves=moves,
        signals=[signals.describe(t, s) for t, s in on.items()],
        label_of=_label_of(d.tickets),
    )


def _summary(items: list, ledger: Ledger) -> str | None:
    """The newest passing result of the visit the last record ended."""
    if len(ledger.moves) < 2:
        return None
    ended = ledger.moves[-2]
    prefix = f"{ended.to}@{ended.visit}/"
    found = [
        a for a in items if a.meta.step.startswith(prefix) and a.meta.outcome == "pass"
    ]
    found.sort(key=lambda a: (a.meta.created, a.meta.epoch, a.meta.round))
    return feedback.summary_of(found[-1].body) if found else None


def note(d: Any, frm: str, to: str, by: str, why: str) -> None:
    """After a record: hive's one comment for this state change."""
    post = getattr(d.tickets, "post_once", None)
    if post is None:
        return
    items = d.store.all()
    ledger = Ledger(a.meta for a in items if a.meta.step == STATE_STEP)
    summary = _summary(items, ledger) if by == "agent" else None
    body = feedback.state_note(ledger.seq, frm, to, why, summary, _needs(d, to))
    post(d.ticket.id, "state", ledger.seq, body)


def recover_note(d: Any) -> None:
    """The last record's comment, if it never got posted (post_once skips
    one that exists). The `why` is in the record's body: `frm -> to: why`."""
    if getattr(d.tickets, "post_once", None) is None:
        return
    items = d.store.all()
    ledger = Ledger(a.meta for a in items if a.meta.step == STATE_STEP)
    last = ledger.last
    if last is None or last.by == "start" or last.from_ is None:
        return
    record = next(
        a for a in items if a.meta.step == STATE_STEP and a.meta.attempt == ledger.seq
    )
    line = (feedback.summary_of(record.body) or "").splitlines()[0:1]
    why = line[0].partition(": ")[2] if line else ""
    note(d, last.from_, last.to, last.by, why)


def post_questions(d: Any, state: str, visit: int, questions) -> None:
    """The paused steps' questions as one comment on the ticket, once: one
    answer window for all of them (parallel steps ask together)."""
    post = getattr(d.tickets, "post_once", None)
    if post is None or not questions:
        return
    items = [
        (
            [f"{state}@{visit}/{m.step}", m.round, m.attempt],
            m.question or "",
            list(m.options),
        )
        for m in questions
    ]
    keys = [key for key, _, _ in items]
    post(d.ticket.id, "question", keys, feedback.question_body(items))
