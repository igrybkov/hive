"""GitHub's review side for `hive work`: findings as pull request review
comments, review threads (GraphQL), and commit statuses, or check runs
with annotations when hive acts as a GitHub App (work_github_checks.py).

`GitHubReviewForge` is the GitHub forge plus the optional, capability-gated
methods of `ports.Forge` (work_reports and work_fix call them). Reviews are
always posted as COMMENT: hive never approves or requests changes. Thread
rules (whose thread is whose, what a newer round replaces) are in
work/review.py; this module only talks to GitHub. hive's own thread
comments are its account's: a User in token mode, the app's Bot (by id)
in app mode.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from ..work import comments, review
from ..work.artifacts import Finding
from ..work.ports import (
    ForgeCapabilities,
    Key,
    PullRequest,
    ReviewThread,
    ThreadComment,
)
from . import work_github, work_github_checks, work_github_states
from .work_github import Gh, GhError

MUTATIONS_PER_CALL = 50

_COMMENTS = """pageInfo { hasNextPage endCursor }
            nodes {
              id body createdAt isMinimized
              author {
                login __typename
                ... on User { databaseId }
                ... on Bot { databaseId }
              }
            }"""

_THREADS = (
    """query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id isResolved resolvedBy { login } isOutdated path line
          comments(first: 100) {
            """
    + _COMMENTS
    + """
          }
        }
      }
    }
  }
}"""
)

_MORE_COMMENTS = (
    """query($id: ID!, $after: String!) {
  node(id: $id) {
    ... on PullRequestReviewThread {
          comments(first: 100, after: $after) {
            """
    + _COMMENTS
    + """
          }
    }
  }
}"""
)


def _line_comment(key: Key, finding: Finding) -> dict[str, Any]:
    span = review.span(finding)
    assert span is not None  # placed on lines: it has them
    out: dict[str, Any] = {
        "path": finding.path,
        "body": review.finding_comment(key, finding),
        "line": span[1],
        "side": "RIGHT",
    }
    if span[0] < span[1]:
        out |= {"start_line": span[0], "start_side": "RIGHT"}
    return out


def _reply(thread: ReviewThread, body: str) -> str:
    return (
        "addPullRequestReviewThreadReply(input: "
        f"{{pullRequestReviewThreadId: {json.dumps(thread.id)}, "
        f"body: {json.dumps(body)}}}) {{ comment {{ id }} }}"
    )


def _resolve(thread: ReviewThread, field: str = "resolveReviewThread") -> str:
    tid = json.dumps(thread.id)
    return f"{field}(input: {{threadId: {tid}}}) {{ thread {{ id }} }}"


def _minimize(comment: ThreadComment) -> str:
    return (
        f"minimizeComment(input: {{subjectId: {json.dumps(comment.id)}, "
        "classifier: OUTDATED}) { minimizedComment { isMinimized } }"
    )


def _aliased(ops: Sequence[str]) -> str:
    """One mutation; a field's alias is its first letter and its number."""
    fields = [f"  {op[0]}{n}: {op}" for n, op in enumerate(ops)]
    return "mutation {\n" + "\n".join(fields) + "\n}"


class GitHubReviewForge(work_github.GitHubForge):
    """The GitHub forge with review comments, threads and commit statuses
    (check runs instead, as a GitHub App)."""

    capabilities = ForgeCapabilities(
        line_comments=True, thread_resolve=True, commit_statuses=True
    )

    def __init__(
        self,
        gh: Gh,
        repo: str,
        access: work_github_states.Access,
        remote: str = "origin",
    ):
        super().__init__(gh, repo, remote)
        if gh.app:  # only an app may create check runs
            self.capabilities = replace(type(self).capabilities, check_runs=True)
        # Who may write, per repo: a thread's people count by their access to
        # the repo that owns the PR, not the ticket's (they differ for an
        # issue from another repo).
        self._access = {access.repo: access}

    def _writers(self, repo: str) -> work_github_states.Access:
        if repo not in self._access:
            self._access[repo] = work_github_states.Access(self.gh, repo)
        return self._access[repo]

    def _repo(self, pr: PullRequest) -> str:
        return pr.repo or self.repo

    # -- reviews --------------------------------------------------------------

    def review_keys(self, pr: PullRequest) -> set[Key]:
        """The results hive posted a review for (its own, marked reviews)."""
        path = f"repos/{self._repo(pr)}/pulls/{pr.number}/reviews"
        me = self.gh.viewer_id()
        out = set()
        for item in self.gh.pages(path):
            if (item.get("user") or {}).get("id") != me:
                continue
            key = review.posted_key(item.get("body") or "", "review")
            if key:
                out.add(key)
        return out

    def _files(self, pr: PullRequest) -> dict[str, set[int] | None]:
        path = f"repos/{self._repo(pr)}/pulls/{pr.number}/files"
        return {
            f["filename"]: review.right_lines(f["patch"]) if f.get("patch") else None
            for f in self.gh.pages(path)
        }

    def post_review(
        self, pr: PullRequest, key: Key, findings: Sequence[Finding], title: str
    ) -> None:
        """File comments first (a 422 moves one into the body), then the
        review with its line comments; the marked review goes last, so it
        means "posted". A 422 on the review (GitHub refused a line it does
        not say which): each line comment alone, then the review without
        them, so the valid lines keep their threads. Findings that already
        have hive's comment (an earlier try stopped before its review) are
        not commented again."""
        done = self._commented(pr, key)
        todo = [f for f in findings if f.id not in done]
        placed = review.place(todo, self._files(pr))
        body = [f for f in placed.file if not self._comment_on(pr, key, f, True)]
        body = [*placed.body, *body]
        lines = [_line_comment(key, f) for f in placed.line]
        try:
            self._review(pr, key, title, body, lines)
        except GhError as exc:
            if exc.status != 422 or not lines:
                raise
            for finding in placed.line:
                if not self._one_line(pr, key, finding):
                    body.append(finding)
            self._review(pr, key, title, body, [])

    def _commented(self, pr: PullRequest, key: Key) -> set[str]:
        """Ids of this result's findings hive already has a comment for."""
        path = f"repos/{self._repo(pr)}/pulls/{pr.number}/comments"
        me = self.gh.viewer_id()
        out = set()
        for item in self.gh.pages(path):
            body = item.get("body") or ""
            if (item.get("user") or {}).get("id") != me:
                continue
            if review.posted_key(body, "finding") != key:
                continue
            data = (comments.read_marker(body) or ("", {}))[1]
            out.add(str((data or {}).get("id")))
        return out

    def pr_commits(self, pr: PullRequest) -> set[str]:
        """The PR's own commits (GitHub lists at most 250)."""
        path = f"repos/{self._repo(pr)}/pulls/{pr.number}/commits"
        return {str(c["sha"]) for c in self.gh.pages(path)}

    def _one_line(self, pr: PullRequest, key: Key, finding: Finding) -> bool:
        """One line comment; refused: on the file instead. False: neither."""
        return self._comment_on(pr, key, finding, False) or self._comment_on(
            pr, key, finding, True
        )

    def _comment_on(
        self, pr: PullRequest, key: Key, finding: Finding, file: bool
    ) -> bool:
        """One review comment on the file (`file`) or on its lines; False
        when GitHub refuses the place (422)."""
        data: dict[str, Any] = {"commit_id": pr.head_sha}
        if file:
            data |= {
                "body": review.finding_comment(key, finding),
                "path": finding.path,
                "subject_type": "file",
            }
        else:
            data |= _line_comment(key, finding)
        try:
            self.gh.api(
                "POST", f"repos/{self._repo(pr)}/pulls/{pr.number}/comments", data
            )
        except GhError as exc:
            if exc.status != 422:
                raise
            return False
        return True

    def _review(self, pr, key: Key, title: str, body, lines) -> None:
        data: dict[str, Any] = {
            "commit_id": pr.head_sha,
            "event": "COMMENT",
            "body": review.review_body(key, title, body),
        }
        if lines:
            data["comments"] = lines
        self.gh.api("POST", f"repos/{self._repo(pr)}/pulls/{pr.number}/reviews", data)

    # -- threads --------------------------------------------------------------

    def threads(self, pr: PullRequest) -> list[ReviewThread]:
        """Every review thread of the PR (100 per call). At most 100 comments
        of one are read, but all of a thread that may be a dismissal."""
        owner, name = self._repo(pr).split("/", 1)
        out: list[ReviewThread] = []
        after = None
        while True:
            extra = {"after": after} if after else {}
            data = self.gh.graphql(
                _THREADS, ints={"number": pr.number}, owner=owner, name=name, **extra
            )
            conn = data["data"]["repository"]["pullRequest"]["reviewThreads"]
            out += [self._thread(node, self._repo(pr)) for node in conn["nodes"]]
            page = conn.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                return out
            after = page["endCursor"]

    def _thread(self, node: dict[str, Any], repo: str) -> ReviewThread:
        found = tuple(self._comment(c, repo) for c in node["comments"]["nodes"])
        thread = ReviewThread(
            id=node["id"],
            path=node.get("path") or "",
            line=node.get("line"),
            resolved=bool(node.get("isResolved")),
            outdated=bool(node.get("isOutdated")),
            comments=found,
            resolved_by=str((node.get("resolvedBy") or {}).get("login") or ""),
        )
        if not thread.resolved or review.finding_of(thread) is None:
            return thread
        if found[0].minimized:  # hive retired it
            return thread
        # Maybe a dismissal: may the resolver write, and is hive's dismissed
        # reply on a later page?
        by = thread.resolved_by
        return replace(
            thread,
            comments=(*found, *self._more_comments(node, repo)),
            resolver_writes=bool(by) and self._writers(repo).writer(by),
        )

    def _more_comments(self, node: dict[str, Any], repo: str) -> list[ThreadComment]:
        """The thread's comments after its first page."""
        out: list[ThreadComment] = []
        page = node["comments"].get("pageInfo") or {}
        while page.get("hasNextPage"):
            data = self.gh.graphql(
                _MORE_COMMENTS, id=node["id"], after=page["endCursor"]
            )
            conn = data["data"]["node"]["comments"]
            out += [self._comment(c, repo) for c in conn["nodes"]]
            page = conn.get("pageInfo") or {}
        return out

    def _comment(self, node: dict[str, Any], repo: str) -> ThreadComment:
        author = node.get("author") or {}  # null: a deleted account
        login = str(author.get("login") or "")
        body = node.get("body") or ""
        kind = "Bot" if self.gh.app else "User"  # GraphQL drops a Bot's [bot]
        hive = (
            author.get("databaseId") == self.gh.viewer_id()
            and author.get("__typename") == kind
            and comments.read_marker(body) is not None
        )
        person = author.get("__typename") == "User" and bool(login) and not hive
        return ThreadComment(
            id=node["id"],
            author=login,
            body=body,
            created=node.get("createdAt") or "",
            hive=hive,
            writer=person and self._writers(repo).writer(login),
            minimized=bool(node.get("isMinimized")),
        )

    def retire(
        self,
        threads: Sequence[ReviewThread],
        replies: Mapping[str, str] | None = None,
    ) -> None:
        """Minimize hive's comments in these threads as outdated, then
        resolve them, each after its reply (`replies`: thread id -> body;
        it stays readable). 50 operations per call. The resolves have calls
        of their own: GraphQL runs a mutation's other fields when one fails,
        and a resolved thread hive did not minimize reads as a person's
        dismissal (review.forge_dismissals). So a failed minimize leaves the
        threads open, without a reply, for the next pass."""
        replies = replies or {}
        shown = [c for t in threads for c in t.comments if c.hive and not c.minimized]
        self._mutate([_minimize(c) for c in shown])
        ops = []
        for thread in threads:
            if thread.id in replies:
                ops.append(_reply(thread, replies[thread.id]))
            ops.append(_resolve(thread))
        self._mutate(ops)

    def dismiss_threads(self, threads: Sequence[ReviewThread], body: str) -> None:
        """Reply `body` on each thread, then resolve it. Nothing is
        minimized: a person's dismissal stays readable. A thread somebody
        resolved already is opened first, so that hive is its resolver."""
        ops = []
        for thread in threads:
            if thread.resolved:
                ops.append(_resolve(thread, "unresolveReviewThread"))
            ops += [_reply(thread, body), _resolve(thread)]
        self._mutate(ops)

    def unresolve(self, threads: Sequence[ReviewThread]) -> None:
        """Open these threads again."""
        self._mutate([_resolve(t, "unresolveReviewThread") for t in threads])

    def hide_dismissals(self, threads: Sequence[ReviewThread]) -> None:
        """Minimize hive's dismissed replies in these threads: if a bot
        resolves one later, they must not count. Only once the threads are
        open: in app mode a visible reply is the only sign of a dismissal,
        and undismiss needs it to try again."""
        old = [c for t in threads for c in t.comments if review.says_dismissed(c)]
        self._mutate([_minimize(c) for c in old if not c.minimized])

    def _mutate(self, ops: Sequence[str]) -> None:
        for start in range(0, len(ops), MUTATIONS_PER_CALL):
            self.gh.graphql(_aliased(ops[start : start + MUTATIONS_PER_CALL]))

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
        self.gh.api("POST", f"repos/{self.repo}/statuses/{sha}", data)

    # -- check runs (app mode) ----------------------------------------------

    def start_check(self, sha: str, name: str, url: str) -> int:
        return work_github_checks.start_check(self.gh, self.repo, sha, name, url)

    def post_check(
        self, sha: str, name: str, state: str, title: str, url: str,
        findings: Sequence[Finding], run_id: int | None = None,
    ) -> None:  # fmt: skip
        work_github_checks.post_check(
            self.gh, self.repo, sha, name, state, title, url, findings, run_id
        )
