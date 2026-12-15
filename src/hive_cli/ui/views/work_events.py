"""Plain-text lines for run events (`hive work watch`): one line each."""

from __future__ import annotations

import time

from ...work.events import WorkEvent

LINE_MAX = 300
_OUTCOME = {"pass": "✓", "fail": "✗", "error": "!", "needs_input": "?"}


def _where(ev: WorkEvent) -> str:
    step = f"{ev.state}/{ev.step}" if ev.state and ev.step else ev.step or ev.state
    return step or ev.workflow


def _finished(ev: WorkEvent) -> str:
    mark = _OUTCOME.get(ev.outcome, "·")
    outcome = f"error: {ev.text}" if ev.outcome == "error" and ev.text else ev.outcome
    extra = f"round {ev.round}, attempt {ev.attempt}"
    if ev.cost_usd is not None:
        extra += f", ${ev.cost_usd:.2f}"
    return f"{mark} {_where(ev)} {outcome} ({extra})"


def _question(ev: WorkEvent) -> str:
    opts = f" [{' | '.join(ev.options)}]" if ev.options else ""
    answer = f'hive work answer {ev.ticket} "<answer>"'
    return f"? {_where(ev)} asks: {ev.text}{opts} — {answer}"


def _ended(ev: WorkEvent) -> str:
    where = f" in {ev.state}" if ev.state and ev.state != ev.status else ""
    reason = f": {ev.text}" if ev.text else ""
    return f"■ run stopped: {ev.status}{where}{reason}"


def _state(ev: WorkEvent) -> str:
    move = f"{ev.status} → {ev.state}" if ev.status else ev.state
    by = f" ({ev.text})" if ev.text else ""
    return f"→ state {move}{by}"


def _body(ev: WorkEvent) -> str:
    kind = ev.kind
    if kind == "step_started":
        return f"▶ {_where(ev)} started"
    if kind == "step_finished":
        return _finished(ev)
    if kind == "question":
        return _question(ev)
    if kind == "decision":
        return f"◆ {_where(ev)} finding {ev.finding} needs a decision: {ev.text}"
    if kind == "pr_ready":
        return f"⇪ PR ready ({_where(ev)})"
    if kind == "exhausted":
        return f"⟳ loop exhausted: {ev.step or ev.state} ({ev.text})"
    if kind == "state_changed":
        return _state(ev)
    return _ended(ev)


def line(ev: WorkEvent) -> str:
    """`HH:MM:SS <ticket> <mark> …`, newlines collapsed, cut to LINE_MAX."""
    stamp = time.strftime("%H:%M:%S", time.localtime(ev.at))
    text = " ".join(f"{stamp} {ev.ticket} {_body(ev)}".split())
    if len(text) > LINE_MAX:
        text = text[: LINE_MAX - 1] + "…"
    return text + "\n"
