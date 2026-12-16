"""`hive work dismiss`: set one open finding aside. Registered lazily on
`hive work`."""

from __future__ import annotations

import shlex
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


def dismiss(
    ticket: str,
    finding: str,
    *,
    step: Annotated[
        str | None,
        Parameter(
            help="The finding's step, as `hive work findings` shows it in "
            "brackets (needed when several steps have the id)."
        ),
    ] = None,
    reason: Annotated[str, Parameter(help="Why; kept with the dismissal.")] = "",
) -> None:
    """Dismiss an open finding: it no longer blocks a loop or a gate.

    It reads `dismissed` in `hive work findings` and `show`, a loop's
    progress check stops counting it, and a fixer no longer gets it. The
    step's own outcome stays. A re-review that reports the problem again
    makes a new finding. Only the local and s3 artifact stores keep
    dismissals.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    finding
        The finding's id, as `hive work findings` lists it (F1).
    """
    from ..services import work_ops

    root = _root("hive work dismiss")
    try:
        done = work_ops.dismiss(ticket, finding, root, step=step, reason=reason)
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(
        f"Dismissed {done.finding.id} of {done.step} (round {done.round}, "
        f"attempt {done.attempt}). Continue with `hive work {shlex.quote(done.ref)}`.\n"
    )
