"""FakeGitHub's pull request reviews, review threads and commit statuses
(a mixin, so gh_fake.py stays readable). No network.

A PR's files come from `files[pr]` when a test seeds them, else from a real
`git diff` in the bare `origin` (set `origin`), as GitHub computes them. A
review line comment outside its file's diff lines, or a file comment on a
file not in the PR, gets HTTP 422 as on GitHub.

GraphQL: `reviewThreads` serves the threads built from posted review
comments plus the ones tests add (`thread()`); an aliased mutation applies
in document order each `addPullRequestReviewThreadReply` (as hive's account),
`resolveReviewThread`, `unresolveReviewThread` and `minimizeComment`, and
records ("GRAPHQL", "reply <id>"), ("GRAPHQL", "resolve <id>"),
("GRAPHQL", "unresolve <id>") and ("GRAPHQL", "minimize <id>").
`resolvedBy` is a User or null, as in GitHub's schema: null when a Bot
resolved. `resolvedBy` and `isMinimized` are served only when the query
asks for them. `resolve_as()` is someone clicking Resolve.
`minimizeComment` takes an issue or PR conversation comment's REST
`node_id` too; REST lists still show it, whole.
`fail_graphql` (an HTTP status) fails the next mutation. `fail_ops`
names mutation fields that fail; the other fields of the mutation still
run, as GraphQL does, and `gh` exits 1. A thread's comments come
`comment_page_size` at a time.
"""

from __future__ import annotations

import copy
import json
import re
import subprocess
from pathlib import Path

from hive_cli.core import proc

FIXTURES = Path(__file__).parent / "fixtures" / "github"
_FIELD = re.compile(
    r"^  (?P<alias>[a-z]\d+): (?P<op>\w+)\(input: \{(?P<args>.*)\}\) \{", re.MULTILINE
)
_THREAD_ID = re.compile(r'threadId: ("[^"]+")')
_SUBJECT = re.compile(r'subjectId: ("[^"]+"), classifier: OUTDATED')
_REPLY = re.compile(r'pullRequestReviewThreadId: ("[^"]+"), body: ("(?:[^"\\]|\\.)*")')
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _recorded(name: str):
    return json.loads((FIXTURES / name).read_text())


def _lines(patch: str | None) -> set[int]:
    out: set[int] = set()
    line = 0
    for text in (patch or "").splitlines():
        if m := _HUNK.match(text):
            line = int(m[1])
        elif text.startswith(("+", " ")) and line:
            out.add(line)
            line += 1
    return out


class Http(Exception):
    def __init__(self, status: int):
        self.status = status


class ReviewsMixin:
    def _init_reviews(self) -> None:
        self.files: dict[int, list[dict]] = {}  # PR -> seeded files
        self.origin: str | None = None  # bare repo: files and head sha
        self.threads: dict[int, list[dict]] = {}  # PR -> threads (GraphQL shape)
        self.statuses: list[dict] = []  # posted bodies, with sha and call index
        self.file_comments: list[dict] = []  # POST pulls/{n}/comments bodies
        self.review_posts: list[dict] = []  # POST pulls/{n}/reviews bodies
        # Check runs as stored: the create body, annotations appended by
        # each PATCH, the call index ("at") and the number of requests.
        self.check_runs: list[dict] = []
        self.reject_annotations: set[str] = set()  # paths GitHub refuses (422)
        self._node = 0
        self.fail_graphql: int | None = None
        self.fail_ops: set[str] = set()  # e.g. {"minimizeComment"}
        # (path, line) GitHub refuses though the diff shows it (a stale diff).
        self.reject_lines: set[tuple[str, int]] = set()

    # -- helpers for tests --------------------------------------------------

    def thread(self, pr: int, path: str, line, body: str, login: str = "alice"):
        """Someone starts a review thread; returns it (GraphQL shape)."""
        t = self._new_thread(pr, path, line)
        self.reply(t, body, login)
        return t

    def reply(self, thread: dict, body: str, login: str = "alice") -> dict:
        from gh_fake import USERS, now

        user = USERS[login]
        self._node += 1
        kind = "Bot" if user["type"] == "Bot" else "User"
        # GraphQL names a Bot without its `[bot]` suffix.
        name = login.removesuffix("[bot]") if kind == "Bot" else login
        comment = {
            "id": f"PRRC_{self._node}",
            "body": body,
            "createdAt": now(),
            "author": {"login": name, "__typename": kind, "databaseId": user["id"]},
            "isMinimized": False,
        }
        thread["comments"]["nodes"].append(comment)
        return comment

    def resolve_as(self, thread: dict, login: str) -> None:
        """Someone clicks Resolve on a thread."""
        from gh_fake import USERS

        user = USERS[login]["type"] == "User"
        thread["isResolved"] = True
        thread["resolvedBy"] = {"login": login} if user else None

    def unresolved(self) -> list[str]:
        return [p.split(" ", 1)[1] for m, p in self.calls if p.startswith("unresolve ")]

    def resolved(self) -> list[str]:
        return [p.split(" ", 1)[1] for m, p in self.calls if p.startswith("resolve ")]

    def replied(self) -> list[str]:
        return [p.split(" ", 1)[1] for m, p in self.calls if p.startswith("reply ")]

    def minimized(self) -> list[str]:
        return [p.split(" ", 1)[1] for m, p in self.calls if p.startswith("minimize ")]

    def all_threads(self, pr: int) -> list[dict]:
        return self.threads.get(pr, [])

    # -- REST ---------------------------------------------------------------

    def _new_thread(self, pr: int, path: str, line) -> dict:
        self._node += 1
        t = {
            "id": f"PRRT_{self._node}",
            "isResolved": False,
            "resolvedBy": None,
            "isOutdated": False,
            "path": path,
            "line": line,
            "comments": {"nodes": []},
        }
        self.threads.setdefault(pr, []).append(t)
        return t

    def _head(self, pull: dict) -> None:
        """The PR's head: what the bare origin holds for its branch now."""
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

    def pull_files(self, number: int) -> list[dict]:
        if number in self.files:
            return copy.deepcopy(self.files[number])
        pull = self._pull(number)
        if not self.origin:
            return []
        span = f"{pull['base']['ref']}...{pull['head']['ref']}"
        names = subprocess.run(
            ["git", "-C", self.origin, "diff", "--name-only", span],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        out = []
        for name in names:
            diff = subprocess.run(
                ["git", "-C", self.origin, "diff", span, "--", name],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            patch = diff[diff.index("@@") :].rstrip("\n") if "@@" in diff else None
            item = {"filename": name, "status": "modified"}
            if patch is not None:
                item["patch"] = patch
            out.append(item)
        return out

    def pull_commits(self, number: int) -> list[dict]:
        """The PR's commits: in origin, on its branch and not on its base."""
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
        return [{"sha": sha} for sha in out.stdout.split()]

    def review_comments(self, number: int) -> list[dict]:
        """GET pulls/{n}/comments: every thread comment, REST shaped."""
        from gh_fake import BY_ID

        return [
            {
                "id": c["id"],
                "body": c["body"],
                "user": dict(BY_ID[c["author"]["databaseId"]]),
            }
            for t in self.threads.get(number, [])
            for c in t["comments"]["nodes"]
        ]

    def _route_reviews(self, method: str, parts: list[str], body, path: str):
        match method, parts:
            case "GET", ["pulls", num, "files"]:
                return self.pull_files(int(num))
            case "GET", ["pulls", num, "commits"]:
                return self.pull_commits(int(num))
            case "GET", ["pulls", num, "comments"]:
                return self.review_comments(int(num))
            case "POST", ["pulls", num, "reviews"]:
                return self._post_review(int(num), body)
            case "POST", ["pulls", num, "comments"]:
                return self._post_file_comment(int(num), body)
            case "POST", ["statuses", sha]:
                return self._post_status(sha, body)
            case "POST", ["check-runs"]:
                return self._post_check_run(body)
            case "PATCH", ["check-runs", rid]:
                return self._patch_check_run(int(rid), body)
        raise AssertionError(f"FakeGitHub has no route for {method} {path}")

    def _check_line(self, files: dict[str, set[int] | None], c: dict) -> None:
        lines = files.get(c["path"])
        start = c.get("start_line", c["line"])
        if lines is None or not all(n in lines for n in range(start, c["line"] + 1)):
            raise Http(422)
        if "start_line" in c and c["start_line"] >= c["line"]:
            raise Http(422)
        if any(
            (c["path"], n) in self.reject_lines for n in range(start, c["line"] + 1)
        ):
            raise Http(422)

    def _post_review(self, number: int, body: dict) -> dict:
        from gh_fake import USERS, now

        assert body["event"] == "COMMENT", body
        files = {
            f["filename"]: _lines(f.get("patch")) if f.get("patch") else None
            for f in self.pull_files(number)
        }
        for c in body.get("comments", []):
            self._check_line(files, c)
        self.review_posts.append(copy.deepcopy(body))
        for c in body.get("comments", []):
            t = self._new_thread(number, c["path"], c["line"])
            self.reply(t, c["body"], self.me)
        r = _recorded("review_created.json")
        items = self.reviews.setdefault(number, [])
        r.update(
            id=8800000100 + len(items),
            body=body["body"],
            commit_id=body["commit_id"],
            submitted_at=now(),
        )
        r["user"] = dict(USERS[self.me])
        items.append(r)
        return r

    def _post_file_comment(self, number: int, body: dict) -> dict:
        """POST pulls/{n}/comments: on a file (`subject_type: file`) or on
        diff lines (`line`, `side`, maybe `start_line`)."""
        files = self.pull_files(number)
        if body.get("subject_type") == "file":
            if body["path"] not in {f["filename"] for f in files}:
                raise Http(422)
            line = None
        else:
            assert body["side"] == "RIGHT", body
            lines = {
                f["filename"]: _lines(f.get("patch")) if f.get("patch") else None
                for f in files
            }
            self._check_line(lines, body)
            line = body["line"]
        self.file_comments.append(copy.deepcopy(body))
        t = self._new_thread(number, body["path"], line)
        self.reply(t, body["body"], self.me)
        out = _recorded("review_comment_created.json")
        out.update(path=body["path"], body=body["body"], commit_id=body["commit_id"])
        return out

    def _post_status(self, sha: str, body: dict) -> dict:
        self.statuses.append({**body, "sha": sha, "at": len(self.calls) - 1})
        out = _recorded("status_created.json")
        out.update(body)
        return out

    def _annotations(self, output: dict) -> list[dict]:
        found = list(output.get("annotations") or [])
        assert len(found) <= 50, len(found)  # GitHub's limit per request
        if any(a["path"] in self.reject_annotations for a in found):
            raise Http(422)
        return found

    def _post_check_run(self, body: dict) -> dict:
        if self.app is None:  # only a GitHub App may create check runs
            raise Http(403)
        notes = self._annotations(body.get("output") or {})
        run = {**copy.deepcopy(body), "id": 4400000001 + len(self.check_runs)}
        run.update(annotations=notes, at=len(self.calls) - 1, requests=1)
        # How it was created, and the call index when it was completed.
        run["created_status"] = body["status"]
        run["done_at"] = run["at"] if body["status"] == "completed" else None
        self.check_runs.append(run)
        out = _recorded("check_run_created.json")
        out.update(id=run["id"], name=body["name"], head_sha=body["head_sha"])
        return out

    def _patch_check_run(self, rid: int, body: dict) -> dict:
        (run,) = [r for r in self.check_runs if r["id"] == rid]
        assert "head_sha" not in body, body  # a run's commit never changes
        run["annotations"] += self._annotations(body.get("output") or {})
        run["requests"] += 1
        for name in ("status", "conclusion", "details_url"):
            if name in body:
                run[name] = body[name]
        for name in ("title", "summary"):
            if name in (body.get("output") or {}):
                run["output"][name] = body["output"][name]
        if body.get("status") == "completed" and run["done_at"] is None:
            run["done_at"] = len(self.calls) - 1
        out = _recorded("check_run_created.json")
        out.update(id=rid, name=run["name"], head_sha=run["head_sha"])
        return out

    # -- GraphQL ------------------------------------------------------------

    def _graphql(self, argv):
        fields, ints = {}, {}
        for flag, pair in zip(argv[3::2], argv[4::2], strict=True):
            key, value = pair.split("=", 1)
            (ints if flag == "-F" else fields)[key] = value
        query = fields["query"]
        if self.fail_graphql and query.lstrip().startswith("mutation"):
            status, self.fail_graphql = self.fail_graphql, None
            return self._error(argv, status)
        if "markPullRequestReadyForReview" in query:
            out = self._ready(fields["id"])
        elif "reviewThreads" in query:
            out = self._thread_page(int(ints["number"]), fields.get("after"), query)
        elif "PullRequestReviewThread {" in query:
            out = self._comment_page(fields["id"], fields.get("after"))
        else:
            out = self._mutate(query)
        if out.get("errors"):
            err = f"gh: {out['errors'][0]['message']}"
            return proc.Result(tuple(argv), 1, json.dumps(out), err)
        return proc.Result(tuple(argv), 0, json.dumps(out), "")

    def _ready(self, node_id: str) -> dict:
        self.calls.append(("GRAPHQL", "markPullRequestReadyForReview"))
        for pull in self.pulls:
            if pull["node_id"] == node_id:
                pull["draft"] = False
        return _recorded("ready.json")

    page_size = 100
    comment_page_size = 100

    def _comments_from(self, thread: dict, start: int) -> dict:
        """One page of a thread's comments (GraphQL connection shape)."""
        every = thread["comments"]["nodes"]
        end = start + self.comment_page_size
        return {
            "pageInfo": {"hasNextPage": end < len(every), "endCursor": str(end)},
            "nodes": copy.deepcopy(every[start:end]),
        }

    def _comment_page(self, tid: str, after: str | None) -> dict:
        self.calls.append(("GRAPHQL", f"comments {tid}"))
        (thread,) = [t for ts in self.threads.values() for t in ts if t["id"] == tid]
        out = _recorded("graphql_thread_comments.json")
        out["data"]["node"]["comments"] = self._comments_from(thread, int(after or 0))
        return out

    def _thread_page(self, number: int, after: str | None, query: str) -> dict:
        self.calls.append(("GRAPHQL", "reviewThreads"))
        threads = self.threads.get(number, [])
        start = int(after) if after else 0
        chunk = threads[start : start + self.page_size]
        end = start + len(chunk)
        out = _recorded("graphql_review_threads.json")
        conn = out["data"]["repository"]["pullRequest"]["reviewThreads"]
        conn["pageInfo"] = {"hasNextPage": end < len(threads), "endCursor": str(end)}
        conn["nodes"] = copy.deepcopy(chunk)
        for t in conn["nodes"]:  # only what the query asks for
            t["comments"] = self._comments_from(t, 0)
            if "resolvedBy { login }" not in query:
                t.pop("resolvedBy", None)
            for c in t["comments"]["nodes"]:
                if "isMinimized" not in query:
                    c.pop("isMinimized", None)
        return out

    def _mutate(self, query: str) -> dict:
        assert query.lstrip().startswith("mutation"), query
        data = {}
        by_id = {t["id"]: t for ts in self.threads.values() for t in ts}
        comments = {c["id"]: c for t in by_id.values() for c in t["comments"]["nodes"]}
        issue_nodes = {c["node_id"]: c for cs in self.comments.values() for c in cs}
        failed = []
        for m in _FIELD.finditer(query):  # in document order, as GitHub does
            alias, op, args = m["alias"], m["op"], m["args"]
            if op in self.fail_ops:  # this field only: the others still run
                data[alias] = None
                failed.append(alias)
                continue
            if op == "addPullRequestReviewThreadReply":
                raw, body = _REPLY.fullmatch(args).groups()
                tid = json.loads(raw)
                self.calls.append(("GRAPHQL", f"reply {tid}"))
                made = self.reply(by_id[tid], json.loads(body), self.me)
                out = _recorded("graphql_thread_reply.json")["data"]["a0"]
                out["comment"]["id"] = made["id"]
                data[alias] = out
            elif op == "resolveReviewThread":
                tid = json.loads(_THREAD_ID.fullmatch(args)[1])
                self.calls.append(("GRAPHQL", f"resolve {tid}"))
                if not by_id[tid]["isResolved"]:  # the first resolver stays
                    self.resolve_as(by_id[tid], self.me)
                data[alias] = {"thread": {"id": tid, "isResolved": True}}
            elif op == "unresolveReviewThread":
                tid = json.loads(_THREAD_ID.fullmatch(args)[1])
                self.calls.append(("GRAPHQL", f"unresolve {tid}"))
                by_id[tid].update(isResolved=False, resolvedBy=None)
                out = _recorded("graphql_unresolve.json")["data"]["u0"]
                out["thread"]["id"] = tid
                data[alias] = out
            else:
                cid = json.loads(_SUBJECT.fullmatch(args)[1])
                self.calls.append(("GRAPHQL", f"minimize {cid}"))
                target = comments.get(cid) or issue_nodes[cid]
                target["isMinimized"] = True
                data[alias] = {"minimizedComment": {"isMinimized": True}}
        assert data, query
        if not failed:
            return {"data": data}
        (error,) = _recorded("graphql_partial_error.json")["errors"]
        return {"data": data, "errors": [{**error, "path": [a]} for a in failed]}
