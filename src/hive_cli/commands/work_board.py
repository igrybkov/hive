"""`hive work move` and `hive work comment`: a person's side of a `states:`
workflow, for local and GitHub tickets. Registered lazily on `hive work`."""

from __future__ import annotations

import sys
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


def _root(what: str):
    try:
        return get_main_repo()
    except Exception:
        _fail(HiveError(f"{what} needs a git repository"))


def move(
    ticket: str,
    state: str,
    *,
    force: Annotated[
        bool, Parameter(negative="", help="Move it even if the state does not list it.")
    ] = False,
    workflow: Annotated[
        str | None, Parameter(name=["--workflow", "-w"], help="Workflow name.")
    ] = None,
) -> None:
    """Move a ticket to another state of its workflow (a person's move).

    Only to one of the current state's moves, unless --force. Branch,
    artifacts and sessions stay: when the ticket comes back to a state, work
    goes on from there. Continue the run with `hive work <ticket>`.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    state
        The state to move it to.
    """
    from ..services import work_control

    root = _root("hive work move")
    try:
        moved = work_control.move(ticket, state, root, force=force, workflow=workflow)
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(f"Moved {moved.ticket}: {moved.frm} -> {moved.to}.\n")


def comment(ticket: str, text: str) -> None:
    """Leave feedback on a ticket. The next agent state gets it as input.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    text
        The feedback, in plain words.
    """
    from ..services import work_control

    root = _root("hive work comment")
    try:
        added = work_control.comment(ticket, text, root)
    except HiveError as exc:
        _fail(exc)
    if added.url:
        sys.stdout.write(f"Added a comment to {ticket}: {added.url}\n")
    else:
        sys.stdout.write(f"Added comment {added.number} to {ticket}.\n")
