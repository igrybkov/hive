"""FakeGitea's pull request side: reviews and their comments, the diff,
resolve, commits and commit statuses (a mixin, so gitea_fake.py stays
readable). No network.

A PR's head, diff and commits come from the bare `origin` (set `origin`),
as Gitea computes them. A review comment whose `new_position` is not on
its file's diff lines gets 422. Resolve answers 404 on Forgejo and on
Gitea before 1.26, as an unknown route would.

Review comments are stored per review. A thread is what Gitea's UI calls
a conversation: comments with the same (path, position,
original_position). Helpers: `add_thread` (someone's review with one line
comment) and `reply` (a new review with one comment on the same line).
"""

from __future__ import annotations

import copy
import re
import subprocess

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


class Http(Exception):
    def __init__(self, status: int):
        self.status = status


def _resolvable(version: str) -> bool:
    if "+gitea-" in version or "forgejo" in version.lower():
        return False
    m = re.match(r"(\d+)\.(\d+)", version)
    return bool(m) and (int(m[1]), int(m[2])) >= (1, 26)


def _right_lines(diff: str) -> dict[str, set[int]]:
    out: dict[str, set[int]] = {}
    path, line = None, 0
    for text in diff.splitlines():
        if text.startswith("+++ "):
            path = text[6:] if text.startswith("+++ b/") else None
            if path is not None:
                out.setdefault(path, set())
            line = 0
        elif m := _HUNK.match(text):
            line = int(m[1])
        elif path and line and text.startswith(("+", " ")):
            out[path].add(line)
            line += 1
    return out


class ReviewsMixin:
    def _init_reviews(self) -> None:
        self.origin: str | None = None
        self.reviews: dict[int, list[dict]] = {}  # PR -> reviews
        self.review_comments: dict[int, list[dict]] = {}  # review id -> comments
        self.review_posts: list[dict] = []  # POST pulls/{n}/reviews bodies
        self.statuses: list[dict] = []  # posted bodies, with sha and call index
        self.reject_reviews = 0  # answer the next N review posts with 422

    # -- helpers for tests ---------------------------------------------------

    def add_thread(self, pr: int, author: str, path: str, line: int, body: str):
        """Someone reviews a line; returns the root comment."""
        return self._review_with(pr, author, "", [(path, line, 0, body)])[1][0]

    def reply(self, pr: int, root: dict, author: str, body: str) -> dict:
        where = (root["path"], root["position"], root["original_position"])
        return self._review_with(pr, author, "", [(*where, body)])[1][0]

    def thread_comments(self, pr: int) -> list[dict]:
        return [
            c
            for r in self.reviews.get(pr, [])
            for c in self.review_comments.get(r["id"], [])
        ]

    def resolved(self) -> list[int]:
        return [int(p.split("/")[-2]) for m, p in self.calls if p.endswith("/resolve")]

    def diff(self, number: int) -> str:
        pull = self._pull(number)
        if not self.origin:
            return ""
        span = f"{pull['base']['ref']}...{pull['head']['ref']}"
        return subprocess.run(
            ["git", "-C", self.origin, "diff", span],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    # -- routes --------------------------------------------------------------

    def _route_reviews(self, method: str, parts: list[str], query, body, path):  # noqa: C901 - a router
        from gitea_fake import _paged

        match method, parts:
            case "GET", ["pulls", diff] if diff.endswith(".diff"):
                from hive_cli.services.work_gitea_api import HttpResponse

                text = self.diff(int(diff.removesuffix(".diff")))
                return HttpResponse(200, text.encode(), {})
            case "GET", ["pulls", num, "reviews"]:
                return _paged(copy.deepcopy(self.reviews.get(int(num), [])), query)
            case "POST", ["pulls", num, "reviews"]:
                return self._post_review(int(num), body)
            case "GET", ["pulls", num, "reviews", rid, "comments"]:
                return copy.deepcopy(self.review_comments.get(int(rid), []))
            case "POST", ["pulls", "comments", cid, "resolve"]:
                if not _resolvable(self.version):
                    raise Http(404)
                self._resolve(int(cid))
                return None
            case "GET", ["pulls", num, "commits"]:
                return _paged(self._commits(int(num)), query)
            case "POST", ["statuses", sha]:
                self.statuses.append({**body, "sha": sha, "at": len(self.calls) - 1})
                from gitea_fake import recorded

                out = recorded("status.json")
                out.update(status=body["state"], context=body["context"])
                return out
        raise AssertionError(f"FakeGitea has no route for {method} {path}")

    # -- state ---------------------------------------------------------------

    def _head(self, pull: dict) -> None:
        if not self.origin:
            return
        out = subprocess.run(
            [
                "git",
                "-C",
                self.origin,
                "rev-parse",
                f"refs/heads/{pull['head']['ref']}",
            ],
            capture_output=True,
            text=True,
        )
        if out.returncode == 0:
            pull["head"]["sha"] = out.stdout.strip()

    def _pull(self, number: int) -> dict:
        for pull in self.pulls:
            if pull["number"] == number:
                self._head(pull)
                return pull
        raise Http(404)

    def _commits(self, number: int) -> list[dict]:
        pull = self._pull(number)
        if not self.origin:
            return [{"sha": pull["head"]["sha"]}]
        span = f"{pull['base']['ref']}..{pull['head']['ref']}"
        out = subprocess.run(
            ["git", "-C", self.origin, "rev-list", "--reverse", span],
            capture_output=True,
            text=True,
            check=True,
        )
        return [{"sha": sha, "url": "", "commit": {}} for sha in out.stdout.split()]

    def _post_review(self, number: int, body: dict) -> dict:
        assert body["event"] == "COMMENT", body
        assert set(body) <= {"body", "comments", "commit_id", "event"}, body
        if self.reject_reviews:
            self.reject_reviews -= 1
            raise Http(422)
        lines = _right_lines(self.diff(number))
        found = []
        for c in body.get("comments") or []:
            assert set(c) <= {"path", "body", "new_position", "old_position"}, c
            if c.get("new_position") not in lines.get(c["path"], set()):
                raise Http(422)
            found.append((c["path"], c["new_position"], 0, c["body"]))
        self.review_posts.append(copy.deepcopy(body))
        review, _ = self._review_with(
            number, "hive", body.get("body") or "", found, body.get("commit_id")
        )
        return copy.deepcopy(review)

    def _review_with(self, pr: int, author: str, text: str, found, commit=None):
        from gitea_fake import USERS, recorded

        review = recorded("review.json")
        rid = self.next_id()
        review.update(id=rid, body=text, user=dict(USERS[author]),
                      commit_id=commit or "", comments_count=len(found),
                      submitted_at=self.now())  # fmt: skip
        self.reviews.setdefault(pr, []).append(review)
        out = []
        for path, pos, orig, body in found:
            c = recorded("review_comment.json")
            at = self.now()
            c.update(id=self.next_id(), body=body, user=dict(USERS[author]),
                     path=path, position=pos, original_position=orig,
                     pull_request_review_id=rid, commit_id=commit or "",
                     created_at=at, updated_at=at)  # fmt: skip
            out.append(c)
        self.review_comments[rid] = out
        return review, out

    def _resolve(self, cid: int) -> None:
        from gitea_fake import USERS

        for items in self.review_comments.values():
            for c in items:
                if c["id"] == cid:
                    c["resolver"] = dict(USERS["hive"])
                    return
        raise Http(404)
