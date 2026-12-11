"""Runner actions that need a forge: `open_pr` and `mark_pr_ready`.

The runner pushes; agents never do. Both actions push first, so the pull
request always shows the last commits. Both are safe to run again: an open
PR is reused, and a PR that is already ready stays as it is.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..core.errors import HiveError
from ..work.actions import ActionStepBase, MarkPrReady, OpenPr
from ..work.artifacts import Outcome
from ..work.ports import Forge

DEFAULT_TITLE = "{{ ticket.title }}"
DEFAULT_BODY = "Closes {{ ticket.url }}\n"

Render = Callable[[str], str]


def pr_context(forge: Forge | None, branch: str) -> dict | None:
    """The branch's open PR as template variables (the forge caches it);
    None with no forge, no PR, or when the forge fails."""
    try:
        pr = forge.find_pr(branch) if forge else None
    except HiveError:
        return None
    return {"url": pr.url, "number": pr.number, "head_sha": pr.head_sha} if pr else None


@dataclass(frozen=True)
class ActionResult:
    outcome: Outcome
    summary: str


def _open_pr(
    forge: Forge, step: OpenPr, worktree: Path, branch: str, base: str, render: Render
) -> ActionResult:
    forge.push(worktree, branch)
    pr = forge.find_pr(branch)
    if pr:
        return ActionResult(
            "pass",
            f"Pushed {branch}; pull request #{pr.number} is already open: {pr.url}",
        )
    title = render(step.title or DEFAULT_TITLE).strip()
    body = render(step.body or DEFAULT_BODY)
    pr = forge.open_pr(branch, base, title, body, step.draft)
    kind = "draft pull request" if pr.draft else "pull request"
    return ActionResult(
        "pass", f"Pushed {branch} and opened {kind} #{pr.number}: {pr.url}"
    )


def _mark_ready(forge: Forge, worktree: Path, branch: str) -> ActionResult:
    forge.push(worktree, branch)
    pr = forge.find_pr(branch)
    if pr is None:
        return ActionResult(
            "fail", f"There is no open pull request for {branch}; run open_pr first."
        )
    if not pr.draft:
        return ActionResult(
            "pass", f"Pull request #{pr.number} is already ready: {pr.url}"
        )
    forge.mark_ready(pr)
    return ActionResult("pass", f"Marked pull request #{pr.number} ready: {pr.url}")


def execute(
    forge: Forge | None,
    step: ActionStepBase,
    *,
    worktree: Path,
    branch: str,
    base: str,
    render: Render,
) -> ActionResult:
    """Run one action. Without a forge, record a skip, so a local run can
    end at a branch plus a report. A forge failure is an `error` (retried)."""
    if forge is None:
        return ActionResult(
            "pass",
            f"Skipped `{getattr(step, 'action', step.name)}`: no forge is configured.",
        )
    try:
        if isinstance(step, OpenPr):
            return _open_pr(forge, step, worktree, branch, base, render)
        if isinstance(step, MarkPrReady):
            return _mark_ready(forge, worktree, branch)
    except HiveError as exc:
        return ActionResult("error", f"`{step.name}` failed: {exc}")
    return ActionResult("error", f"no forge support for action step `{step.name}`")
