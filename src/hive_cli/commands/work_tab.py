"""`hive work follow` and `hive work coordinator`: what a ticket tab's
step panes and its coordinator pane run. Registered lazily on `hive work`
(commands/work.py)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Annotated

from cyclopts import Parameter

from ..core.errors import HiveError
from ..git import get_main_repo
from ..ui.console import error


def _fail(exc: HiveError) -> None:
    error(str(exc))
    if exc.hint:
        error(exc.hint)
    sys.exit(exc.exit_code)


def follow(
    ticket: str,
    *,
    step: Annotated[str, Parameter(help="The step path, as the pane's title shows.")],
) -> None:
    """Show one step's agent events from the ticket tab's run.

    The ticket tab's step panes run this. It ends when the run ends.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    """
    from ..services import work_tab_panes
    from ..ui.views import work_panes

    try:
        root = get_main_repo()
    except Exception:
        _fail(HiveError("hive work follow needs a git repository"))
        raise  # unreachable: _fail exits
    try:
        for msg in work_tab_panes.follow(root, ticket, step):
            sys.stdout.write(work_panes.event_line(msg))
            sys.stdout.flush()
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(work_panes.ended(ticket, step))


def coordinator(
    ticket: str,
    *,
    repo: Annotated[Path, Parameter(help="The ticket's main repo (names the tab).")],
    workflow: Annotated[
        str | None,
        Parameter(
            help="Start the run with this workflow (the first `hive work` only)."
        ),
    ] = None,
) -> None:
    """Start the ticket tab's coordinator: Claude with hive's plugin.

    The ticket tab's first pane runs this. It drops agent, step and
    credential names from its own environment, sets HIVE_TICKET_TAB and
    hands off to Claude.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    """
    from ..services import work_tab

    # The repo also tells this repo's coordinator pane from another's.
    argv = work_tab.claude_argv(ticket, workflow)
    env = work_tab.coordinator_env(ticket, os.environ, repo)
    try:
        os.execvpe(argv[0], argv, env)
    except OSError as exc:
        _fail(HiveError(f"could not start {argv[0]}: {exc}"))
