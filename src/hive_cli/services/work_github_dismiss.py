"""Dismissals on the forge store: a resolved hive finding thread on the
branch's open pull request (the rule: work/review.py `forge_dismissals`).
A person with write access resolves the thread on GitHub, or a person runs
`hive work dismiss`, which replies with the reason and resolves it; `hive
work undismiss` opens it again. Findings get threads
only with `work.forge_reports.reviews`, so without it nothing here reads
or writes.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from pathlib import Path

from ..config import get_settings
from ..core.errors import HiveError
from ..git import worktree_paths
from ..work import review
from ..work.artifacts import Artifact, Dismissal
from ..work.ports import Key, PullRequest, ReviewThread
from . import (
    tickets,
    work_dismiss,
    work_github,
    work_github_app,
    work_github_reviews,
    work_github_states,
    work_sources,
)


class ForgeDismissals:
    """The open PR's dismissals. Its threads are read once per head commit,
    and again after this process changed one."""

    def __init__(
        self,
        forge: work_github_reviews.GitHubReviewForge,
        pr: Callable[[], PullRequest | None],
    ):
        self.forge = forge
        self.pr = pr
        self._cache: tuple[tuple[int, str], list[ReviewThread]] | None = None

    def _threads(self, pr: PullRequest) -> list[ReviewThread]:
        head = (pr.number, pr.head_sha)
        if self._cache is None or self._cache[0] != head:
            self._cache = (head, self.forge.threads(pr))
        return self._cache[1]

    def marks(self) -> set[Dismissal]:
        pr = self.pr()
        return review.forge_dismissals(self._threads(pr)) if pr else set()

    def _of(self, pr: PullRequest, key: Key, finding_id: str) -> list[ReviewThread]:
        return review.finding_threads(self._threads(pr), key, finding_id)

    def dismiss(self, key: Key, finding_id: str, reason: str) -> None:
        """Reply on the finding's threads and resolve them. HiveError: no
        open PR, or no thread of this finding. FileExistsError: dismissed
        already."""
        what = f"{finding_id} of {key[0]}"
        pr = self.pr()
        if pr is None:
            raise HiveError(
                f"{what} has no open pull request to dismiss it on",
                hint="hive dismisses forge findings by resolving their review thread",
            )
        found = self._of(pr, key, finding_id)
        if review.forge_dismissals(found):
            raise FileExistsError(what)
        # One a bot or a reader resolved is dismissed too: hive resolves it anew.
        # One hive retired (minimized) stays as it is.
        todo = [t for t in found if not t.comments[0].minimized]
        if not todo:
            raise HiveError(
                f"{what} has no review thread on #{pr.number}",
                hint="hive posts findings as threads with "
                "work.forge_reports.reviews; one placed in the review body has none",
            )
        self._cache = None  # even a failed write may have changed them
        self.forge.dismiss_threads(todo, review.dismissed_body(key, finding_id, reason))

    def undismiss(self, key: Key, finding_id: str) -> list[ReviewThread]:
        """Open the finding's dismissed threads again, and return them as
        they were. FileNotFoundError: none is."""
        pr = self.pr()
        found = self._of(pr, key, finding_id) if pr else []
        done = [t for t in found if review.forge_dismissals([t])]
        if not done:
            raise FileNotFoundError(f"{finding_id} of {key[0]}")
        self._cache = None
        self.forge.unresolve(done)
        return done


def for_branch(
    forge: work_github_reviews.GitHubReviewForge, branch: str
) -> ForgeDismissals | None:
    """A branch's dismissals; None without `work.forge_reports.reviews`."""
    if not get_settings().work.checked().forge_reports.reviews:
        return None
    return ForgeDismissals(forge, lambda: forge.find_pr(branch))


class ForgeDismissStore:
    """What `hive work dismiss|undismiss` needs of the forge store: the
    ticket's artifacts, the thread writes, and the worktree's mirror (None:
    no worktree here)."""

    def __init__(
        self,
        store: work_github.ForgeStore,
        dismissals: ForgeDismissals,
        mirror: Path | None,
    ):
        self.store = store
        self.dismissals = dismissals
        self.mirror = mirror

    def all(self) -> list[Artifact]:
        return self.store.all()

    def dismiss(self, key: Key, finding_id: str, text: str) -> None:
        """`text`: the dismissal record; its reason goes into the reply."""
        self.dismissals.dismiss(key, finding_id, json.loads(text)["reason"])
        if self.mirror is not None:
            with contextlib.suppress(FileExistsError):
                work_dismiss.put_local(self.mirror, key, finding_id, text)

    def undismiss(self, key: Key, finding_id: str, text: str) -> None:
        opened = self.dismissals.undismiss(key, finding_id)
        # GitHub first: a mirror that fails (a read-only folder) must not
        # leave the old dismissed reply showing on an open thread.
        failed = None
        try:
            self.dismissals.forge.hide_dismissals(opened)
        except work_github.GhError as exc:
            failed = exc
        if self.mirror is not None:
            with contextlib.suppress(FileNotFoundError):
                work_dismiss.delete_local(self.mirror, key, finding_id)
        if failed is not None:
            raise HiveError(
                f"{finding_id} of {key[0]} is open again, but hive could not "
                f"hide its old dismissed reply: {failed}",
                hint="hide that reply on GitHub: while it shows, a bot that "
                "resolves the thread dismisses the finding again",
            )


def open_store(ref: str, main_repo: Path) -> ForgeDismissStore:
    """A GitHub ticket's forge store, to change its dismissals. Needs no
    worktree."""
    if not get_settings().work.checked().forge_reports.reviews:
        raise HiveError(
            "hive work dismiss on the forge store needs work.forge_reports.reviews",
            hint="hive dismisses a finding by resolving its review thread on "
            "the pull request",
        )
    number = tickets.parse_ref(ref).number
    repo, origin = work_sources.github_repo(ref, main_repo)
    gh = work_github_app.gh(main_repo, repo, origin)
    title = work_github.GitHubTickets(gh, repo).get(str(number)).title
    branch = work_sources.ticket_branch(
        "github", f"gh:{repo}#{number}", str(number), title, main_repo
    )
    access = work_github_states.Access(gh, repo)
    forge = work_github_reviews.GitHubReviewForge(gh, origin or repo, access)
    found = ForgeDismissals(forge, lambda: forge.find_pr(branch))
    store = work_github.ForgeStore(
        gh, repo, number, lambda: forge.prs(branch), dismissals=found.marks
    )
    worktree = worktree_paths.compute_worktree_path(branch, main_repo)
    mirror = worktree / work_sources.MIRROR
    return ForgeDismissStore(store, found, mirror if mirror.is_dir() else None)
