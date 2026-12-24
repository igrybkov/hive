"""`hive work`: drive a ticket through a workflow of agent steps.

Workflow tooling (list, validate, schema, config), headless runs of local
tickets, run control (new, answer, approve, stop, resume, attach), backlog
mode (next, loop), and the commands agents and gate steps call (done, ask,
findings).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from cyclopts import App, Parameter

from ..core.errors import HiveError
from ..git import get_main_repo
from ..services import workflows
from ..ui.console import error
from ..ui.views import work as work_views

if TYPE_CHECKING:
    from ..services.work_run import Options, RunReport

work_app = App(name="work", help="Drive tickets through agent workflows.")
# move and comment (states workflows): lazy, so `help` stands in for the docstring.
_BOARD = "hive_cli.commands.work_board"
_MOVE = "Move a ticket to another state (a person's move); --force for any state."
work_app.command(f"{_BOARD}:move", name="move", help=_MOVE)
_COMMENT = "Leave feedback on a ticket. The next agent state gets it as input."
work_app.command(f"{_BOARD}:comment", name="comment", help=_COMMENT)
# The chat side (the /hive-workflow skill) and `done`: lazy too.
_CHAT = "hive_cli.commands.work_chat"
_DONE = "End the current step (agents call this). Then stop working."
work_app.command(f"{_CHAT}:done", name="done", help=_DONE)
_TAKE = "Take a ticket's interactive state into this chat session."
work_app.command(f"{_CHAT}:take", name="take", help=_TAKE)
_RELEASE = "Give back an interactive state a chat session took."
work_app.command(f"{_CHAT}:release", name="release", help=_RELEASE)
_PLUGIN = "Print the folder of hive's Claude Code plugin (for --plugin-dir)."
work_app.command(f"{_CHAT}:plugin_dir", name="plugin-dir", help=_PLUGIN)
_SKILL = (
    "Install hive's /hive-workflow skill for Claude Code, Copilot CLI or Codex "
    "(install, remove, status)."
)
work_app.command("hive_cli.commands.work_skill:skill_app", name="skill", help=_SKILL)
_FIX = (
    "Run the workflow's fixer on the PR's open review threads, then rerun its checks."
)
work_app.command("hive_cli.commands.work_fix:fix", name="fix", help=_FIX)
_DISMISS = "Dismiss an open finding: it no longer blocks a loop or a gate."
work_app.command(
    "hive_cli.commands.work_dismiss:dismiss", name="dismiss", help=_DISMISS
)
_UNDISMISS = "Undo a dismissal: the finding counts again."
work_app.command(
    "hive_cli.commands.work_dismiss:undismiss", name="undismiss", help=_UNDISMISS
)
# Backlog mode and the tab's step panes: lazy too.
_BACKLOG = "hive_cli.commands.work_backlog"
_NEXT = """Claim the next ticket a worker may take and run it.

It takes ready tickets, tickets in a headless agent state, and (on
GitHub) needs-input tickets whose question has a settled reply; never
human or interactive states. The claim is read back, so two runners
never take the same ticket: the one that lost moves on to the next."""
work_app.command(f"{_BACKLOG}:next_ticket", name="next", help=_NEXT)
_LOOP = """Keep N tickets in flight; start the next one when one ends.

Picks tickets as `hive work next` does. Runs counted at the ticket
source take slots too, wherever they run. On GitHub the count comes
from the same search (with --query, only matching tickets count); with
the s3 artifact store, loops on several machines take turns through a
lock in the bucket, otherwise they can overshoot N for a moment. Stops
when no ticket is left to take. Ctrl+C (or `hive work stop` on any of
its tickets) stops every run: the tickets go back to what they were.
SIGTERM (a pod shutting down) stops it like Ctrl+C; a second SIGTERM
ends it at once."""
work_app.command(f"{_BACKLOG}:loop", name="loop", help=_LOOP)
_FOLLOW = """Show one step's agent events from the ticket tab's run.

The ticket tab's step panes run this. It ends when the run ends."""
work_app.command("hive_cli.commands.work_tab:follow", name="follow", help=_FOLLOW)
_COORDINATOR = """Start the ticket tab's coordinator: Claude with hive's plugin.

The ticket tab's first pane runs this. It drops agent, step and
credential names from its own environment, sets HIVE_TICKET_TAB and
hands off to Claude."""
work_app.command(
    "hive_cli.commands.work_tab:coordinator", name="coordinator", help=_COORDINATOR
)
_RESUME = """Continue every run in flight.

Inside Zellij or tmux, reopens each in-flight ticket's tab in its
worktree, without taking focus: the coordinator, which continues the
run, and a step pane that waited for you, on its own Claude session.
Tickets paused on a question get their tab too. Elsewhere, on the s3
store, or with --headless, runs them here one after another,
interactive steps too; paused, stopped, failed and needs-human runs
wait for you. With --source github: origin's issues, and also
needs-input ones whose question has a settled reply."""
work_app.command("hive_cli.commands.work_resume:resume", name="resume", help=_RESUME)
_WATCH = "Print a ticket's run events, one line each, as they happen."
work_app.command("hive_cli.commands.work_watch:watch", name="watch", help=_WATCH)

WorkflowOpt = Annotated[
    str | None, Parameter(name=["--workflow", "-w"], help="Workflow name.")
]
_HEADLESS = "Run interactive steps headless too (a states workflow stops instead)."
HeadlessOpt = Annotated[bool, Parameter(negative="", help=_HEADLESS)]
HereOpt = Annotated[
    bool,
    Parameter(negative="", help="Run here, in this pane, even inside a mux session."),
]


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


def _need_repo(what: str) -> Path:
    root = _repo_root()
    if root is None:
        _fail(HiveError(f"{what} needs a git repository"))
    assert root is not None  # _fail exits
    return root


def _options(
    workflow: str | None = None,
    headless: bool = False,
    restart_from: str | None = None,
) -> Options:
    from ..core.cancel import Cancel
    from ..services import work_run

    return work_run.Options(
        workflow=workflow,
        headless=headless,
        restart_from=restart_from,
        progress=lambda line: sys.stderr.write(line + "\n"),
        cancel=Cancel(),
    )


@contextmanager
def _stoppable(opts: Options, drain: bool = False) -> Iterator[Options]:
    """Signals for a run (core/sigint.stoppable); `drain` for worker commands."""
    from ..core import sigint

    with sigint.stoppable(opts.cancel, drain=drain):
        yield opts


def _progress(line: str) -> None:
    sys.stderr.write(line + "\n")


def _in_tab(
    ticket: str,
    root: Path,
    opts: Options,
    run: Callable[[Options], RunReport],
    allowed: bool = True,
) -> RunReport:
    """Run in place; in the ticket's own tab, with step panes (work_tab)."""
    from ..core import paths
    from ..services import work_tab

    mode = work_tab.mode(ticket) if allowed else "off"
    if mode == "elsewhere":
        opts.progress(
            f"warning: this is another ticket's tab: {ticket} runs here, without panes"
        )
    if mode != "here":
        return run(opts)
    got = work_tab.run_here(ticket, root, opts, run, hive=paths.hive_executable())
    if got.pane is not None:
        sys.stdout.write(work_views.step_pane(got.pane, ticket))
    return got.report


def _report(report: RunReport) -> None:
    sys.stdout.write(work_views.run_report(report, cwd=Path.cwd()))
    if report.finished in ("failed", "needs-human"):
        sys.exit(1)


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
def config(ticket: str, workflow: WorkflowOpt = None) -> None:
    """Show the workflow a ticket gets and why, and render every template.

    Nothing runs: this validates the workflow and prints each step's
    preamble, prompt, shell line, env values and PR text.

    Parameters
    ----------
    ticket
        Ticket reference: 123, #123 or gh:owner/repo#123.
    """
    root = _need_repo("hive work config")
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
    workflow: WorkflowOpt = None,
    headless: HeadlessOpt = False,
    from_step: Annotated[
        str | None,
        Parameter(name="--from", help="Rerun from this top-level step."),
    ] = None,
    here: HereOpt = False,
) -> None:
    """Start or continue a run for a ticket.

    Each step writes an artifact, so a stopped run continues where it left
    off. If the workflow or the repo changed since then, the block where the
    run stopped starts over. GitHub tickets push the branch and open a draft
    PR; without a forge the run ends at a local branch plus this report.

    Inside Zellij or tmux, a bare `hive work <ticket>` opens (or focuses) the
    ticket's tab, with a coordinator chat in its first pane.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID (a markdown file in the work tickets
        folder), a GitHub issue: gh:owner/repo#N, #N or N, or a Gitea or
        Forgejo issue: gitea:owner/repo#N.
    """
    from ..services import work_run

    if ticket is None:
        work_app.help_print([])
        return
    from ..core import paths
    from ..services import work_tab

    root = _need_repo("hive work")
    bare = not (headless or here or workflow or from_step)
    try:
        if bare and (note := work_tab.blocked(ticket)):
            _progress(f"warning: {note}")
        if bare and work_tab.mode(ticket) == "open":
            opened = work_tab.open_tab(
                ticket, root, progress=_progress, hive=paths.hive_executable()
            )
            sys.stdout.write(work_views.tab_opened(opened))
            return
        with _stoppable(_options(workflow, headless, from_step)) as opts:
            report = _in_tab(
                ticket,
                root,
                opts,
                lambda o: work_run.run(ticket, root, o),
                allowed=not headless,
            )
    except HiveError as exc:
        _fail(exc)
    _report(report)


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
        run_dir = work_ops.synced_run_dir(ticket, _repo_root())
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
        run_dir = work_ops.synced_run_dir(ticket, _repo_root())
    except HiveError as exc:
        _fail(exc)
    found = work_ops.artifacts(run_dir)
    state = work_ops.show_state(ticket, _repo_root())
    sys.stdout.write(work_views.show(found, work_ops.answers(run_dir), state))


@work_app.command(name="status")
def status() -> None:
    """List this repo's runs: status, last step, cost, and who runs them."""
    from ..services import work_ops

    root = _need_repo("hive work status")
    try:
        report = work_ops.status(root)
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(work_views.status(report))


@work_app.command(name="ask")
def ask(
    question: str,
    *,
    options: Annotated[
        str | None, Parameter(help="Comma-separated choices, e.g. a,b.")
    ] = None,
) -> None:
    """Ask the user a question (agents call this). Then stop working.

    The run pauses until `hive work answer`; the answer comes back to this
    session as the next message. On a GitHub ticket the question goes on
    the issue; a reply comment answers it.

    Parameters
    ----------
    question
        What you need to know.
    """
    from ..services import work_ops

    choices = options.split(",") if options else []
    try:
        work_ops.ask(question, choices)
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(
        "Question recorded. The step pauses for the answer: end your turn now.\n"
    )


@work_app.command(name="answer")
def answer(
    ticket: str,
    text: str,
    *,
    step: Annotated[
        str | None, Parameter(help="The asking step, when several wait.")
    ] = None,
) -> None:
    """Answer a waiting question, then continue the run.

    The step resumes its agent session with the answer as the next message.
    On GitHub it is posted as a comment on the issue.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    text
        The answer.
    """
    from ..services import work_control

    root = _need_repo("hive work answer")
    try:
        with _stoppable(_options()) as opts:
            report = _in_tab(
                ticket,
                root,
                opts,
                lambda o: work_control.answer(ticket, text, root, o, step=step),
            )
    except HiveError as exc:
        _fail(exc)
    _report(report)


@work_app.command(name="new")
def new(
    idea: str,
    *,
    source: Annotated[
        Literal["local"], Parameter(help="Where to create the ticket.")
    ] = "local",
    workflow: WorkflowOpt = None,
    headless: HeadlessOpt = False,
) -> None:
    """Create a ticket from an idea, then start it.

    Parameters
    ----------
    idea
        The first line is the title; the rest is the body.
    """
    from ..services import work_control

    root = _need_repo("hive work new")
    try:
        with _stoppable(_options(workflow, headless)) as opts:
            report = work_control.new(idea, root, opts)
    except HiveError as exc:
        _fail(exc)
    _report(report)


@work_app.command(name="stop")
def stop(
    ticket: str,
    *,
    step: Annotated[
        str | None,
        Parameter(help="Stop only this step; the steps beside it run on."),
    ] = None,
) -> None:
    """Stop a running ticket's steps. Continue it later, or attach to a step.

    The runner kills its agents, records each stopped step, and leaves the
    ticket ready. With --step, the other steps of the batch finish first.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    """
    from ..services import work_control

    root = _need_repo("hive work stop")
    try:
        result = work_control.stop(ticket, root, step=step)
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(work_views.stopped(result))


@work_app.command(name="approve")
def approve(ticket: str) -> None:
    """Skip a paused interactive step (recorded as passed), then continue.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    """
    from ..services import work_control

    root = _need_repo("hive work approve")
    approved: list[str] = []

    def run(o: Options) -> RunReport:
        names, got = work_control.approve(ticket, root, o)
        approved.extend(names)
        return got

    try:
        with _stoppable(_options()) as opts:
            report = _in_tab(ticket, root, opts, run)
    except HiveError as exc:
        _fail(exc)
    done = ", ".join(approved) or "nothing (the run moved on meanwhile)"
    sys.stdout.write(f"Approved: {done}\n")
    _report(report)


@work_app.command(name="attach")
def attach(
    ticket: str,
    *,
    step: Annotated[
        str | None, Parameter(help="The step (default: the waiting one).")
    ] = None,
    exec_: Annotated[
        bool, Parameter(name="--exec", negative="", help="Open it now.")
    ] = False,
) -> None:
    """Print the command that reopens a step's agent session as a chat.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    """
    from ..services import work_control

    root = _need_repo("hive work attach")
    try:
        plan = work_control.attach(ticket, root, step=step)
    except HiveError as exc:
        _fail(exc)
    if not exec_:
        sys.stdout.write(work_views.attach(plan))
        return
    from ..services import work_checks

    os.chdir(plan.worktree)
    # The agent's own allowlist: no forge token, cloud key or other agent's
    # login, whatever this shell (or a pane's multiplexer server) holds.
    # The GitHub App's key never reaches it either.
    env = work_checks.without_secrets(work_control.attach_env(plan.agent, os.environ))
    os.execvpe(plan.argv[0], plan.argv, env)
