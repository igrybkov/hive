"""`hive work fix <ticket>`: run the workflow's fixer on the pull request's
open review threads, then rerun the checks.

Threads that count: hive's own agent threads and threads a writer started
(in token mode that includes the user's own unmarked threads). Readers' and
bots' threads never reach an agent. The fixer is the first loop's `fix:`
(its agent, prompt and `resume`); it runs as step @fix, then the run
restarts at that loop's top-level step, so the review and the gate run
again. A re-review replaces hive's old threads (work_reports resolves
them); the user's threads stay open for the user to resolve.

A `states:` workflow has no fixer of its own: the threads go to one agent
state's visit as the `threads` variable, for every step of it. That is the
state `--to` names, else the current one, else the only state a person may
move the ticket to; it must start a headless agent. A ticket in another
state is moved there first, as `hive work move` does. The visit runs from
its first step, also one that was left halfway or parked.
Everything that can refuse does so before the move.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

from ..core.errors import HiveError
from ..work import review, states
from ..work.ledger import Ledger
from ..work.models import Workflow
from . import work_control, work_open, work_run, work_states, work_states_board

LOCAL_HINT = "hive work fix reads pull request review threads; local tickets have none"


@dataclass(frozen=True)
class FixResult:
    threads: int  # handed to the fixer
    skipped: int  # readers' and bots' threads left out
    report: work_run.RunReport | None  # None: nothing to fix
    moved: tuple[str, str] | None = None  # states: (from, to) before the run


def _pr(run: work_open.Opened):
    forge = run.forge
    if forge is None or not forge.capabilities.thread_resolve:
        raise HiveError(f"{run.ticket.ref} has no pull request threads to read",
                        hint=LOCAL_HINT)  # fmt: skip
    pr = forge.find_pr(run.branch)
    if pr is None:
        raise HiveError(
            f"{run.ticket.ref} has no open pull request",
            hint=f"open one first: run `hive work {run.ticket.ref}`",
        )
    return forge, pr


def _fix_top(model: Workflow) -> str:
    """The top-level step of a steps workflow's loop with a fixer."""
    found = review.fix_loop(model)
    if found is None:
        raise HiveError(
            "the workflow has no loop with a fixer",
            hint="add a `loop:` with `fix:` to the workflow",
        )
    return found[0]


def _current_state(
    run: work_open.Opened, model: Workflow, opts: work_run.Options, found: list
) -> str:
    """The ticket's state, read only. A state that differs from the last
    record is someone's move: only a writer's counts, as in a run. (Moving
    on from a reader's label would make it hive's own.)"""
    work_states_board.bind(run.tickets, model)
    work_states_board.refuse_unread(run.tickets, model)
    ticket = run.tickets.get(run.ticket.id)
    ledger = Ledger(a.meta for a in found)
    current = work_states.current_state(model, ticket, ledger)
    recorded = ledger.last.to if ledger.last else None
    if work_states.known(model, ticket.state) and current != recorded:
        seen = SimpleNamespace(tickets=run.tickets, ticket=ticket, opts=opts)
        if work_states_board.moved_by(seen, current) is None:
            raise HiveError(
                f"{ticket.ref} is labelled {current}, but nobody with write "
                "access moved it there",
                hint=f"`hive work {ticket.ref}` puts the label back",
            )
    return current


def _state_target(
    model: Workflow, ref: str, current: str, to: str | None, force: bool
) -> str:
    """The state that gets the threads: its visit must start a headless
    agent, or nobody would read them."""
    if to is not None:
        work_states.check_move(model, current, to, force)
        if not states.starts_headless_agent(model, to):
            raise HiveError(
                f"{to} starts no headless agent: the threads need one to read them"
            )
        return to
    if states.starts_headless_agent(model, current):
        return current
    # A move that is a signal's target too is listed twice.
    moves = dict.fromkeys(states.allowed_moves(model, current))
    names = [s for s in moves if states.starts_headless_agent(model, s)]
    if len(names) == 1:
        return names[0]
    raise HiveError(
        f"{ref} is in {current}, which starts no headless agent: name the state "
        "that fixes the threads",
        hint="pass --to <state> (states you can move to that start a headless "
        f"agent: {', '.join(names) or 'none'})",
    )


def _fix_states(
    ref: str,
    model: Workflow,
    main_repo: Path,
    opts: work_run.Options,
    where: tuple[str, str],
    force: bool,
) -> tuple[work_run.RunReport, tuple[str, str] | None]:
    """Run the target state with the threads (`opts.fix`), from its first
    step: the current visit may be past its agents, and so may a visit a
    person moved the ticket out of halfway, which a move back continues."""
    current, target = where
    pipeline = states.state_pipeline(model, target)
    assert pipeline is not None and pipeline.steps  # _state_target checked it
    opts = replace(opts, restart_from=pipeline.steps[0].name)
    moved = None
    if target != current:
        done = work_control.move(
            ref, target, main_repo, force=force, workflow=opts.workflow
        )
        moved = (done.frm, done.to)
    return work_run.run(ref, main_repo, opts), moved


def skipped_note(skipped: int) -> str:
    return f" ({skipped} skipped: no write access)" if skipped else ""


def fix(
    ref: str,
    main_repo: Path,
    opts: work_run.Options,
    *,
    to: str | None = None,
    force: bool = False,
) -> FixResult:
    """`to`, `force`: states workflows only, as in `hive work move`."""
    if ref.startswith("local:"):
        raise HiveError(f"{ref} is a local ticket", hint=LOCAL_HINT)
    run = work_open.open_run(ref, main_repo, provision=True)
    if check := getattr(run.tickets, "require_writer", None):
        check("fix review threads")
    forge, pr = _pr(run)
    found = run.store.all()
    source, model = work_run.load_workflow(run.ticket, main_repo, opts, found)
    where = None
    if model.states is not None:
        # The run checks this too, but only after the move.
        work_run.same_workflow(found, source.name, run.ticket.ref)
        current = _current_state(run, model, opts, found)
        where = current, _state_target(model, run.ticket.ref, current, to, force)
    elif to is not None:
        raise HiveError(
            "--to moves a states workflow's ticket; this workflow has steps",
            hint="drop --to",
        )
    top = "" if where else _fix_top(model)
    counted, skipped = review.fixable(forge.threads(pr))
    if not counted:
        return FixResult(0, skipped, None)
    into = f" in {where[1]}" if where else ""
    opts.progress(f"Fixing {len(counted)} thread(s){into}{skipped_note(skipped)}")
    opts = replace(opts, fix=review.FixRequest(review.thread_vars(counted), top))
    ref = run.ticket.ref
    if where:
        report, moved = _fix_states(ref, model, main_repo, opts, where, force)
        return FixResult(len(counted), skipped, report, moved)
    report = work_run.run(ref, main_repo, replace(opts, restart_from=top))
    return FixResult(len(counted), skipped, report)
