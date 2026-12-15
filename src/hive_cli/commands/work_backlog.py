"""`hive work next` and `hive work loop`: backlog mode. Registered lazily
on `hive work` (commands/work.py), so `help=` there stands in for the
first docstring line."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from cyclopts import Parameter

from ..core.errors import HiveError
from ..git import get_main_repo
from ..ui.console import error
from ..ui.views import work as work_views

if TYPE_CHECKING:
    from ..services.work_run import Options, RunReport

# next/loop run unattended, so headless is their default.
InteractiveOpt = Annotated[
    bool,
    Parameter(
        negative="",
        help="Pause at interactive steps (needs-input) instead of running "
        "them headless.",
    ),
]
HEADLESS_NOTE = (
    "Running headless: interactive steps run without a pane. "
    "Pass --interactive to pause at them instead."
)
_Source = Annotated[
    str | None,
    Parameter(help="Ticket source: local (default) or github (origin's issues)."),
]
_Query = Annotated[
    str | None,
    Parameter(
        help="Only matching tickets. Local: words, and label:NAME. "
        "GitHub: a search string."
    ),
]


def _fail(exc: HiveError) -> None:
    error(str(exc))
    if exc.hint:
        error(exc.hint)
    sys.exit(exc.exit_code)


def _need_repo(what: str) -> Path:
    try:
        return get_main_repo()
    except Exception:
        _fail(HiveError(f"{what} needs a git repository"))
        raise  # unreachable: _fail exits


def _options(headless: bool = False) -> Options:
    from ..core.cancel import Cancel
    from ..services import work_run

    return work_run.Options(
        headless=headless,
        progress=lambda line: sys.stderr.write(line + "\n"),
        cancel=Cancel(),
    )


def _backlog_options(interactive: bool) -> Options:
    opts = _options(headless=not interactive)
    if not interactive:
        opts.progress(HEADLESS_NOTE)
    return opts


def _report(report: RunReport) -> None:
    sys.stdout.write(work_views.run_report(report, cwd=Path.cwd()))
    if report.finished in ("failed", "needs-human"):
        sys.exit(1)


def next_ticket(
    *,
    source: _Source = None,
    query: _Query = None,
    interactive: InteractiveOpt = False,
) -> None:
    """Claim the next ticket a worker may take and run it.

    It takes ready tickets, tickets in a headless agent state, and (on
    GitHub) needs-input tickets whose question has a settled reply; never
    human or interactive states. The claim is read back, so two runners
    never take the same ticket: the one that lost moves on to the next.
    """
    from ..core import sigint
    from ..services import work_backlog

    root = _need_repo("hive work next")
    opts = _backlog_options(interactive)
    try:
        with sigint.stoppable(opts.cancel, drain=True):
            report = work_backlog.run_next(root, opts, source=source, query=query)
    except HiveError as exc:
        _fail(exc)
    if report is None:
        sys.stdout.write("No ready tickets.\n")
        return
    _report(report)


def loop(
    *,
    max_runs: Annotated[
        int, Parameter(name="--max", help="How many runs to keep in flight.")
    ],
    source: _Source = None,
    query: _Query = None,
    interactive: InteractiveOpt = False,
) -> None:
    """Keep N tickets in flight; start the next one when one ends.

    Picks tickets as `hive work next` does. Runs counted at the ticket
    source take slots too, wherever they run. On GitHub the count comes
    from the same search (with --query, only matching tickets count); with
    the s3 artifact store, loops on several machines take turns through a
    lock in the bucket, otherwise they can overshoot N for a moment. Stops
    when no ticket is left to take. Ctrl+C (or `hive work stop` on any of
    its tickets) stops every run: the tickets go back to what they were.
    SIGTERM (a pod shutting down) stops it like Ctrl+C; a second SIGTERM
    ends it at once.
    """
    from ..core import sigint
    from ..services import work_backlog

    root = _need_repo("hive work loop")
    progress = _options().progress
    opts = _backlog_options(interactive)
    try:
        with sigint.stoppable(opts.cancel, drain=True):
            report = work_backlog.run_loop(
                root,
                max_runs,
                opts,
                source=source,
                query=query,
                on_start=lambda t: progress(f"started {t.ref}: {t.title}"),
                on_finish=lambda f: progress(f"{f.ticket}: {f.result}"),
            )
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(work_views.loop_report(report))
    if report.interrupted:
        sys.exit(130)
