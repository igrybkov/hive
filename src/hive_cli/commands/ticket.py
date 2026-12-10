"""`hive ticket`: read tickets from the configured source."""

from __future__ import annotations

import sys
from pathlib import Path

from cyclopts import App

from ..core.errors import HiveError
from ..services import tickets
from ..ui.console import error
from ..ui.views import tickets as ticket_views

ticket_app = App(name="ticket", help="Read tickets (GitHub issues for now).")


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
