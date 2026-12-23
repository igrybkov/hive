"""`hive work fix`: run the workflow's fixer on a pull request's open
review threads, then rerun its checks. Registered lazily on `hive work`."""

from __future__ import annotations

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


def _root(what: str):
    try:
        return get_main_repo()
    except Exception:
        _fail(HiveError(f"{what} needs a git repository"))


def fix(
    ticket: str,
    *,
    workflow: Annotated[
        str | None, Parameter(name=["--workflow", "-w"], help="Workflow name.")
    ] = None,
    to: Annotated[
        str | None,
        Parameter(
            name=["--to"],
            help="States workflows: the state that fixes the threads (default: the "
            "current state if it starts a headless agent, or its only such move).",
        ),
    ] = None,
    force: Annotated[
        bool,
        Parameter(
            negative="", help="With --to: move even if the state does not list it."
        ),
    ] = False,
) -> None:
    """Fix the PR's open review threads (yours too), then rerun the checks.

    The fixer is the first loop's `fix:`. It gets every unresolved thread
    that hive or a person with write access started; readers' and bots'
    threads are left out. Then the loop's block runs again, even on a
    finished run, and new commits are pushed to the PR. hive resolves only
    its own threads; yours stay open for you.

    In a states workflow the threads go to a state that starts a headless
    agent: the current one, or the one --to names (the ticket moves there
    first, as with hive work move). Its visit runs from its first step, and
    every step of it gets them.

    Parameters
    ----------
    ticket
        Ticket reference: #N, gh:owner/repo#N or gitea:owner/repo#N.
    """
    from ..core import sigint
    from ..core.cancel import Cancel
    from ..services import work_fix, work_run
    from ..ui.views import work as work_views

    root = _root("hive work fix")
    opts = work_run.Options(
        workflow=workflow,
        progress=lambda line: sys.stderr.write(line + "\n"),
        cancel=Cancel(),
    )
    try:
        with sigint.stoppable(opts.cancel):
            result = work_fix.fix(ticket, root, opts, to=to, force=force)
    except HiveError as exc:
        _fail(exc)
    if result.report is None:
        skipped = work_fix.skipped_note(result.skipped)
        sys.stdout.write(
            f"Nothing to fix: no open review threads that count{skipped}.\n"
        )
        return
    if result.moved:
        frm, target = result.moved
        sys.stdout.write(f"Moved {ticket}: {frm} -> {target}.\n")
    sys.stdout.write(work_views.run_report(result.report, cwd=Path.cwd()))
    if result.report.finished in ("failed", "needs-human"):
        sys.exit(1)
