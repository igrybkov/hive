"""Gitea's review side for `hive work`: findings as one pull request
review, review threads, version-aware retirement, and commit statuses.

`GiteaReviewForge` is the Gitea forge plus the optional, capability-gated
methods of `ports.Forge` (work_reports and work_fix call them). Reviews
are always COMMENT. Thread rules are in work/review.py; this module only
talks to Gitea.

- Posting: one `POST pulls/{n}/reviews` with the line comments
  (`new_position` is the new file's line number). Gitea has no file
  comments, so findings off the diff lines go in the review body. A 400
  or 422 (a line Gitea refuses) posts the review again with every finding
  in the body. A review and its comments are made in one call, so
  `review_keys` is enough to never post a result twice.
- Threads: Gitea has no "all review comments" list and no reply link.
  Every review is read, then each review's comments (N+1 calls), and
  comments are grouped as Gitea's UI groups a conversation: by path and
  signed line (`position`, `original_position`). The root comment's id is
  the thread id. The API has no outdated flag: `outdated` is always False.
- Retiring: Gitea 1.26+ resolves (`POST pulls/comments/{root}/resolve`,
  see the last point). Forgejo (up to 17) and older Gitea cannot, so
  hive posts one COMMENT review whose body carries a `hive:retired`
  marker naming the threads.
  A thread reads as resolved when a comment in it has a resolver, or a
  review by hive's account retired it and nobody commented in it since.
  Gitea 1.27's reply endpoint is not used: every server that has it can
  resolve too.
- Gitea groups comments on one line across reviews, so a newer round's
  finding on the same line joins the older conversation. hive splits a
  conversation into one thread per hive finding (`segments`): each round's
  finding is its own thread, and other people's replies stay with the
  thread they follow. Gitea resolves a whole conversation from its first
  comment, so on 1.26+ hive resolves a conversation's root only when no
  thread in it stays open; every other retired thread gets the marker.
  hive never sends a non-root id to `resolve`. Limitation: a finding that
  lands on a line whose conversation hive already resolved stays inside a
  conversation the web UI shows as resolved; hive's view (and `hive work
  fix`) sees it open.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from ..core.errors import HiveError
from ..work import comments, review
from ..work.artifacts import Finding
from ..work.ports import (
    ForgeApiError,
    ForgeCapabilities,
    Key,
    PullRequest,
    ReviewThread,
    ThreadComment,
)
from . import work_gitea, work_gitea_api, work_github_states
from .work_gitea_api import GiteaApi


def _line_comment(key: Key, finding: Finding) -> dict[str, Any]:
    span = review.span(finding)
    assert span is not None  # placed on lines: it has them
    return {
        "path": finding.path,
        "body": review.finding_comment(key, finding),
        "new_position": span[1],
    }


def _where(c: dict[str, Any]) -> tuple[str, int, int]:
    return (
        str(c.get("path") or ""),
        int(c.get("position") or 0),
        int(c.get("original_position") or 0),
    )


def conversations(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Review comments as Gitea's conversations: same path and signed line,
    oldest first; conversations in the order their roots were made."""
    groups: dict[tuple[str, int, int], list[dict[str, Any]]] = {}
    for c in sorted(items, key=lambda c: int(c["id"])):
        groups.setdefault(_where(c), []).append(c)
    return sorted(groups.values(), key=lambda g: int(g[0]["id"]))


def _finding_key(c: dict[str, Any], viewer: int) -> Key | None:
    """The result key of hive's own finding comment; None for others."""
    if (c.get("user") or {}).get("id") != viewer:
        return None
    return review.posted_key(c.get("body") or "", "finding")


def segments(group: list[dict[str, Any]], viewer: int) -> list[list[dict[str, Any]]]:
    """One conversation as hive's threads: a new thread starts at each
    finding of hive's whose result differs from the current thread root's.
    Everyone else's comments stay in the thread they follow."""
    out: list[list[dict[str, Any]]] = []
    root_key: Key | None = None
    for c in group:
        key = _finding_key(c, viewer)
        if not out or (key is not None and key != root_key):
            out.append([c])
            root_key = key
        else:
            out[-1].append(c)
    return out


def _listed(roots: list[tuple[PullRequest, str]], root: str) -> bool:
    return any(r == root for _, r in roots)


def _person_resolved(root: dict[str, Any], viewer: int) -> bool:
    """A person (not hive) resolved the conversation in the web UI: the UI
    resolves its first comment, and that covers every thread in it."""
    resolver = root.get("resolver") or {}
    return bool(resolver) and resolver.get("id") != viewer


def _when(text: str) -> datetime | None:
    """An API time; one without an offset is UTC."""
    try:
        when = datetime.fromisoformat(text)
    except TypeError, ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def retired_since(reviews: list[dict[str, Any]], viewer: int) -> dict[str, str]:
    """Root comment id -> when hive's newest won't-fix review retired it.
    Only reviews by hive's own account count."""
    out: dict[str, str] = {}
    for r in reviews:
        if (r.get("user") or {}).get("id") != viewer:
            continue
        at = str(r.get("submitted_at") or "")
        for tid in review.retired_ids(r.get("body") or ""):
            known = _when(out.get(tid, ""))
            if known is None or (_when(at) or known) > known:
                out[tid] = at
    return out


def is_resolved(group: list[dict[str, Any]], retired: Mapping[str, str]) -> bool:
    """A person resolved it in the UI (a resolver), or hive retired it and
    nobody commented in it since."""
    if any(c.get("resolver") for c in group):
        return True
    when = _when(retired.get(str(group[0]["id"]), ""))
    if when is None:
        return False
    for c in group:
        made = _when(str(c.get("created_at") or ""))
        if made is not None and made > when:
            return False
    return True


class GiteaReviewForge(work_gitea.GiteaForge):
    """The Gitea forge with review comments, threads and commit statuses."""

    capabilities = ForgeCapabilities(
        line_comments=True, thread_resolve=True, commit_statuses=True
    )

    def __init__(
        self,
        api: GiteaApi,
        repo: str,
        access: work_github_states.Access,
        remote: str = "origin",
    ):
        super().__init__(api, repo, remote)
        self.api: GiteaApi = api
        # A thread's people count by their access to the PR's repo.
        self._access = {access.repo: access}
        self._thread_pr: dict[str, PullRequest] = {}  # thread id -> its PR
        # thread id -> its conversation's root id; root id -> each of the
        # conversation's threads and whether it was resolved when read.
        self._conv: dict[str, str] = {}
        self._parts: dict[str, dict[str, bool]] = {}

    def _writers(self, repo: str) -> work_github_states.Access:
        if repo not in self._access:
            self._access[repo] = work_github_states.Access(
                self.api, repo, work_gitea.GITEA_WRITE
            )
        return self._access[repo]

    def _repo(self, pr: PullRequest) -> str:
        return pr.repo or self.repo

    def _reviews(self, pr: PullRequest) -> list[dict[str, Any]]:
        path = f"repos/{self._repo(pr)}/pulls/{pr.number}/reviews"
        return [r for r in self.api.pages(path) if r.get("state") != "PENDING"]

    # -- reviews --------------------------------------------------------------

    def review_keys(self, pr: PullRequest) -> set[Key]:
        """The results hive posted a review for (its own, marked reviews)."""
        me = self.api.viewer_id()
        out = set()
        for item in self._reviews(pr):
            if (item.get("user") or {}).get("id") != me:
                continue
            key = review.posted_key(item.get("body") or "", "review")
            if key:
                out.add(key)
        return out

    def post_review(
        self, pr: PullRequest, key: Key, findings: Sequence[Finding], title: str
    ) -> None:
        diff = self.api.text(f"repos/{self._repo(pr)}/pulls/{pr.number}.diff")
        placed = review.place(findings, review.diff_files(diff))
        body = [*placed.body, *placed.file]  # Gitea has no file comments
        lines = [_line_comment(key, f) for f in placed.line]
        try:
            self._review(pr, review.review_body(key, title, body), lines)
        except ForgeApiError as exc:
            if exc.status not in (400, 422) or not lines:
                raise
            everything = review.review_body(key, title, [*body, *placed.line])
            self._review(pr, everything, [])

    def _review(self, pr: PullRequest, body: str, lines: list[dict]) -> None:
        data: dict[str, Any] = {"event": "COMMENT", "body": body}
        if pr.head_sha:
            data["commit_id"] = pr.head_sha
        if lines:
            data["comments"] = lines
        self.api.api("POST", f"repos/{self._repo(pr)}/pulls/{pr.number}/reviews", data)

    def pr_commits(self, pr: PullRequest) -> set[str]:
        path = (
            f"repos/{self._repo(pr)}/pulls/{pr.number}/commits"
            "?verification=false&files=false"
        )
        return {str(c["sha"]) for c in self.api.pages(path)}

    # -- threads --------------------------------------------------------------

    def threads(self, pr: PullRequest) -> list[ReviewThread]:
        """Every thread of the PR: one call per review with comments."""
        repo = self._repo(pr)
        reviews = self._reviews(pr)
        me = self.api.viewer_id()
        retired = retired_since(reviews, me)
        found: list[dict[str, Any]] = []
        for r in reviews:
            if int(r.get("comments_count") or 0) > 0:
                path = f"repos/{repo}/pulls/{pr.number}/reviews/{r['id']}/comments"
                found += self.api.api("GET", path) or []
        out = []
        for group in conversations(found):
            whole = _person_resolved(group[0], me)
            root = str(group[0]["id"])
            self._parts[root] = {}
            for part in segments(group, me):
                thread = self._thread(part, repo, whole or is_resolved(part, retired))
                self._thread_pr[thread.id] = pr
                self._conv[thread.id] = root
                self._parts[root][thread.id] = thread.resolved
                out.append(thread)
        return out

    def _thread(
        self, group: list[dict[str, Any]], repo: str, resolved: bool
    ) -> ReviewThread:
        root = group[0]
        return ReviewThread(
            id=str(root["id"]),
            path=str(root.get("path") or ""),
            line=int(root.get("position") or 0) or None,
            resolved=resolved,
            outdated=False,  # the API has no such flag
            comments=tuple(self._comment(c, repo) for c in group),
        )

    def _comment(self, c: dict[str, Any], repo: str) -> ThreadComment:
        user = c.get("user") or {}  # null: a deleted account
        login = str(user.get("login") or "")
        body = c.get("body") or ""
        hive = (
            user.get("id") == self.api.viewer_id()
            and comments.read_marker(body) is not None
        )
        person = user.get("type") != "Bot" and bool(login) and not hive
        return ThreadComment(
            id=str(c["id"]),
            author=login,
            body=body,
            created=str(c.get("created_at") or ""),
            hive=hive,
            writer=person and self._writers(repo).writer(login),
        )

    def retire(
        self,
        threads: Sequence[ReviewThread],
        replies: Mapping[str, str] | None = None,
    ) -> None:
        """Retire them: one won't-fix review per PR names the threads that
        are marked, and on Gitea 1.26+ a conversation's root is resolved
        (one call each) when nothing in that conversation stays open.
        `replies` is ignored: the won't-fix review already says why."""
        if not threads:
            return
        native = work_gitea_api.can_resolve(self.api.version())
        roots, marked = self._retire_plan(threads) if native else ([], list(threads))
        # Resolve first: if a resolve fails, nothing is marked yet, so the
        # next pass still sees those threads open and tries again.
        for pr, root in roots:
            repo = self._repo(pr)
            self.api.api("POST", f"repos/{repo}/pulls/comments/{root}/resolve")
        by_pr: dict[int, tuple[PullRequest, list[ReviewThread]]] = {}
        for t in marked:
            pr = self._pr_of(t)
            by_pr.setdefault(pr.number, (pr, []))[1].append(t)
        for pr, found in by_pr.values():
            self._review(pr, review.retired_body(found), [])

    def _retire_plan(
        self, threads: Sequence[ReviewThread]
    ) -> tuple[list[tuple[PullRequest, str]], list[ReviewThread]]:
        """(conversation roots to resolve, threads to mark). Gitea resolves a
        whole conversation from its first comment, so a root is resolved
        only when every thread in it is resolved or retired now; a thread
        that is not its conversation's root is always marked."""
        going = {t.id for t in threads}
        roots: list[tuple[PullRequest, str]] = []
        marked: list[ReviewThread] = []
        for t in threads:
            root = self._conv.get(t.id, t.id)
            parts = self._parts.get(root, {t.id: False})
            done = all(ok or tid in going for tid, ok in parts.items())
            if t.id == root and done:
                roots.append((self._pr_of(t), root))
            else:
                marked.append(t)
            if t.id != root and done and root not in going and not _listed(roots, root):
                roots.append((self._pr_of(t), root))
        return roots, marked

    def _pr_of(self, thread: ReviewThread) -> PullRequest:
        pr = self._thread_pr.get(thread.id)
        if pr is None:
            raise HiveError(f"review thread {thread.id} was not read by this forge")
        return pr

    # -- statuses -------------------------------------------------------------

    def post_status(
        self, sha: str, context: str, state: str, description: str, url: str
    ) -> None:
        data = {
            "state": state,
            "context": context,
            "description": description,
            "target_url": url,
        }
        self.api.api("POST", f"repos/{self.repo}/statuses/{sha}", data)
