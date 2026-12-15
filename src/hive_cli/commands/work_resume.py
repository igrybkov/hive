"""`hive work resume`: continue every run in flight. Inside Zellij or tmux
it reopens the tickets' tabs (services/work_restore.py); elsewhere, on the
s3 store, or with --headless it runs them here, one after another
(work_control.resume_all). Registered lazily on `hive work`
(commands/work.py)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

from cyclopts import Parameter

from ..core.errors import HiveError
from ..git import get_main_repo
from ..ui.console import error

_Source = Annotated[
    str | None,
    Parameter(help="Ticket source: local (default) or github (origin's issues)."),
]
_Headless = Annotated[
    bool,
    Parameter(negative="", help="Run them here, headless, even inside Zellij or tmux."),
]


def _fail(exc: HiveError) -> None:
    error(str(exc))
    if exc.hint:
        error(exc.hint)
    sys.exit(exc.exit_code)


def _progress(line: str) -> None:
    sys.stderr.write(line + "\n")


def _need_repo() -> Path:
    try:
        return get_main_repo()
    except Exception:
        _fail(HiveError("hive work resume needs a git repository"))
        raise  # unreachable: _fail exits


def resume(*, source: _Source = None, headless: _Headless = False) -> None:
    """Continue every run in flight.

    Inside Zellij or tmux, reopens each in-flight ticket's tab in its
    worktree, without taking focus: the coordinator, which continues the
    run, and a step pane that waited for you, on its own Claude session.
    Tickets paused on a question get their tab too. Elsewhere, on the s3
    store, or with --headless, runs them here one after another,
    interactive steps too; paused, stopped, failed and needs-human runs
    wait for you. With --source github: origin's issues, and also
    needs-input ones whose question has a settled reply.
    """
    from ..services import work_tab

    root = _need_repo()
    if not headless and work_tab.in_session():
        note = work_tab.blocked(source=source)
        if note is None:
            _restore(root, source)
            return
        _progress(f"warning: {note}")
    _headless(root, source)


def _restore(root: Path, source: str | None) -> None:
    from ..core import paths
    from ..services import work_restore
    from ..ui.views import work_panes

    try:
        items = work_restore.restore_all(root, source, hive=paths.hive_executable())
    except HiveError as exc:
        _fail(exc)
        raise  # unreachable: _fail exits
    sys.stdout.write(work_panes.restored(items))
    if any(i.error for i in items):
        sys.exit(1)


def _headless(root: Path, source: str | None) -> None:
    """Nobody watches a recovered run, so an interactive step must not
    pause it out of in-progress: headless."""
    from ..core import sigint
    from ..core.cancel import Cancel
    from ..services import work_control, work_run
    from ..ui.views import work as work_views

    shared = work_run.Options(headless=True, progress=_progress, cancel=Cancel())
    try:
        with sigint.stoppable(shared.cancel, drain=True):
            items = work_control.resume_all(root, lambda: shared, source=source)
    except HiveError as exc:
        _fail(exc)
        raise  # unreachable: _fail exits
    sys.stdout.write(work_views.resumed(items, cwd=Path.cwd()))
    if any(
        i.error or (i.report and i.report.finished in ("failed", "needs-human"))
        for i in items
    ):
        sys.exit(1)
