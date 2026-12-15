"""Items for the worktree/branch picker: one cheap first paint, refined later.

`first_paint` costs exactly one spawn (`git worktree list --porcelain`): the
main repo, its worktrees, and nothing else. `PickerItems` keeps the sections
the picker shows; the refiners in ./worktrees.py fill in git summaries
(dirty/ahead/behind), the branch list, GitHub issues and `hive work` runs
(badges and local tickets), and call `compose()` to hand the picker a full
list each time. Issues and tickets are filtered against every branch known
at compose time, and badges are keyed by ticket ref, so whichever refiner
finishes last still produces a consistent list.

The `ACTION_*` sentinels live here (not in worktrees.py) so this module has
no dependency on worktrees.py, keeping the dependency one-directional.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ...git import GitHubIssue, GitSummary, WorktreeInfo, list_worktrees
from ..flows import worktrees as flows
from .fuzzy import FuzzyItem

if TYPE_CHECKING:  # the first paint imports nothing more
    from ...services.work_runs import PickerRuns, RunBadge, TicketEntry

# Special sentinels for actions that need to run outside the fuzzy finder
ACTION_NEW_BRANCH = "__new_branch__"
ACTION_DELETE_PREFIX = "__delete__:"
ACTION_OPEN_IN_EDITOR_PREFIX = "__open_in_editor__:"
ACTION_ISSUE_PREFIX = "__issue__:"
ACTION_CHANGE_AGENT = "__change_agent__"
ACTION_TOGGLE_SKIP_PERMISSIONS = "__toggle_skip_permissions__"
ACTION_CHANGE_WORKDIR = "__change_workdir__"
ACTION_CHANGE_PROFILE = "__change_profile__"
ACTION_TICKET_PREFIX = "__ticket__:"
ACTION_WORK_PREFIX = "__work__:"
# Items that name no branch: ^D and ^O ignore them.
SENTINEL_PREFIXES = (ACTION_ISSUE_PREFIX, ACTION_TICKET_PREFIX)
TICKET_EMOJI = "🎫"

_MARKS = {
    "running": "▶",
    "in-chat": "✎ chat",
    "needs-input": "? needs-input",
    "needs-human": "needs-human",
    "failed": "✗ failed",
    "pr-ready": "PR ready",
}


def badge_text(badge: RunBadge | None) -> str:
    """`<workflow>: <state>/<step> <marker>`, empty parts dropped."""
    if badge is None:
        return ""
    where = "/".join(p for p in (badge.state, badge.step) if p)
    head = ": ".join(p for p in (badge.workflow, where) if p)
    return " ".join(p for p in (head, _MARKS.get(badge.marker, "")) if p)


def _cut(title: str) -> str:
    return title[:50] + "..." if len(title) > 50 else title


def _issue_fuzzy_item(
    issue: GitHubIssue, existing_branches: set[str], badge: RunBadge | None = None
) -> FuzzyItem | None:
    """FuzzyItem for a GitHub issue, or None when a branch for it already exists."""
    issue_prefix = f"gh-{issue.number}-"
    has_existing_branch = any(
        b.startswith(issue_prefix) or b == f"gh-issue-{issue.number}"
        for b in existing_branches
    )
    if has_existing_branch:
        return None
    value = f"{ACTION_ISSUE_PREFIX}{issue.number}:{issue.title}"
    return FuzzyItem(
        text=f"{flows.ISSUE_EMOJI} #{issue.number}: {_cut(issue.title)}",
        value=value,
        meta=badge_text(badge),
        style="cyan",
    )


def _ticket_item(entry: TicketEntry, badge: RunBadge | None) -> FuzzyItem:
    """A local ticket with no branch yet: Enter creates its ticket branch."""
    return FuzzyItem(
        text=f"{TICKET_EMOJI} {entry.ref}: {_cut(entry.title)}",
        value=f"{ACTION_TICKET_PREFIX}{entry.ref}",
        meta=badge_text(badge),
        style="cyan",
    )


def _is_initial_selection(wt: WorktreeInfo, select_branch: str | None) -> bool:
    """Whether `wt` is the one to pre-select in the picker."""
    if wt.is_main:
        return select_branch in ("main", "1")
    return wt.branch == select_branch


def _main_item(wt: WorktreeInfo, current_main_branch: str | None) -> FuzzyItem:
    if current_main_branch and current_main_branch not in ("main", "master"):
        meta = f"[repo @ {current_main_branch}]"
    else:
        meta = "[repo]"
    return FuzzyItem(text="main", value=wt.branch, meta=meta, style="bold green")


def _worktree_item(
    wt: WorktreeInfo,
    current_worktree_branch: str | None,
    summary: GitSummary | None,
    badge: RunBadge | None = None,
) -> FuzzyItem:
    """One non-main worktree; dirty/ahead/behind appear once a summary exists."""
    meta_parts: list[str] = []
    if wt.branch == current_worktree_branch:
        meta_parts.append("← current")
    is_dirty = summary.dirty if summary else False
    if is_dirty:
        meta_parts.append("(dirty)")
    if summary and summary.ahead:
        meta_parts.append(f"+{summary.ahead}")
    if summary and summary.behind:
        meta_parts.append(f"-{summary.behind}")
    if text := badge_text(badge):
        meta_parts.append(text)
    style = "yellow" if is_dirty else "green"
    return FuzzyItem(
        text=wt.branch, value=wt.branch, meta=" ".join(meta_parts), style=style
    )


@dataclass
class PickerItems:
    """The picker's item sections. Refiners replace a section and `compose()`."""

    worktrees: list[WorktreeInfo]
    current_worktree_branch: str | None
    select_branch: str | None
    summaries: dict[Path, GitSummary] = field(default_factory=dict)
    branches: list[str] = field(default_factory=list)
    issues: list[GitHubIssue] = field(default_factory=list)
    runs: PickerRuns | None = None  # `hive work` badges and local tickets

    @property
    def current_main_branch(self) -> str | None:
        main = next((wt for wt in self.worktrees if wt.is_main), None)
        return (main.head or None) if main else None

    def _worktree_section(
        self, runs: PickerRuns | None
    ) -> tuple[list[FuzzyItem], set[str], int]:
        items: list[FuzzyItem] = []
        excluded: set[str] = set()
        initial = 0
        for wt in self.worktrees:
            excluded.add(wt.branch)
            if wt.is_main:
                item = _main_item(wt, self.current_main_branch)
                # The main repo's checked-out branch can't get a worktree either.
                if self.current_main_branch not in (None, "main", "master"):
                    excluded.add(str(self.current_main_branch))
            else:
                badge = runs.badge(runs.ref_of(wt.branch)) if runs else None
                item = _worktree_item(
                    wt, self.current_worktree_branch, self.summaries.get(wt.path), badge
                )
            if _is_initial_selection(wt, self.select_branch):
                initial = len(items)
            items.append(item)
        return items, excluded, initial

    def _branch_section(
        self, items: list[FuzzyItem], excluded: set[str], initial: int
    ) -> int:
        for branch in self.branches:
            if branch in excluded:
                continue
            if branch == self.select_branch:
                initial = len(items)
            items.append(FuzzyItem(text=branch, value=branch, meta="", style="dim"))
        return initial

    def _issue_section(
        self, existing: set[str], runs: PickerRuns | None
    ) -> list[FuzzyItem]:
        origin = runs.origin if runs else None
        out = []
        for issue in self.issues:
            badge = (
                runs.badge(f"gh:{origin}#{issue.number}") if runs and origin else None
            )
            if item := _issue_fuzzy_item(issue, existing, badge):
                out.append(item)
        return out

    @staticmethod
    def _ticket_section(existing: set[str], runs: PickerRuns | None) -> list[FuzzyItem]:
        """Local tickets with no branch yet (one shows as its branch's item)."""
        if runs is None:
            return []
        return [
            _ticket_item(entry, runs.badge(entry.ref))
            for entry in runs.tickets
            if not any(b.startswith(entry.prefix) for b in existing)
        ]

    def compose(self) -> tuple[list[FuzzyItem], int]:
        """Full item list (worktrees, plain branches, issues, local tickets)
        and the initial index."""
        runs = self.runs  # read once: a refiner thread may set it meanwhile
        items, excluded, initial = self._worktree_section(runs)
        initial = self._branch_section(items, excluded, initial)
        existing = excluded | set(self.branches)
        items += self._issue_section(existing, runs)
        items += self._ticket_section(existing, runs)
        return items, initial


def first_paint(
    main_repo: Path,
    current_worktree_branch: str | None = None,
    preselect_branch: str | None = None,
) -> tuple[PickerItems, list[FuzzyItem], int]:
    """Items the picker can show at once: one `git worktree list` spawn.

    Returns the sections (for the refiners to fill in), the items and the
    initial selection index.
    """
    sections = PickerItems(
        worktrees=list_worktrees(main_repo),
        current_worktree_branch=current_worktree_branch,
        select_branch=preselect_branch or current_worktree_branch,
    )
    items, initial = sections.compose()
    return sections, items, initial
