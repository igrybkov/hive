"""A fake GitHub behind `gh api`, for `hive work` forge tests. No network.

It stands in for core.proc.run, but only for `gh` argv; git and everything
else runs for real. Responses start from recorded REST shapes in
fixtures/github/ and keep state (comments, labels, pull requests), so a
whole run can read back what it wrote.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from hive_cli.core import proc

FIXTURES = Path(__file__).parent / "fixtures" / "github"


def recorded(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


class FakeGitHub:
    def __init__(self, repo: str = "acme/widgets"):
        self.repo = repo
        issue = recorded("issue.json")
        self.issues: dict[int, dict] = {issue["number"]: issue}
        self.comments: dict[int, list[dict]] = {}  # issue/PR number -> comments
        self.pulls: list[dict] = []
        self.repo_labels: set[str] = {"bug"}
        self.calls: list[tuple[str, str]] = []  # (method, path)
        self.fail_next: dict[tuple[str, str], int] = {}  # (method, path) -> HTTP
        self.mangle = lambda body: body  # how "GitHub" stores a new comment
        self.hide_comments = False  # a comment list that lags behind
        self._id = 2500000000

    # -- helpers for tests -------------------------------------------------

    def count(self, method: str, pattern: str) -> int:
        return sum(1 for m, p in self.calls if m == method and re.search(pattern, p))

    def bodies(self, number: int) -> list[str]:
        return [c["body"] for c in self.comments.get(number, [])]

    def labels(self, number: int) -> list[str]:
        return [label["name"] for label in self.issues[number]["labels"]]

    # -- the proc.run stand-in -------------------------------------------

    def __call__(self, argv, real_run, **kwargs):
        argv = [str(a) for a in argv]
        if argv[0] != "gh":
            return real_run(argv, **kwargs)
        assert argv[1] == "api", argv
        if argv[2] == "graphql":
            return self._graphql(argv)
        method, path = argv[3], argv[4]
        self.calls.append((method, path))
        status = self.fail_next.pop((method, path), None)
        if status:
            return self._error(argv, status)
        body = json.loads(kwargs["input"]) if kwargs.get("input") else None
        try:
            out = self._route(method, path, body)
        except _Http as exc:
            return self._error(argv, exc.status)
        if "--slurp" in argv:
            out = [out]
        text = "" if out is None else json.dumps(out)
        return proc.Result(tuple(argv), 0, text, "")

    def _error(self, argv, status: int):
        text = {404: "Not Found", 422: "Validation Failed"}.get(status, "Error")
        return proc.Result(tuple(argv), 1, "", f"gh: {text} (HTTP {status})")

    def _new_comment(self, number: int, body: str, user: dict | None = None) -> dict:
        """A new comment; by hive's own account unless `user` says otherwise."""
        self._id += 1
        c = recorded("comment.json")
        if user is not None:
            c["user"] = user
        c.update(
            id=self._id,
            body=self.mangle(body),
            html_url=f"https://github.com/{self.repo}/issues/{number}"
            f"#issuecomment-{self._id}",
        )
        self.comments.setdefault(number, []).append(c)
        return c

    def _comment(self, cid: int) -> tuple[list[dict], dict]:
        for items in self.comments.values():
            for c in items:
                if c["id"] == cid:
                    return items, c
        raise _Http(404)

    def _route(self, method: str, path: str, body):  # noqa: C901 - a router
        url = urlsplit(path)
        query = parse_qs(url.query)
        if (method, url.path) == ("GET", "user"):
            return dict(recorded("comment.json")["user"])  # who gh runs as
        parts = url.path.split("/")[3:]  # after repos/owner/name
        match method, parts:
            case "GET", ["issues"]:
                return [copy.deepcopy(i) for i in self.issues.values()]
            case "GET", ["issues", "comments", cid]:
                return self._comment(int(cid))[1]
            case "PATCH", ["issues", "comments", cid]:
                comment = self._comment(int(cid))[1]
                comment["body"] = body["body"]
                return comment
            case "DELETE", ["issues", "comments", cid]:
                items, comment = self._comment(int(cid))
                items.remove(comment)
                return None
            case "GET", ["issues", num]:
                if int(num) not in self.issues:
                    raise _Http(404)
                return copy.deepcopy(self.issues[int(num)])
            case "GET", ["issues", num, "comments"]:
                if self.hide_comments:
                    return []
                return copy.deepcopy(self.comments.get(int(num), []))
            case "POST", ["issues", num, "comments"]:
                return self._new_comment(int(num), body["body"])
            case "POST", ["issues", num, "labels"]:
                return self._add_labels(int(num), body["labels"])
            case "DELETE", ["issues", num, "labels", name]:
                issue = self.issues[int(num)]
                issue["labels"] = [
                    x for x in issue["labels"] if x["name"] != unquote(name)
                ]
                return issue["labels"]
            case "POST", ["labels"]:
                if body["name"] in self.repo_labels:
                    raise _Http(422)
                self.repo_labels.add(body["name"])
                return {"name": body["name"]}
            case "GET", ["pulls"]:
                head = query.get("head", [""])[0].partition(":")[2]
                state = query.get("state", ["open"])[0]
                return [
                    p
                    for p in self.pulls
                    if p["head"]["ref"] == head and state in ("all", p["state"])
                ]
            case "POST", ["pulls"]:
                return self._open_pull(body)
        raise AssertionError(f"FakeGitHub has no route for {method} {path}")

    def _add_labels(self, number: int, names: list[str]):
        for name in names:
            if name not in self.repo_labels:
                raise _Http(422)
            issue = self.issues[number]
            if name not in [x["name"] for x in issue["labels"]]:
                issue["labels"].append({"name": name})
        return self.issues[number]["labels"]

    def _open_pull(self, body: dict) -> dict:
        pull = recorded("pull.json")
        number = 12 + len(self.pulls)
        pull.update(
            number=number,
            html_url=f"https://github.com/{self.repo}/pull/{number}",
            node_id=f"PR_node_{number}",
            title=body["title"],
            body=body["body"],
            draft=body["draft"],
        )
        pull["head"]["ref"] = body["head"]
        pull["base"]["ref"] = body["base"]
        self.pulls.append(pull)
        return pull

    def _graphql(self, argv):
        fields = dict(a.split("=", 1) for a in argv[argv.index("-f") :][1::2])
        assert "markPullRequestReadyForReview" in fields["query"]
        self.calls.append(("GRAPHQL", "markPullRequestReadyForReview"))
        for pull in self.pulls:
            if pull["node_id"] == fields["id"]:
                pull["draft"] = False
        return proc.Result(tuple(argv), 0, json.dumps(recorded("ready.json")), "")


class _Http(Exception):
    def __init__(self, status: int):
        self.status = status


def install(monkeypatch, repo: str = "acme/widgets") -> FakeGitHub:
    real_run = proc.run
    fake = FakeGitHub(repo)
    monkeypatch.setattr(
        "hive_cli.core.proc.run", lambda argv, **kw: fake(argv, real_run, **kw)
    )
    return fake
