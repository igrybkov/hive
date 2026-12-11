"""`hive work`: drive a ticket through a workflow of agent steps.

Workflow tooling (list, validate, schema, config), headless runs of local
tickets, and the commands agents and gate steps call (done, findings).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Literal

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


@work_app.default
def start(
    ticket: str | None = None,
    *,
    workflow: Annotated[
        str | None, Parameter(name=["--workflow", "-w"], help="Workflow name.")
    ] = None,
    headless: Annotated[
        bool, Parameter(negative="", help="Run interactive steps headless too.")
    ] = False,
    from_step: Annotated[
        str | None,
        Parameter(name="--from", help="Rerun from this top-level step."),
    ] = None,
) -> None:
    """Start or continue a run for a ticket.

    Each step writes an artifact, so a stopped run continues where it left
    off. If the workflow or the repo changed since then, the block where the
    run stopped starts over. Without a forge the run ends at a local branch
    plus this report.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID (a markdown file in the work tickets folder).
    """
    from ..services import work_run

    if ticket is None:
        work_app.help_print([])
        return
    root = _repo_root()
    if root is None:
        _fail(HiveError("hive work needs a git repository"))
    opts = work_run.Options(
        workflow=workflow,
        headless=headless,
        restart_from=from_step,
        progress=lambda line: sys.stderr.write(line + "\n"),
    )
    try:
        report = work_run.run(ticket, root, opts)
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(work_views.run_report(report, cwd=Path.cwd()))
    if report.finished in ("failed", "needs-human"):
        sys.exit(1)


@work_app.command(name="done")
def done(
    *,
    verdict: Annotated[
        Literal["pass", "fail"], Parameter(help="Did the step's task pass?")
    ],
    summary: Annotated[
        Path | None, Parameter(help="Markdown file with what you did and why.")
    ] = None,
    findings: Annotated[
        Path | None, Parameter(help="YAML or JSON list of findings.")
    ] = None,
) -> None:
    """End the current step (agents call this). Then stop working.

    Parameters
    ----------
    verdict
        pass or fail.
    """
    from ..services import work_ops

    try:
        note = work_ops.done(verdict, summary, findings)
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(
        f"Recorded {note.verdict} with {note.findings} finding(s). "
        "The step is over: end your turn now.\n"
    )


@work_app.command(name="findings")
def findings(
    ticket: str | None = None,
    *,
    severity: Annotated[
        Literal["critical", "major", "minor", "nit"] | None,
        Parameter(help="Only this severity and worse."),
    ] = None,
    status: Annotated[
        Literal["open", "fixed", "dismissed"] | None,
        Parameter(help="Only findings with this status."),
    ] = None,
    none: Annotated[
        bool, Parameter(negative="", help="Exit 1 when anything matches (gates).")
    ] = False,
) -> None:
    """List the run's current findings (each step's latest artifact).

    Parameters
    ----------
    ticket
        Ticket reference; inside a step, the current run.
    """
    from ..services import work_ops

    try:
        run_dir = work_ops.run_dir_for(ticket, _repo_root())
    except HiveError as exc:
        _fail(exc)
    items = work_ops.filter_findings(
        work_ops.current_findings(work_ops.artifacts(run_dir)), severity, status
    )
    sys.stdout.write(work_views.findings(items))
    if none and items:
        sys.exit(1)


@work_app.command(name="show")
def show(ticket: str) -> None:
    """Show every artifact of a ticket's run, oldest first.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID.
    """
    from ..services import work_ops

    try:
        run_dir = work_ops.run_dir_for(ticket, _repo_root())
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(work_views.show(work_ops.artifacts(run_dir)))


@work_app.command(name="status")
def status() -> None:
    """List this repo's runs: status, last step, cost, and who runs them."""
    from ..services import work_ops

    root = _repo_root()
    if root is None:
        _fail(HiveError("hive work status needs a git repository"))
    try:
        rows = work_ops.status(root)
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(work_views.status(rows))
