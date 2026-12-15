"""A fake Gitea (or Forgejo) server behind GiteaApi's transport, for
`hive work` tests. No network.

It replaces `work_gitea_api.default_transport`; git runs for real.
Responses start from the hand-built shapes in fixtures/gitea/ (see the
README there: no live server was available, so the shapes come from the
gitea.com swagger and codeberg's /version) and keep state (issues,
comments, labels, pull requests, reviews), so a whole run can read back
what it wrote. Reviews, threads, the diff and statuses: gitea_fake_reviews.

Paging follows Gitea: `page` and `limit` on list endpoints, except issue
comments, which ignore them (GiteaApi.pages stops on the repeat).
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from gitea_fake_reviews import Http, ReviewsMixin

from hive_cli.services import work_gitea_api
from hive_cli.services.work_gitea_api import HttpRequest, HttpResponse

FIXTURES = Path(__file__).parent / "fixtures" / "gitea"
BASE = "https://g.test"


def recorded(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


# The two servers' own /version replies (tests/fixtures/*/version.json).
GITEA = recorded("version.json")["version"]
FORGEJO = json.loads((FIXTURES.parent / "forgejo" / "version.json").read_text())[
    "version"
]


# hive is the account the token belongs to.
USERS = {
    "hive": {"id": 1, "login": "hive", "type": "User"},
    "alice": {"id": 2, "login": "alice", "type": "User"},
    "bob": {"id": 3, "login": "bob", "type": "User"},
    "owner": {"id": 4, "login": "owner", "type": "User"},
    "ci-bot": {"id": 5, "login": "ci-bot", "type": "Bot"},
}


class FakeGitea(ReviewsMixin):
    def __init__(self, version: str = GITEA, repo: str = "acme/widgets"):
        self.repo = repo
        self.version = version
        self._init_reviews()
        issue = recorded("issue.json")
        self.issues: dict[int, dict] = {7: issue}
        self.comments: dict[int, list[dict]] = {}  # issue/PR number -> comments
        bug = recorded("label.json")
        self.repo_labels: list[dict] = [bug]
        self.pulls: list[dict] = []
        self.calls: list[tuple[str, str]] = []  # (method, path without query)
        self.queries: list[dict[str, list[str]]] = []  # each call's query
        self.bodies_sent: list[tuple[str, str, object]] = []  # writes
        self.fail_next: dict[tuple[str, str], int] = {}  # (method, path) -> HTTP
        self.permissions = {"hive": "admin", "alice": "write", "bob": "read",
                            "owner": "owner"}  # fmt: skip
        self._id = 500
        self._tick = 0

    # -- helpers for tests ---------------------------------------------------

    def now(self) -> str:
        """A strictly increasing time, one second per call."""
        self._tick += 1
        return f"2026-12-14T10:{self._tick // 60:02d}:{self._tick % 60:02d}Z"

    def next_id(self) -> int:
        self._id += 1
        return self._id

    def writes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p in self.calls if m != "GET"]

    def count(self, method: str, pattern: str) -> int:
        return sum(1 for m, p in self.calls if m == method and re.search(pattern, p))

    def labels(self, number: int) -> list[str]:
        return [x["name"] for x in self.issues[number]["labels"]]

    def add_label(self, number: int, name: str) -> None:
        """Someone puts a label on an issue (made in the repo if new)."""
        label = self._repo_label(name) or self._new_label(name, "00aabb")
        self.issues[number]["labels"].append(copy.deepcopy(label))

    def comment(self, number: int, body: str, login: str = "alice") -> dict:
        return self._new_comment(number, body, USERS[login])

    def bodies(self, number: int) -> list[str]:
        return [c["body"] for c in self.comments.get(number, [])]

    # -- the transport -------------------------------------------------------

    def __call__(self, req: HttpRequest, timeout: float) -> HttpResponse:
        assert req.url.startswith(f"{BASE}/api/v1/"), req.url
        assert req.headers["Authorization"].startswith("token ")
        url = urlsplit(req.url.removeprefix(f"{BASE}/api/v1/"))
        query = parse_qs(url.query)
        self.calls.append((req.method, url.path))
        self.queries.append(query)
        body = json.loads(req.body) if req.body else None
        if req.method != "GET":
            self.bodies_sent.append((req.method, url.path, body))
        status = self.fail_next.pop((req.method, url.path), None)
        if status:
            return _error(status)
        try:
            out = self._route(req.method, url.path, query, body)
        except Http as exc:
            return _error(exc.status)
        if isinstance(out, HttpResponse):
            return out
        if out is None:
            return HttpResponse(204, b"", {})
        return HttpResponse(200, json.dumps(out).encode(), {})

    def _route(self, method: str, path: str, query: dict, body):
        if (method, path) == ("GET", "user"):
            return dict(recorded("user.json"))
        if (method, path) == ("GET", "version"):
            return {"version": self.version}
        prefix = f"repos/{self.repo}/"
        if not path.startswith(prefix):
            other = path.split("/")
            if other[0] == "repos" and other[3:4] == ["collaborators"]:
                return self._permission(unquote(other[4]))
            raise Http(404)
        parts = path.removeprefix(prefix).split("/")
        out = self._route_issues(method, parts, query, body)
        if out is not _NO_ROUTE:
            return out
        return self._route_reviews(method, parts, query, body, path)

    def _route_issues(self, method: str, parts: list[str], query: dict, body):  # noqa: C901 - a router
        match method, parts:
            case "GET", ["issues"]:
                state = query.get("state", ["open"])[0]
                found = [
                    copy.deepcopy(i)
                    for i in self.issues.values()
                    if state in ("all", i["state"])
                ]
                return _paged(found, query)
            case "GET", ["issues", "comments", cid]:
                return copy.deepcopy(self._comment(int(cid))[1])
            case "PATCH", ["issues", "comments", cid]:
                comment = self._comment(int(cid))[1]
                comment["body"] = body["body"]
                comment["updated_at"] = self.now()
                return copy.deepcopy(comment)
            case "DELETE", ["issues", "comments", cid]:
                items, comment = self._comment(int(cid))
                items.remove(comment)
                return None
            case "GET", ["issues", num]:
                if int(num) not in self.issues:
                    raise Http(404)
                return copy.deepcopy(self.issues[int(num)])
            case "GET", ["issues", num, "comments"]:  # no paging in Gitea
                return copy.deepcopy(self.comments.get(int(num), []))
            case "POST", ["issues", num, "comments"]:
                return copy.deepcopy(
                    self._new_comment(int(num), body["body"], USERS["hive"])
                )
            case "POST", ["issues", num, "labels"]:
                return self._add_labels(int(num), body["labels"])
            case "DELETE", ["issues", num, "labels", lid]:
                issue = self.issues[int(num)]
                issue["labels"] = [x for x in issue["labels"] if x["id"] != int(lid)]
                return None
            case "GET", ["labels"]:
                return _paged(copy.deepcopy(self.repo_labels), query)
            case "POST", ["labels"]:
                if self._repo_label(body["name"]):
                    raise Http(422)
                assert re.fullmatch(r"#?[0-9a-fA-F]{6}", body["color"]), body
                return copy.deepcopy(
                    self._new_label(
                        body["name"], body["color"], body.get("description")
                    )
                )
            case "GET", ["collaborators", login, "permission"]:
                return self._permission(unquote(login))
        return self._route_pulls(method, parts, query, body)

    def _route_pulls(self, method: str, parts: list[str], query: dict, body):
        match method, parts:
            case "GET", ["pulls"]:
                assert "head" not in query, "Gitea has no head filter"
                state = query.get("state", ["open"])[0]
                for p in self.pulls:
                    self._head(p)
                found = [p for p in self.pulls if state in ("all", p["state"])]
                return _paged(copy.deepcopy(found), query)
            case "POST", ["pulls"]:
                return copy.deepcopy(self._open_pull(body))
            case "GET", ["pulls", num] if num.isdigit():
                return copy.deepcopy(self._pull(int(num)))
            case "PATCH", ["pulls", num]:
                pull = self._pull(int(num))
                if "title" in body:
                    pull["title"] = body["title"]
                    pull["draft"] = _wip(body["title"])
                return copy.deepcopy(pull)
        return _NO_ROUTE

    # -- state ---------------------------------------------------------------

    def _new_comment(self, number: int, body: str, user: dict) -> dict:
        c = recorded("comment.json")
        cid = self.next_id()
        at = self.now()
        c.update(
            id=cid,
            body=body,
            user=dict(user),
            created_at=at,
            updated_at=at,
            html_url=f"{BASE}/{self.repo}/issues/{number}#issuecomment-{cid}",
        )
        self.comments.setdefault(number, []).append(c)
        return c

    def _comment(self, cid: int) -> tuple[list[dict], dict]:
        for items in self.comments.values():
            for c in items:
                if c["id"] == cid:
                    return items, c
        raise Http(404)

    def _repo_label(self, name: str) -> dict | None:
        return next((x for x in self.repo_labels if x["name"] == name), None)

    def _new_label(self, name: str, color: str, description: str | None = None):
        label = recorded("label.json")
        label.update(
            id=100 + len(self.repo_labels),
            name=name,
            color=color.lstrip("#"),
            description=description or "",
        )
        self.repo_labels.append(label)
        return label

    def _add_labels(self, number: int, ids: list) -> list[dict]:
        issue = self.issues[number]
        for lid in ids:
            assert isinstance(lid, int), "send label ids"
            label = next((x for x in self.repo_labels if x["id"] == lid), None)
            if label is None:
                raise Http(422)
            if lid not in [x["id"] for x in issue["labels"]]:
                issue["labels"].append(copy.deepcopy(label))
        return copy.deepcopy(issue["labels"])

    def _permission(self, login: str) -> dict:
        if login not in self.permissions:
            raise Http(404)
        out = recorded("permission_write.json")
        out.update(
            permission=self.permissions[login], role_name=self.permissions[login]
        )
        out["user"] = dict(USERS.get(login, {"id": 99, "login": login, "type": "User"}))
        return out

    def _open_pull(self, body: dict) -> dict:
        assert "draft" not in body, "Gitea's CreatePullRequestOption has no draft"
        pull = recorded("pull.json")
        number = 12 + len(self.pulls)
        at = self.now()
        pull.update(number=number, id=2000 + number, title=body["title"],
                    body=body.get("body") or "", draft=_wip(body["title"]),
                    html_url=f"{BASE}/{self.repo}/pulls/{number}",
                    created_at=at, updated_at=at)  # fmt: skip
        pull["head"]["ref"] = pull["head"]["label"] = body["head"]
        pull["base"]["ref"] = pull["base"]["label"] = body["base"]
        self.pulls.append(pull)
        self._head(pull)
        return pull


_NO_ROUTE = object()


def _wip(title: str) -> bool:
    return title.lower().startswith(("wip:", "[wip]"))


def _paged(items: list, query: dict) -> list:
    page = int(query.get("page", ["1"])[0])
    limit = int(query.get("limit", ["50"])[0])
    return items[(page - 1) * limit : page * limit]


def _error(status: int) -> HttpResponse:
    text = {404: "The target couldn't be found.", 422: "Validation failed"}
    message = text.get(status, "error")
    return HttpResponse(status, json.dumps({"message": message}).encode(), {})


def install(
    monkeypatch,
    *,
    version: str = GITEA,
    repo: str = "acme/widgets",
    origin: Path | str | None = None,
) -> FakeGitea:
    fake = FakeGitea(version, repo)
    fake.origin = str(origin) if origin else None
    monkeypatch.setattr(work_gitea_api, "default_transport", fake)
    monkeypatch.setenv("HIVE_GITEA_TOKEN", "dummy-token")
    return fake
