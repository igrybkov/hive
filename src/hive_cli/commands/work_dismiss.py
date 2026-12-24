"""`hive work dismiss` and `undismiss`: set one open finding aside, and take
that back. Registered lazily on `hive work`."""

from __future__ import annotations

import shlex
import sys
from typing import TYPE_CHECKING, Annotated

from cyclopts import Parameter

from ..core.errors import HiveError
from ..git import get_main_repo
from ..ui.console import error

if TYPE_CHECKING:
    from ..services.work_ops import Dismissed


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


_Step = Annotated[
    str | None,
    Parameter(
        help="The finding's step, as `hive work findings` shows it in "
        "brackets (needed when several steps have the id)."
    ),
]


def dismiss(
    ticket: str,
    finding: str,
    *,
    step: _Step = None,
    reason: Annotated[str, Parameter(help="Why; kept with the dismissal.")] = "",
) -> None:
    """Dismiss an open finding: it no longer blocks a loop or a gate.

    It reads `dismissed` in `hive work findings` and `show`, a loop's
    progress check stops counting it, and a fixer no longer gets it. The
    step's own outcome stays. A re-review that reports the problem again
    makes a new finding. On the forge artifact store it replies on the
    finding's review thread and resolves it; resolving a hive thread on
    GitHub by hand counts too.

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
    _say("Dismissed", done)


def undismiss(ticket: str, finding: str, *, step: _Step = None) -> None:
    """Undo a dismissal: the finding counts again.

    It reads `open` again in `hive work findings` and `show`, blocks loops
    and gates, and a fixer gets it. On the forge artifact store it opens
    the finding's review thread again.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    finding
        The finding's id, as `hive work findings` lists it (F1).
    """
    from ..services import work_ops

    root = _root("hive work undismiss")
    try:
        done = work_ops.undismiss(ticket, finding, root, step=step)
    except HiveError as exc:
        _fail(exc)
    _say("Undismissed", done)


def _say(what: str, done: Dismissed) -> None:
    sys.stdout.write(
        f"{what} {done.finding.id} of {done.step} (round {done.round}, "
        f"attempt {done.attempt}). Continue with `hive work {shlex.quote(done.ref)}`.\n"
    )
