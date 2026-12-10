"""`hive work`: drive a ticket through a workflow of agent steps.

Phase 1 ships the workflow tooling: list, validate, schema, and a dry-run
render of the workflow a ticket would get.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

from cyclopts import App, Parameter

from ..core.errors import HiveError
from ..git import get_main_repo
from ..services import workflows
from ..ui.console import error
from ..ui.views import work as work_views

work_app = App(name="work", help="Drive tickets through agent workflows.")


def _repo_root() -> Path | None:
    try:
        return get_main_repo()
    except Exception:
        return None


def _fail(exc: HiveError) -> None:
    error(str(exc))
    if exc.hint:
        error(exc.hint)
    sys.exit(exc.exit_code)


@work_app.command(name="workflows")
def list_workflows() -> None:
    """List workflow names and the file each resolves to (first match wins)."""
    found = workflows.list_workflows(_repo_root())
    sys.stdout.write(work_views.workflow_list(found, cwd=Path.cwd()))


@work_app.command(name="validate")
def validate(path: Path | None = None) -> None:
    """Validate a workflow file or folder; with no path, every visible workflow.

    Parameters
    ----------
    path
        A workflow .yml file or a workflow folder.
    """
    try:
        loaded = workflows.validate(path, _repo_root())
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(work_views.validation(loaded, cwd=Path.cwd()))
    if not all(item.ok for item in loaded):
        sys.exit(1)


@work_app.command(name="schema")
def schema() -> None:
    """Print the workflow JSON Schema."""
    from ..work import jsonschema

    sys.stdout.write(jsonschema.dumps(jsonschema.workflow_schema()))


@work_app.command(name="config")
def config(
    ticket: str,
    workflow: Annotated[
        str | None, Parameter(name=["--workflow", "-w"], help="Workflow name.")
    ] = None,
) -> None:
    """Show the workflow a ticket gets and why, and render every template.

    Nothing runs: this validates the workflow and prints each step's
    preamble, prompt, shell line, env values and PR text.

    Parameters
    ----------
    ticket
        Ticket reference: 123, #123 or gh:owner/repo#123.
    """
    root = _repo_root()
    if root is None:
        _fail(HiveError("hive work config needs a git repository"))
    try:
        result = workflows.preview(ticket, root, workflow)
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(work_views.preview(result, cwd=Path.cwd()))
    if not result.ok:
        sys.exit(1)
