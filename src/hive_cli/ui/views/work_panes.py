"""Plain-text lines for a ticket tab's viewer panes (`hive work follow`)."""

from __future__ import annotations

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
