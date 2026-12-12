"""`hive ticket`: read tickets from the configured source."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Literal

from cyclopts import App, Parameter

from ..core.errors import HiveError
from ..services import tickets
from ..ui.console import error
from ..ui.views import tickets as ticket_views

ticket_app = App(name="ticket", help="Read and create tickets.")


@ticket_app.command(name="show")
def show(ref: str) -> None:
    """Print a ticket's live text and comments.

    Parameters
    ----------
    ref
        Ticket reference: 123, #123 or gh:owner/repo#123.
    """
    try:
        view = tickets.show(tickets.parse_ref(ref), Path.cwd())
    except HiveError as exc:
        error(str(exc))
        if exc.hint:
            error(exc.hint)
        sys.exit(exc.exit_code)
    sys.stdout.write(ticket_views.render(view))


@ticket_app.command(name="new")
def new(
    text: str,
    *,
    source: Annotated[
        Literal["local", "github"] | None,
        Parameter(help="Where to create it (default: work.ticket_source)."),
    ] = None,
) -> None:
    """Create a ticket and print its ref. It does not start a run.

    Parameters
    ----------
    text
        The first line is the title; the rest is the body.
    """
    from ..git import get_main_repo

    try:
        try:
            root = get_main_repo()
        except Exception as exc:
            raise HiveError("hive ticket new needs a git repository") from exc
        made = tickets.create(text, root, source)
    except HiveError as exc:
        error(str(exc))
        if exc.hint:
            error(exc.hint)
        sys.exit(exc.exit_code)
    url = f" {made.url}" if made.url else ""
    sys.stdout.write(f"{made.ref}{url}\n{made.title}\n")
