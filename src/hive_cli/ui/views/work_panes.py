"""Plain-text lines for a ticket tab's viewer panes (`hive work follow`),
and the report of `hive work resume` reopening ticket tabs."""

from __future__ import annotations

from typing import Any

_MARK = {"message": "›", "tool": "⚙", "error": "!", "session": "●"}


def event_line(msg: dict) -> str:
    """One follow message as a line; continuation lines indented by 2."""
    kind = msg.get("kind", "")
    if kind == "result":
        mark = "✗" if msg.get("failed") else "✓"
    else:
        mark = _MARK.get(kind, "·")
    text = str(msg.get("text") or "").rstrip()
    if kind == "session":
        text = f"session {text}".rstrip()
    cost = msg.get("cost_usd")
    if kind == "result" and cost is not None:
        text = f"{text} (${cost:.2f})"
    first, *rest = text.splitlines() or [""]
    lines = [f"{mark} {first}".rstrip(), *(f"  {line}" for line in rest)]
    return "\n".join(lines) + "\n"


def ended(ref: str, step: str) -> str:
    return f"— the run ended ({ref}, {step}).\n"


_ACTION = {
    "created": "opened",
    "focused": "already open",
    "coordinator": "coordinator reopened",
}


def restored(items: list[Any]) -> str:
    """`hive work resume` in a multiplexer: one line per ticket in flight
    (work_restore.Restored), a note line under it when there is one."""
    if not items:
        return "No runs in flight.\n"
    out = []
    for item in items:
        if item.error:
            out.append(f"{item.ref}  error: {item.error}\n")
            continue
        if item.skipped:
            out.append(f"{item.ref}  skipped: {item.skipped}\n")
            continue
        line = f"{item.ref}  tab {item.tab} ({_ACTION.get(item.action, item.action)})"
        if item.pane:
            line += f": {item.pane} on session {item.session}"
        out.append(line + "\n")
        if item.note:
            out.append(f"  note: {item.note}\n")
    return "".join(out)
