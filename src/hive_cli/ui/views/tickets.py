"""Plain-text rendering of a ticket for `hive ticket show`.

Plain text on purpose: agents read this output as often as people do.
"""

from __future__ import annotations

from ...services.tickets import TicketView


def render(view: TicketView) -> str:
    lines = [f"#{view.ref.number} {view.title}"]
    meta = [view.state.lower()] if view.state else []
    if view.labels:
        meta.append("labels: " + ", ".join(view.labels))
    if meta:
        lines.append(" · ".join(meta))
    if view.url:
        lines.append(view.url)
    lines += ["", view.body.strip() or "_No description provided._"]
    for c in view.comments:
        lines += ["", f"--- {c.author} at {c.created}", c.body.strip()]
    return "\n".join(lines) + "\n"
