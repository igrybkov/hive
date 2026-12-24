"""GitHub adapters for `hive work`: tickets, the `forge` store, and the
forge that pushes and opens pull requests (claims: work_github_claims.py).

Everything goes through `gh api` (core.proc.run). The identity is `gh`'s
own login, or a GitHub App's installation token (`GhIdentity`,
work_github_app.py), which goes to `gh` only in its env. Tickets are
issues, `gh:owner/repo#N`; status is a `hive:<state>` label. hive's
comments carry a hidden marker (`work/comments.py`), so the runner finds
its own comments:

    hive:claim     on the ticket: who runs it now (edited in place)
    hive:status    on the ticket: one per run, edited in place
    hive:artifact  on the ticket before the PR exists, on the PR after
    hive:state     on the ticket: one per state change (`states:` workflows)
    hive:question  on the ticket: a step's question; replies answer it

A `states:` ticket keeps its state in a label too (work_github_states.py).
Only comments written by the account hive runs as count. Anyone can post
a comment with a marker; such a comment never becomes a step result, a
claim or a status. Every runner of a repo must use the same forge identity.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol, get_args
from urllib.parse import quote

from ..core import proc
from ..core.errors import HiveError
from ..work import artifacts as art
from ..work import comments, review
from ..work.ports import (
    ForgeApiError,
    ForgeCapabilities,
    Key,
    PullRequest,
    StoreCapabilities,
    Ticket,
    TicketStatus,
)
from . import work_checks

TIMEOUT = 30
PUSH_TIMEOUT = 300
LABEL_PREFIX = "hive:"
LABEL_COLOR = "5319e7"
_STATES: tuple[str, ...] = get_args(TicketStatus)
_HTTP = re.compile(r"\(HTTP (\d{3})\)")
# Not passed to gh in app mode: the installation token is github.com's.
_GH_DROP = ("GITHUB_TOKEN", "GH_HOST", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
REPLY_ON_GITHUB = (
    "on GitHub, reply to the question comment on the issue: that reply is the answer"
)


class GhError(ForgeApiError):
    """A `gh api` call failed; `status` is the HTTP code when gh printed one."""


def _writes(argv: list[str]) -> bool:
    if argv[2] == "graphql":  # argv[4] is query=<text>
        return argv[4].removeprefix("query=").lstrip().startswith("mutation")
    return argv[2] == "-X" and argv[3] != "GET"


class GhIdentity(Protocol):
    """Who `gh` acts as instead of its own login (work_github_app)."""

    @property
    def hidden(self) -> tuple[str, ...]: ...  # env names gh never gets (the key)

    def token(self) -> str: ...  # a valid token (cached, renewed when due)

    def viewer(self) -> dict[str, Any]: ...  # {"login", "id", "type"}

    def writes(self) -> bool: ...  # it may write issues and pull requests


@dataclass(frozen=True)
class SearchPage:
    items: list[dict[str, Any]]
    total: int  # every match, on all pages


class Gh:
    """`gh api`, one spawn per call; JSON in through stdin, JSON out.
    `identity`: act as a GitHub App (None: gh's own login)."""

    def __init__(self, cwd: Path | None = None, identity: GhIdentity | None = None):
        self.cwd = cwd
        self.identity = identity
        self._viewer: dict[str, Any] | None = None
        # Called before every write; raises to stop it (see work_run).
        self.guard: Callable[[], None] | None = None

    @property
    def app(self) -> bool:
        return self.identity is not None

    def _user(self) -> dict[str, Any]:
        """The account `gh` acts as (asked once). An app's token has no
        `user`: its identity knows its bot user."""
        if self._viewer is None:
            self._viewer = (
                dict(self.identity.viewer())
                if self.identity is not None
                else dict(self.api("GET", "user") or {})
            )
        return self._viewer

    def _env(self) -> dict[str, str] | None:
        """App mode: gh's env with the token (never argv, never os.environ),
        built per call so a renewed token is used. None: gh's own login."""
        if self.identity is None:
            return None
        drop = {*_GH_DROP, *self.identity.hidden}
        env = {k: v for k, v in os.environ.items() if k not in drop}
        env["GH_TOKEN"] = self.identity.token()
        return env

    def viewer_id(self) -> int:
        """The account id `gh` acts as: hive's own comments."""
        return int(self._user()["id"])

    def viewer_login(self) -> str:
        return str(self._user().get("login") or "")

    def _run(self, argv: list[str], body: Any = None) -> Any:
        if self.guard and _writes(argv):
            self.guard()  # e.g. the runner: is the ticket's claim still ours?
        data = None if body is None else json.dumps(body)
        if data is not None:
            argv = [*argv, "--input", "-"]
        env = self._env()
        extra = {} if env is None else {"env": env}
        result = proc.run(argv, cwd=self.cwd, timeout=TIMEOUT, input=data, **extra)
        if not result.ok:
            detail = result.stderr.strip() or f"gh exited {result.returncode}"
            match = _HTTP.search(detail)
            raise GhError(
                f"GitHub call failed: {' '.join(argv[2:5])}: {detail}",
                int(match[1]) if match else None,
            )
        try:
            return json.loads(result.stdout) if result.stdout.strip() else None
        except ValueError as exc:
            raise GhError(
                f"GitHub sent something that is not JSON for {argv[4]}"
            ) from exc

    def api(self, method: str, path: str, body: Any = None) -> Any:
        return self._run(["gh", "api", "-X", method, path], body)

    def pages(self, path: str) -> list[Any]:
        """Every item of a list endpoint (all pages, one spawn)."""
        sep = "&" if "?" in path else "?"
        argv = ["gh", "api", "-X", "GET", f"{path}{sep}per_page=100"]
        pages = self._run([*argv, "--paginate", "--slurp"]) or []
        return [item for page in pages for item in page]

    def search(self, q: str, page: int = 1) -> SearchPage:
        """One page of `search/issues` (100, oldest first) and the number
        of matches: one spawn."""
        path = (
            f"search/issues?q={quote(q, safe='')}&sort=created&order=asc&per_page=100"
        )
        if page > 1:
            path += f"&page={page}"
        try:
            data = self.api("GET", path)
        except GhError as exc:
            if exc.status == 422:
                raise HiveError(
                    f"GitHub refused the search {q!r}: {exc}",
                    hint="narrow it with --query",
                ) from exc
            raise
        data = data or {}
        return SearchPage(
            list(data.get("items") or []), int(data.get("total_count") or 0)
        )

    def graphql(
        self, query: str, *, ints: Mapping[str, int] | None = None, **strings: str
    ) -> Any:
        """A query or a mutation (only a mutation is a guarded write).
        Strings go with -f, ints with -F (gh sends those as numbers)."""
        argv = ["gh", "api", "graphql", "-f", f"query={query}"]
        for key, value in strings.items():
            argv += ["-f", f"{key}={value}"]
        for key, number in (ints or {}).items():
            argv += ["-F", f"{key}={int(number)}"]
        return self._run(argv)


class Comments:
    """Issue and pull request comments (one API for both)."""

    def __init__(self, gh: Gh, repo: str):
        self.gh = gh
        self.repo = repo

    def list(self, number: int) -> list[dict[str, Any]]:
        """The comments hive's own account wrote; nobody else's count."""
        items = self.gh.pages(f"repos/{self.repo}/issues/{number}/comments")
        me = self.gh.viewer_id()
        return [i for i in items if (i.get("user") or {}).get("id") == me]

    def create(self, number: int, body: str) -> dict[str, Any]:
        path = f"repos/{self.repo}/issues/{number}/comments"
        return self.gh.api("POST", path, {"body": body})

    def get(self, comment_id: int) -> dict[str, Any]:
        return self.gh.api("GET", f"repos/{self.repo}/issues/comments/{comment_id}")

    def edit(self, comment_id: int, body: str) -> dict[str, Any]:
        path = f"repos/{self.repo}/issues/comments/{comment_id}"
        return self.gh.api("PATCH", path, {"body": body})

    def delete(self, comment_id: int) -> None:
        self.gh.api("DELETE", f"repos/{self.repo}/issues/comments/{comment_id}")


def marked(items: list[dict[str, Any]], kind: str) -> list[tuple[int, Any]]:
    """(comment id, marker data) of the comments with this marker, oldest first."""
    out = []
    for item in items:
        found = comments.read_marker(item.get("body") or "")
        if found and found[0] == kind:
            out.append((int(item["id"]), found[1]))
    return sorted(out, key=lambda pair: pair[0])


MINIMIZE_PER_CALL = 50


def minimize_outdated(gh: Gh, node_ids: Sequence[str]) -> None:
    """Collapse these comments as outdated: one aliased mutation per 50."""
    for start in range(0, len(node_ids), MINIMIZE_PER_CALL):
        fields = [
            f"  m{n}: minimizeComment(input: {{subjectId: {json.dumps(node)}, "
            "classifier: OUTDATED}) { minimizedComment { isMinimized } }"
            for n, node in enumerate(node_ids[start : start + MINIMIZE_PER_CALL])
        ]
        gh.graphql("mutation {\n" + "\n".join(fields) + "\n}")


# ---------------------------------------------------------------------------
# Tickets
# ---------------------------------------------------------------------------


def status_label(label: str) -> bool:
    """Is this label one of hive's ticket states (`hive:<state>`)?"""
    return label.startswith(LABEL_PREFIX) and label[len(LABEL_PREFIX) :] in _STATES


def status_of(labels: tuple[str, ...]) -> TicketStatus:
    for label in labels:
        state = label.removeprefix(LABEL_PREFIX)
        if label.startswith(LABEL_PREFIX) and state in _STATES:
            return state  # type: ignore[return-value]
    return "ready"


class GitHubTickets:
    """GitHub issues as tickets; status is a `hive:<state>` label."""

    name = "github"

    def __init__(self, gh: Gh, repo: str):
        self.gh = gh
        self.repo = repo

    def _ticket(self, data: dict[str, Any]) -> Ticket:
        labels = tuple(label["name"] for label in data.get("labels") or ())
        return Ticket(
            ref=f"gh:{self.repo}#{data['number']}",
            id=str(data["number"]),
            title=data.get("title") or "",
            body=data.get("body") or "",
            status=status_of(labels),
            labels=labels,
            url=data.get("html_url") or "",
            source=self.name,
        )

    def from_issue(self, data: dict[str, Any]) -> Ticket:
        """A ticket from an issue as the API sends it (a search hit too)."""
        return self._ticket(data)

    def get(self, ticket_id: str) -> Ticket:
        return self.get_issue(ticket_id)[0]

    def get_issue(self, ticket_id: str) -> tuple[Ticket, bool]:
        """(the ticket, whether the issue is open)."""
        data = self.gh.api("GET", f"repos/{self.repo}/issues/{ticket_id}")
        if not isinstance(data, dict) or "number" not in data:
            raise HiveError(f"no issue {ticket_id} in {self.repo}")
        if "pull_request" in data:
            raise HiveError(
                f"#{ticket_id} in {self.repo} is a pull request, not an issue",
                hint="hive work takes issues as tickets",
            )
        return self._ticket(data), data.get("state", "open") == "open"

    def set_status(
        self, ticket_id: str, status: TicketStatus, *, workflow: str | None = None
    ) -> None:
        """Swap hive's label only; the user's own labels stay as they are.
        `workflow` is not stored: the run's artifacts already name it."""
        ticket = self.get(ticket_id)
        want = f"{LABEL_PREFIX}{status}"
        base = f"repos/{self.repo}/issues/{ticket_id}/labels"
        for label in ticket.labels:
            if label != want and status_label(label):  # never hive:triage etc.
                self.gh.api("DELETE", f"{base}/{quote(label, safe='')}")
        if want not in ticket.labels:
            self._add_label(ticket_id, want)

    def _add_label(self, ticket_id: str, name: str) -> None:
        base = f"repos/{self.repo}/issues/{ticket_id}/labels"
        try:
            self.gh.api("POST", base, {"labels": [name]})
        except GhError as exc:
            if exc.status not in (404, 422):
                raise
            self._create_label(name)  # a repo without hive's labels yet
            self.gh.api("POST", base, {"labels": [name]})

    def _create_label(self, name: str) -> None:
        body = {"name": name, "color": LABEL_COLOR, "description": "hive work"}
        try:
            self.gh.api("POST", f"repos/{self.repo}/labels", body)
        except GhError as exc:
            if exc.status != 422:  # 422: it exists already
                raise

    def list(self, status: TicketStatus | None = None) -> list[Ticket]:
        items = self.gh.pages(f"repos/{self.repo}/issues?state=open")
        tickets = [self._ticket(i) for i in items if "pull_request" not in i]
        return [t for t in tickets if status is None or t.status == status]


# ---------------------------------------------------------------------------
# The forge artifact store
# ---------------------------------------------------------------------------


class ForgeStore:
    """Artifacts as comments: on the ticket until the PR exists, then on the
    PR. Reads look at both, so a run never loses the steps before the PR.
    With `minimize`, a newer result of a step collapses the comments of its
    previous result as outdated. `dismissals` reads the findings a person
    set aside (work_github_dismiss); `all()` overlays them."""

    capabilities = StoreCapabilities(conditional_writes=False, status_comment=True)

    def __init__(
        self,
        gh: Gh,
        ticket_repo: str,
        ticket_number: int,
        prs: Callable[[], list[PullRequest]],
        minimize: bool = False,
        dismissals: Callable[[], set[art.Dismissal]] | None = None,
    ):
        self.gh = gh
        self.ticket = Comments(gh, ticket_repo)
        self.ticket_number = ticket_number
        self.ticket_ref = f"gh:{ticket_repo}#{ticket_number}"
        self.prs = prs  # the branch's pull requests, open or not, newest first
        # What this process wrote: read back even if a list lags behind.
        self._mine: dict[Key, tuple[art.Artifact, str | None]] = {}
        self._seen: dict[Key, tuple[art.Artifact, str | None]] = {}
        self._loaded = False
        self._status: dict[str, int] = {}  # run id -> comment id
        self.dismissals = dismissals
        self.marks: set[art.Dismissal] = set()  # what the last all() overlaid
        self.minimize = minimize
        self._nodes: dict[Key, list[str]] = {}  # its comments' GraphQL ids
        self._minimized: set[str] = set()
        self.minimize_error: str | None = None  # the last failed minimize

    def _bodies(self) -> list[tuple[int, str, str]]:
        """(id, body, node id) of the ticket's comments and those of every
        PR of the branch, closed and merged ones too: results recorded there
        still count."""
        items = self.ticket.list(self.ticket_number)
        for pr in self.prs():
            items += Comments(self.gh, pr.repo).list(pr.number)
        return [
            (int(i["id"]), i.get("body") or "", i.get("node_id") or "") for i in items
        ]

    def all(self) -> list[art.Artifact]:
        items = self._bodies()
        found = comments.decode_artifacts((cid, body) for cid, body, _ in items)
        remote = {a.meta.key: (a, log) for a, log in found}
        remote = {
            k: v for k, v in remote.items() if v[0].meta.ticket == self.ticket_ref
        }
        self._seen = {**remote, **self._mine}  # what this process wrote wins
        nodes: dict[Key, list[str]] = {}
        for _, body, node in items:
            key = comments.artifact_key(body)
            if node and key in remote:
                nodes.setdefault(key, []).append(node)
        own = {k: ids for k, ids in self._nodes.items() if k in self._mine}
        self._nodes = {**nodes, **own}
        self._loaded = True
        # Only recorded results: a marker's key is comment text, and mirrors
        # turn it into a file path.
        marks = self.dismissals() if self.dismissals else set()
        self.marks = {m for m in marks if m[:3] in self._seen}
        return art.with_dismissed(self.records(), self.marks)

    def records(self) -> list[art.Artifact]:
        """What the last all() read, as recorded: without the dismissals."""
        return [a for a, _ in self._seen.values()]

    def put(self, artifact: art.Artifact, log: str | None = None) -> str:
        """Post the artifact's comments, then check what GitHub stored still
        decodes to it. A store that cannot read its own writes would rerun
        steps forever, so that stops the run instead."""
        key = artifact.meta.key
        if not self._loaded:
            self.all()
        if key in self._seen:
            raise FileExistsError(f"{key} is already recorded")
        prs = self.prs()
        target, number = (
            (Comments(self.gh, prs[0].repo), prs[0].number)
            if prs
            else (self.ticket, self.ticket_number)
        )
        posted = [
            target.create(number, body)
            for body in comments.encode_artifact(artifact, log)
        ]
        back = comments.decode_artifacts(
            (int(c["id"]), c.get("body") or "") for c in posted
        )
        expected = comments.normalize(artifact, log)
        if back != [expected]:
            raise HiveError(
                f"GitHub changed the comments of {'/'.join(map(str, key))}; "
                "hive cannot read them back as written"
            )
        self._mine[key] = self._seen[key] = expected
        self._nodes[key] = [c["node_id"] for c in posted if c.get("node_id")]
        if self.minimize:
            self._minimize_before(artifact.meta)
        return posted[0].get("html_url", "")

    def _minimize_before(self, meta: art.ArtifactMeta) -> None:
        """Collapse the result this one replaces, every comment part of it."""
        older = review.predecessor((a.meta for a, _ in self._seen.values()), meta)
        nodes = self._nodes.get(older, []) if older else []
        ids = [n for n in nodes if n not in self._minimized]
        try:
            minimize_outdated(self.gh, ids)
        except GhError as exc:  # recorded already: an open old comment is cosmetic
            self.minimize_error = str(exc)
            return
        self._minimized.update(ids)

    def log(self, step: str, round_: int, attempt: int) -> str | None:
        if not self._loaded:
            self.all()
        return self._seen.get((step, round_, attempt), (None, None))[1]

    def answers(self) -> dict[tuple[str, int, int], str]:
        return {}  # the ticket's reply comments are the answers (work_sources)

    def put_answer(self, step: str, round_: int, attempt: int, text: str) -> None:
        raise HiveError(REPLY_ON_GITHUB)

    def put_status(self, run_id: str, text: str) -> None:
        """One status comment per run, on the ticket, edited in place."""
        cid = self._status.get(run_id)
        if cid is None:
            found = marked(self.ticket.list(self.ticket_number), "status")
            ids = [c for c, data in found if (data or {}).get("run") == run_id]
            cid = ids[0] if ids else None
        if cid is None:
            cid = int(self.ticket.create(self.ticket_number, text)["id"])
        else:
            self.ticket.edit(cid, text)
        self._status[run_id] = cid


# ---------------------------------------------------------------------------
# The forge: push, pull requests
# ---------------------------------------------------------------------------


def _pr(data: dict[str, Any], repo: str) -> PullRequest:
    return PullRequest(
        number=int(data["number"]),
        url=data.get("html_url") or "",
        draft=bool(data.get("draft")),
        repo=repo,
        node_id=data.get("node_id") or "",
        open=data.get("state", "open") == "open",
        head_sha=(data.get("head") or {}).get("sha") or "",
    )


_READY = """mutation($id: ID!) {
  markPullRequestReadyForReview(input: {pullRequestId: $id}) {
    pullRequest { isDraft }
  }
}"""


def _token_note() -> str:
    """Why a push that relied on GH_TOKEN/GITHUB_TOKEN fails now."""
    dropped = [n for n in ("GH_TOKEN", "GITHUB_TOKEN") if os.environ.get(n)]
    if not dropped:
        return ""
    return (
        f" (hive's git calls never get {' or '.join(dropped)}: let git sign in "
        "on its own, with ssh or `gh auth setup-git`)"
    )


class GitHubForge:
    """Pushes with git and opens pull requests through `gh api`. Review
    comments, threads and commit statuses: work_github_reviews.py."""

    name = "github"
    capabilities = ForgeCapabilities()

    def __init__(self, gh: Gh, repo: str, remote: str = "origin"):
        self.gh = gh
        self.repo = repo
        self.remote = remote
        self._prs: dict[str, list[PullRequest]] = {}  # branch -> newest first

    def push(self, worktree: Path, branch: str) -> None:
        if self.gh.guard:
            self.gh.guard()
        result = proc.run(
            ["git", "-C", str(worktree), "push", "-u", self.remote, branch],
            timeout=PUSH_TIMEOUT,
            env=work_checks.git_env(worktree),  # a pre-push hook runs agents' code
        )
        if not result.ok:
            detail = (result.stderr or result.stdout).strip() or "git push failed"
            raise HiveError(
                f"could not push {branch} to {self.remote}: {detail}{_token_note()}"
            )
        self._prs.pop(branch, None)  # its PR has a new head: ask again

    def prs(self, branch: str) -> list[PullRequest]:
        """Every PR from this branch, open, closed or merged; newest first.
        Asked once per run; open_pr and mark_ready keep it current."""
        if branch not in self._prs:
            owner = self.repo.split("/", 1)[0]
            head = quote(f"{owner}:{branch}", safe="")
            found = self.gh.pages(f"repos/{self.repo}/pulls?head={head}&state=all")
            found = sorted(found, key=lambda d: int(d["number"]), reverse=True)
            self._prs[branch] = [_pr(d, self.repo) for d in found]
        return self._prs[branch]

    def find_pr(self, branch: str) -> PullRequest | None:
        return next((pr for pr in self.prs(branch) if pr.open), None)

    def open_pr(
        self, branch: str, base: str, title: str, body: str, draft: bool
    ) -> PullRequest:
        data = {"title": title, "head": branch, "base": base, "body": body}
        data["draft"] = draft  # type: ignore[assignment]
        pr = _pr(self.gh.api("POST", f"repos/{self.repo}/pulls", data), self.repo)
        self._prs[branch] = [pr, *self.prs(branch)]
        return pr

    def mark_ready(self, pr: PullRequest) -> None:
        if not pr.draft:
            return
        self.gh.graphql(_READY, id=pr.node_id)
        ready = replace(pr, draft=False)
        for branch, known in self._prs.items():
            self._prs[branch] = [ready if p.number == pr.number else p for p in known]
