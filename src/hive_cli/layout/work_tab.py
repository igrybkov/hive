"""The per-ticket tab of `hive work <ticket>`: its name and its layout.

Pure: `services/work_tab.py` builds the coordinator's argv and opens the
tab through the multiplexer.
"""

from __future__ import annotations

from collections.abc import Sequence

from .model import PaneSpec, TabSpec

SHORT_TITLE = 24
COORDINATOR = "coordinator"  # the first pane's name


def tab_name(ticket_id: str, title: str) -> str:
    """`#<id> <short title>`: whitespace collapsed, cut to SHORT_TITLE
    characters with a trailing `…`."""
    short = " ".join(title.split())
    if len(short) > SHORT_TITLE:
        short = short[:SHORT_TITLE] + "…"
    return f"#{ticket_id} {short}".rstrip()


def tab_prefix(ticket_id: str) -> str:
    """What every tab of the ticket starts with."""
    return f"#{ticket_id} "


def ticket_tab(
    name: str, coordinator_argv: Sequence[str], cwd: str, focus: bool = True
) -> TabSpec:
    """One pane, the coordinator, in the ticket's worktree; focused unless
    `focus` is False (`hive work resume` opens many)."""
    pane = PaneSpec(name=COORDINATOR, command=tuple(coordinator_argv), cwd=cwd)
    return TabSpec(name=name, panes=(pane,), focus=focus)
