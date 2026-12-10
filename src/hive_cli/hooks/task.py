"""The task brief an agent gets when it starts in an issue worktree.

Stdlib only: `hive-hook task` (Claude's SessionStart hook) prints it, and
`services/pane.py` passes it as the first prompt to agents whose hook
mechanism can't inject it. One builder, so every agent sees the same text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

TASK_FILE = ".claude/task.local.md"
HANDOFF_FILE = ".claude/HANDOFF.md"

_TITLE = re.compile(r"^#\s*Task:\s*(?P<title>.+?)\s*$", re.MULTILINE)
_ISSUE = re.compile(r"\[#(?P<number>\d+)\]")


@dataclass(frozen=True)
class TaskBrief:
    """What `.claude/task.local.md` says the worktree is for."""

    title: str
    number: int | None


def read_brief(worktree: Path) -> TaskBrief | None:
    """Parse the worktree's task file; None when absent or unreadable."""
    try:
        text = (worktree / TASK_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    title = _TITLE.search(text)
    if not title:
        return None
    issue = _ISSUE.search(text)
    return TaskBrief(
        title=title.group("title"),
        number=int(issue.group("number")) if issue else None,
    )


def read_handoff(worktree: Path) -> str | None:
    """The branch handoff note, only when it has content (a dangling or
    empty `.claude/HANDOFF.md` means no handoff)."""
    try:
        text = (worktree / HANDOFF_FILE).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def task_context(worktree: Path) -> str | None:
    """The full brief: task line, then the handoff when there is one."""
    brief = read_brief(worktree)
    if brief is None:
        return None
    if brief.number is not None:
        line = (
            f"Task: #{brief.number} {brief.title}. "
            f"Run `hive ticket show {brief.number}` for the current state."
        )
    else:
        line = f"Task: {brief.title}. Details are in {TASK_FILE}."
    handoff = read_handoff(worktree)
    if handoff:
        return f"{line}\n\nHandoff from the previous session:\n\n{handoff}"
    return line
