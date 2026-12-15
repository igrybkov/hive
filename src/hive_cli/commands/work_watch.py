"""`hive work watch <ticket>`: one line per run event. Registered lazily on
`hive work` (commands/work.py)."""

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


def watch(
    ticket: str,
    *,
    until_stop: Annotated[
        bool,
        Parameter(negative="", help="Exit after the run stops (at once if none runs)."),
    ] = False,
) -> None:
    """Print a ticket's run events, one line each, as they happen.

    Live from the session's control plane while a runner here publishes;
    otherwise it reads the ticket every 30 s.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    """
    from ..services import work_watch
    from ..ui.views import work_events as view

    try:
        root = get_main_repo()
    except Exception:
        _fail(HiveError("hive work watch needs a git repository"))
        raise  # unreachable: _fail exits
    try:
        for item in work_watch.watch(ticket, root, until_stop=until_stop):
            if isinstance(item, work_watch.Note):
                print(item.text, file=sys.stderr, flush=True)
                continue
            sys.stdout.write(view.line(item))
            sys.stdout.flush()
    except HiveError as exc:
        _fail(exc)
    except KeyboardInterrupt:
        sys.exit(130)
