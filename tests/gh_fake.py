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
import shlex
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from gh_fake_reviews import Http as _Http
from gh_fake_reviews import ReviewsMixin

from hive_cli.core import proc

FIXTURES = Path(__file__).parent / "fixtures" / "github"


def recorded(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# Who is who: octo is the account gh runs as (hive; in token mode, the user).
USERS = {
    "octo": {"login": "octo", "id": 1, "type": "User"},
    "alice": {"login": "alice", "id": 2, "type": "User"},
    "mallory": {"login": "mallory", "id": 3, "type": "User"},
    "ci-bot[bot]": {"login": "ci-bot[bot]", "id": 4, "type": "Bot"},
    "bob": {"login": "bob", "id": 5, "type": "User"},
    "hive-app[bot]": {"login": "hive-app[bot]", "id": 6, "type": "Bot"},
}
BY_ID = {user["id"]: user for user in USERS.values()}


def _as_is(body: str) -> str:
    return body


class FakeGitHub(ReviewsMixin):
    def __init__(self, repo: str = "acme/widgets"):
        self.repo = repo
        self._init_reviews()
        issue = recorded("issue.json")
        self.issues: dict[int, dict] = {issue["number"]: issue}
        self.comments: dict[int, list[dict]] = {}  # issue/PR number -> comments
        self.pulls: list[dict] = []
        self.repo_labels: set[str] = {"bug"}
        self.calls: list[tuple[str, str]] = []  # (method, path)
        self.fail_next: dict[tuple[str, str], int] = {}  # (method, path) -> HTTP
        self.mangle = _as_is  # how "GitHub" stores a new comment
        self.hide_comments = False  # a comment list that lags behind
        self.unlisted: set[int] = (
            set()
        )  # comment ids the list does not show yet (it lags)
        self._id = 2500000000
        # login -> permission (collaborators/{login}/permission); else 404.
        self.permissions: dict[str, str] = {
            "octo": "admin",
            "alice": "write",
            "mallory": "read",
        }
        # repo -> {login: permission}: another repo's collaborators (the
        # default `permissions` stand for every other repo).
        self.repo_permissions: dict[str, dict[str, str]] = {}
        self.events: dict[int, list[dict]] = {}  # issue number -> events
        self.reviews: dict[int, list[dict]] = {}  # PR number -> reviews
        self._event_id = 9100000000
        # issue number -> the label names the search index still shows (it
        # lags behind label changes); live reads are not affected.
        self.search_lag: dict[int, list[str]] = {}
        # Who gh runs as: hive's own comments, reviews and labels. In app
        # mode "hive-app[bot]", and `app` (a FakeAppApi) issues the tokens.
        self.me = "octo"
        self.app = None
        # Every gh call's env= NAMES (None: no env=). Values are never kept;
        # in app mode the fake only checks the token was issued (`app`).
        self.envs: list[set[str] | None] = []
        self.argvs: list[list[str]] = []  # every gh call's argv

    # -- helpers for tests -------------------------------------------------

    def count(self, method: str, pattern: str) -> int:
        return sum(1 for m, p in self.calls if m == method and re.search(pattern, p))

    def bodies(self, number: int) -> list[str]:
        return [c["body"] for c in self.comments.get(number, [])]

    def add_issue(self, number: int, title: str, labels=()) -> dict:
        """Another open issue, cloned from the recorded one."""
        issue = recorded("issue.json")
        issue.update(
            number=number,
            id=3301234500 + number,
            title=title,
            url=f"https://api.github.com/repos/{self.repo}/issues/{number}",
            html_url=f"https://github.com/{self.repo}/issues/{number}",
            labels=[],
        )
        self.issues[number] = issue
        for name in labels:
            self.label(number, name, "octo")
        return issue

    def searches(self) -> list[str]:
        """The `q` of every search call, in order."""
        return [
            parse_qs(urlsplit(p).query)["q"][0]
            for m, p in self.calls
            if m == "GET" and p.startswith("search/issues")
        ]

    def labels(self, number: int) -> list[str]:
        return [label["name"] for label in self.issues[number]["labels"]]

    def comment(
        self, number: int, body: str, login: str = "alice", created: str | None = None
    ) -> dict:
        """Someone else comments on an issue or a PR."""
        c = self._new_comment(number, body, dict(USERS[login]))
        c["created_at"] = c["updated_at"] = created or now()
        return c

    def label(self, number: int, name: str, login: str) -> None:
        """Someone adds a label to an issue."""
        self.repo_labels.add(name)
        self._add_labels(number, [name], login)

    def unlabel(self, number: int, name: str, login: str = "alice") -> None:
        issue = self.issues[number]
        if name in [x["name"] for x in issue["labels"]]:
            issue["labels"] = [x for x in issue["labels"] if x["name"] != name]
            self._labeled(number, name, login, "unlabeled")

    def review(self, pr: int, state: str, login: str) -> None:
        """Someone reviews a PR (state: APPROVED, CHANGES_REQUESTED...)."""
        r = recorded("review_approved.json")
        items = self.reviews.setdefault(pr, [])
        r.update(id=8800000001 + len(items), state=state, submitted_at=now())
        r["user"] = dict(USERS[login])
        items.append(r)

    # -- the proc.run stand-in -------------------------------------------

    def __call__(self, argv, real_run, **kwargs):
        argv = [str(a) for a in argv]
        if argv[0] != "gh":
            return real_run(argv, **kwargs)
        assert argv[1] == "api", argv
        self.argvs.append(argv)
        env = kwargs.get("env")
        self.envs.append(None if env is None else set(env))
        if self.app is not None and not self._app_token(kwargs.get("env")):
            return self._error(argv, 401)  # no token the app issued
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

    def _app_token(self, env: dict | None) -> bool:
        return bool(env) and env.get("GH_TOKEN") in self.app.tokens

    def _error(self, argv, status: int):
        text = {404: "Not Found", 422: "Validation Failed"}.get(status, "Error")
        return proc.Result(tuple(argv), 1, "", f"gh: {text} (HTTP {status})")

    def _new_comment(self, number: int, body: str, user: dict | None = None) -> dict:
        """A new comment; by hive's own account unless `user` says otherwise."""
        self._id += 1
        c = recorded("comment.json")
        if user is None and self.me != "octo":
            user = dict(USERS[self.me])
        if user is not None:
            c["user"] = user
        c.update(
            created_at=now(),
            id=self._id,
            node_id=f"IC_node_{self._id}",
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
            if self.app is not None:  # an installation token has no user
                raise _Http(403)
            return dict(recorded("comment.json")["user"])  # who gh runs as
        if (method, url.path) == ("GET", "search/issues"):
            return self._search(query)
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
            case "GET", ["collaborators", login, "permission"]:
                repo = "/".join(url.path.split("/")[1:3])
                return self._permission(unquote(login), repo)
            case "GET", ["issues", num, "events"]:
                return copy.deepcopy(self.events.get(int(num), []))
            case "GET", ["pulls", num, "reviews"]:
                return copy.deepcopy(self.reviews.get(int(num), []))
            case "GET", ["issues", num, "comments"]:
                if self.hide_comments:
                    return []
                listed = self.comments.get(int(num), [])
                return copy.deepcopy(
                    [c for c in listed if c["id"] not in self.unlisted]
                )
            case "POST", ["issues", num, "comments"]:
                return self._new_comment(int(num), body["body"])
            case "POST", ["issues", num, "labels"]:
                return self._add_labels(int(num), body["labels"], self.me)
            case "DELETE", ["issues", num, "labels", name]:
                self.unlabel(int(num), unquote(name), self.me)
                return self.issues[int(num)]["labels"]
            case "POST", ["labels"]:
                if body["name"] in self.repo_labels:
                    raise _Http(422)
                self.repo_labels.add(body["name"])
                return {"name": body["name"]}
            case "GET", ["pulls"]:
                head = query.get("head", [""])[0].partition(":")[2]
                state = query.get("state", ["open"])[0]
                for p in self.pulls:
                    self._head(p)
                return [
                    p
                    for p in self.pulls
                    if p["head"]["ref"] == head and state in ("all", p["state"])
                ]
            case "POST", ["pulls"]:
                return self._open_pull(body)
        return self._route_reviews(method, parts, body, path)

    def _search(self, query: dict) -> dict:
        """`search/issues`: `repo:`, `is:issue`, `is:open`, `label:"a","b"`
        (any of them), and free words in the title or body."""
        assert query.get("sort") == ["created"] and query.get("order") == ["asc"]
        words = shlex.split(query["q"][0])
        found = []
        for live in self.issues.values():
            issue = copy.deepcopy(live)
            if live["number"] in self.search_lag:
                issue["labels"] = [{"name": n} for n in self.search_lag[live["number"]]]
            if all(self._matches(issue, w) for w in words):
                found.append(issue | {"score": 1.0})
        found.sort(key=lambda i: i["number"])
        size = int(query.get("per_page", ["30"])[0])
        page = int(query.get("page", ["1"])[0])
        out = recorded("search_issues.json")
        out.update(total_count=len(found), items=found[(page - 1) * size : page * size])
        return out

    def _matches(self, issue: dict, word: str) -> bool:
        key, _, value = word.partition(":")
        if key == "repo":
            return value == self.repo
        if key == "is":
            return value == "issue" or issue["state"] == value
        if key == "label":
            names = {x["name"] for x in issue["labels"]}
            return bool(names & set(value.split(",")))
        text = f"{issue['title']} {issue.get('body') or ''}".lower()
        return word.lower() in text

    def _add_labels(self, number: int, names: list[str], login: str = "octo"):
        for name in names:
            if name not in self.repo_labels:
                raise _Http(422)
            issue = self.issues[number]
            if name not in [x["name"] for x in issue["labels"]]:
                issue["labels"].append({"name": name})
                self._labeled(number, name, login)
        return self.issues[number]["labels"]

    def _labeled(
        self, number: int, name: str, login: str, kind: str = "labeled"
    ) -> None:
        self._event_id += 1
        event = recorded("issue_event_labeled.json")
        event.update(id=self._event_id, created_at=now(), event=kind)
        event["actor"] = dict(USERS[login])
        event["label"] = {"name": name, "color": "5319e7"}
        self.events.setdefault(number, []).append(event)

    def _permission(self, login: str, repo: str = "") -> dict:
        perms = self.repo_permissions.get(repo, self.permissions)
        if login not in perms:
            raise _Http(404)
        name = "write" if perms[login] == "write" else "read"
        out = recorded(f"permission_{name}.json")
        out.update(permission=perms[login], role_name=perms[login])
        out["user"] = dict(USERS.get(login, {"login": login, "id": 99}))
        return out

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


def install(monkeypatch, repo: str = "acme/widgets") -> FakeGitHub:
    real_run = proc.run
    fake = FakeGitHub(repo)
    monkeypatch.setattr(
        "hive_cli.core.proc.run", lambda argv, **kw: fake(argv, real_run, **kw)
    )
    return fake
