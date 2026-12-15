"""`hive work fix <ticket>`: run the workflow's fixer on the pull request's
open review threads, then rerun the checks.

Threads that count: hive's own agent threads and threads a writer started
(in token mode that includes the user's own unmarked threads). Readers' and
bots' threads never reach an agent. The fixer is the first loop's `fix:`
(its agent, prompt and `resume`); it runs as step @fix, then the run
restarts at that loop's top-level step, so the review and the gate run
again. A re-review replaces hive's old threads (work_reports resolves
them); the user's threads stay open for the user to resolve.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from ..core.errors import HiveError
from ..work import review
from . import work_open, work_run

LOCAL_HINT = "hive work fix reads pull request review threads; local tickets have none"


@dataclass(frozen=True)
class FixResult:
    threads: int  # handed to the fixer
    skipped: int  # readers' and bots' threads left out
    report: work_run.RunReport | None  # None: nothing to fix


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


def _loop_top(run: work_open.Opened, main_repo: Path, opts: work_run.Options) -> str:
    _, model = work_run.load_workflow(run.ticket, main_repo, opts, run.store.all())
    if model.states is not None:
        raise HiveError(
            "hive work fix runs a loop's fixer; a states workflow has none",
            hint="comment on the ticket instead: the next agent state reads it",
        )
    found = review.fix_loop(model)
    if found is None:
        raise HiveError(
            "the workflow has no loop with a fixer",
            hint="add a `loop:` with `fix:` to the workflow",
        )
    return found[0]


def skipped_note(skipped: int) -> str:
    return f" ({skipped} skipped: no write access)" if skipped else ""


def fix(ref: str, main_repo: Path, opts: work_run.Options) -> FixResult:
    if ref.startswith("local:"):
        raise HiveError(f"{ref} is a local ticket", hint=LOCAL_HINT)
    run = work_open.open_run(ref, main_repo, provision=True)
    if check := getattr(run.tickets, "require_writer", None):
        check("fix review threads")
    forge, pr = _pr(run)
    top = _loop_top(run, main_repo, opts)
    counted, skipped = review.fixable(forge.threads(pr))
    if not counted:
        return FixResult(0, skipped, None)
    opts.progress(f"Fixing {len(counted)} thread(s){skipped_note(skipped)}")
    request = review.FixRequest(review.thread_vars(counted), top)
    report = work_run.run(
        run.ticket.ref, main_repo, replace(opts, fix=request, restart_from=top)
    )
    return FixResult(len(counted), skipped, report)
