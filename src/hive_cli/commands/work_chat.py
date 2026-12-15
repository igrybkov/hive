"""`hive work done`, `take`, `release` and `plugin-dir`: the commands a step
and a chat session (the shipped `/hive-workflow` skill) end or take a step
with. Registered lazily on `hive work`."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Literal

from cyclopts import Parameter

from ..core.errors import HiveError
from ..git import get_main_repo
from ..ui.console import error


def _fail(exc: HiveError) -> None:
    error(str(exc))
    if exc.hint:
        error(exc.hint)
    sys.exit(exc.exit_code)


def _root(what: str) -> Path:
    try:
        return get_main_repo()
    except Exception:
        _fail(HiveError(f"{what} needs a git repository"))
        raise  # unreachable: _fail exits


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
    move: Annotated[
        str | None, Parameter(help="The next state, in a state with moves.")
    ] = None,
    ticket: Annotated[
        str | None,
        Parameter(help="A chat session: the ticket whose state it took."),
    ] = None,
    take: Annotated[
        str | None,
        Parameter(name="--take", help="A chat session: the id hive work take printed."),
    ] = None,
    session: Annotated[
        str | None,
        Parameter(
            help="A chat session: its Claude session id (${CLAUDE_SESSION_ID}), "
            "resumed by a later visit when it lives in the worktree."
        ),
    ] = None,
) -> None:
    """End the current step (agents call this). Then stop working.

    A chat session that took a state with `hive work take` passes --ticket
    and --take: hive commits the worktree, records the result and gives the state back.
    --session records the chat's Claude session for a later visit.

    Parameters
    ----------
    verdict
        pass or fail.
    """
    if not (ticket or take) and _pane_take():
        rt = _pane_take()
        _done_in_chat(
            rt.take_ticket, rt.take_id, verdict, summary, findings, move,
            session or rt.take_session, pane=True,
        )  # fmt: skip
        return
    if session is not None and not (ticket or take):
        _fail(
            HiveError(
                "--session is for a chat session: pass it with --ticket and --take"
            )
        )
    if ticket or take:
        _done_in_chat(ticket, take, verdict, summary, findings, move, session)
        return
    from ..services import work_ops

    try:
        note = work_ops.done(verdict, summary, findings, move)
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(
        f"Recorded {note.verdict} with {note.findings} finding(s). "
        "The step is over: end your turn now.\n"
    )


def _read(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HiveError(f"cannot read summary {path}: {exc.strerror}") from exc


def _pane_take():
    """The take of a ticket tab's step pane (its env names it), or None."""
    from ..config.runtime import RuntimeSettings

    rt = RuntimeSettings()
    return rt if rt.take_id and rt.take_ticket else None


PANE_DONE = (
    "Tell the coordinator (the first pane of this tab) that you are done: "
    "it continues the ticket.\n"
)


def _done_in_chat(
    ticket, take_id, verdict, summary, findings, move, session, pane=False
) -> None:
    from ..services import work_chat, work_ops

    if not (ticket and take_id):
        _fail(HiveError("a chat session passes both --ticket and --take to done"))
    root = _root("hive work done --ticket")
    try:
        items = work_ops.read_findings(findings) if findings else []
        result = work_chat.finish(
            ticket, root, verdict, take_id, _read(summary), items,
            move=move, session=session,
        )  # fmt: skip
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(
        f"Recorded {result.outcome} for {result.step}. "
        f"{ticket} is in {result.state} now.\n"
    )
    if pane:
        sys.stdout.write(PANE_DONE)
    else:
        sys.stdout.write(
            f"Continue it in the background: hive work {ticket} --headless\n"
        )
    if result.outcome != verdict:
        sys.exit(1)


def take(
    ticket: str,
    *,
    workflow: Annotated[
        str | None, Parameter(name=["--workflow", "-w"], help="Workflow name.")
    ] = None,
    force: Annotated[
        bool, Parameter(help="Take over another chat's live take of the state.")
    ] = False,
) -> None:
    """Take a ticket's interactive state into this chat session.

    hive holds the state for the chat, so no runner runs it meanwhile, and
    prints the step's prompt and a take id. Work in the ticket's worktree,
    then record the result with `hive work done --ticket --take`. A take
    runs no step: the state's headless steps run first (`hive work
    <ticket> --headless`).

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    """
    from ..services import work_chat, work_run

    root = _root("hive work take")
    opts = work_run.Options(
        workflow=workflow,
        headless=False,
        progress=lambda line: sys.stderr.write(line + "\n"),
    )
    try:
        taken = work_chat.take(ticket, root, opts, force=force)
    except HiveError as exc:
        _fail(exc)
    again = " (again: the earlier chat's take ends)" if taken.again else ""
    earlier = (
        f"Earlier session: {taken.resumes} (this state's earlier visit; continue "
        f"it with `claude --resume {taken.resumes}` in the worktree)\n"
        if taken.resumes
        else ""
    )
    sys.stdout.write(
        f"Took {taken.ticket} in state {taken.state}{again}: step {taken.step}, "
        f"round {taken.round}, attempt {taken.attempt}.\n"
        f"Take id: {taken.take_id}\n"
        f"Worktree: {taken.worktree}\n"
        f"{earlier}"
        "Work in that folder. Do not commit: hive commits when you finish.\n"
        "Finish with this command (where the prompt says `hive work done`):\n"
        f"  hive work done --ticket {taken.ticket} --take {taken.take_id} "
        "--verdict pass|fail [--summary FILE] [--move STATE] [--session ID]\n"
        "To give the state back unfinished: "
        f"hive work release {taken.ticket} --take {taken.take_id}\n"
        "\n--- prompt ---\n"
        f"{taken.prompt.rstrip()}\n"
        "--- end of prompt ---\n"
    )


def release(
    ticket: str,
    *,
    take: Annotated[
        str, Parameter(name="--take", help="The id hive work take printed.")
    ],
) -> None:
    """Give back an interactive state a chat session took, recording nothing.

    Parameters
    ----------
    ticket
        Ticket reference: local:ID, #N or gh:owner/repo#N.
    """
    from ..services import work_chat

    root = _root("hive work release")
    try:
        step = work_chat.release(ticket, root, take)
    except HiveError as exc:
        _fail(exc)
    sys.stdout.write(f"Gave back {step} of {ticket}.\n")


def plugin_dir() -> None:
    """Print the folder of hive's Claude Code plugin (for --plugin-dir).

    It holds the /hive:hive-workflow skill: claude --plugin-dir "$(hive work
    plugin-dir)".
    """
    from ..services import work_chat

    sys.stdout.write(f"{work_chat.plugin_dir()}\n")
