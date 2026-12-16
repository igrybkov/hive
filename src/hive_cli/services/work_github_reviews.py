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

_THREADS = """query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id isResolved isOutdated path line
          comments(first: 100) {
            nodes {
              id body createdAt
              author {
                login __typename
                ... on User { databaseId }
                ... on Bot { databaseId }
              }
            }
          }
        }
      }
    }
  }
}"""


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


def _mutation(threads: Sequence[ReviewThread], replies: Mapping[str, str]) -> list[str]:
    """The reply, resolve and minimize operations, one aliased field each.
    Fields run in order, so a thread's reply lands before it is resolved;
    the reply is not minimized (it is not in the thread as read)."""
    ops = []
    for thread in threads:
        tid = json.dumps(thread.id)
        if thread.id in replies:
            body = json.dumps(replies[thread.id])
            ops.append(
                "addPullRequestReviewThreadReply(input: "
                f"{{pullRequestReviewThreadId: {tid}, body: {body}}}) "
                "{ comment { id } }"
            )
        ops.append(
            f"resolveReviewThread(input: {{threadId: {tid}}}) {{ thread {{ id }} }}"
        )
        for c in thread.comments:
            if c.hive:
                cid = json.dumps(c.id)
                ops.append(
                    f"minimizeComment(input: {{subjectId: {cid}, "
                    "classifier: OUTDATED}) { minimizedComment { isMinimized } }"
                )
    return ops


def _aliased(ops: Sequence[str]) -> str:
    fields = []
    for n, op in enumerate(ops):
        alias = "a" if op.startswith("add") else "r" if op[0] == "r" else "m"
        fields.append(f"  {alias}{n}: {op}")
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
        """Every review thread of the PR (100 per call; at most 100 comments
        of one thread are read)."""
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
        return ReviewThread(
            id=node["id"],
            path=node.get("path") or "",
            line=node.get("line"),
            resolved=bool(node.get("isResolved")),
            outdated=bool(node.get("isOutdated")),
            comments=found,
        )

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
        )

    def retire(
        self,
        threads: Sequence[ReviewThread],
        replies: Mapping[str, str] | None = None,
    ) -> None:
        """Resolve these threads and minimize hive's comments in them as
        outdated: one mutation per 50 operations. `replies` (thread id ->
        body) are posted first, in the same mutation."""
        ops = _mutation(threads, replies or {})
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
