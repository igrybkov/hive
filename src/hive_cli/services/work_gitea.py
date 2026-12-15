"""Gitea (and Forgejo) adapters for `hive work`: issues as tickets, and the
forge that pushes and opens pull requests. Reviews, threads and commit
statuses: work_gitea_reviews.py. The REST client: work_gitea_api.py.

Tickets are issues, `gitea:owner/repo#N`; status is a `hive:<state>`
label, as on GitHub. Gitea adds and removes issue labels by id, so the
repo's labels are read once per instance and hive's are made on first
use. Claims are hive's marker comments on the issue
(work_github_claims.GitHubClaims, run on GiteaApi unchanged).

A draft is a `WIP:` title prefix: Gitea's create call has no draft field.
`mark_ready` strips the prefix. Only plain `steps:` workflows run on
Gitea tickets for now: `bind_states` refuses a `states:` workflow before
anything is written.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ..core.errors import HiveError
from ..work.ports import (
    ForgeApiError,
    ForgeCapabilities,
    PullRequest,
    Ticket,
    TicketStatus,
)
from . import work_github
from .work_gitea_api import GiteaApi

LABEL_COLOR = "#5319e7"
WIP_PREFIXES = ("wip:", "[wip]")  # Gitea's default WORK_IN_PROGRESS_PREFIXES
GITEA_WRITE = frozenset({"owner", "admin", "write"})


def ticket_ref(repo: str, number: int | str) -> str:
    return f"gitea:{repo}#{number}"


def is_wip(title: str) -> bool:
    return title.lstrip().lower().startswith(WIP_PREFIXES)


def strip_wip(title: str) -> str:
    text = title.lstrip()
    for prefix in WIP_PREFIXES:
        if text.lower().startswith(prefix):
            return text[len(prefix) :].lstrip()
    return title


class GiteaTickets:
    """Gitea issues as tickets; status is a `hive:<state>` label."""

    name = "gitea"

    def __init__(self, api: GiteaApi, repo: str):
        self.api = api
        self.repo = repo
        self._labels: dict[str, int] | None = None  # repo label name -> id

    def _ticket(self, data: dict[str, Any]) -> Ticket:
        labels = tuple(label["name"] for label in data.get("labels") or ())
        return Ticket(
            ref=ticket_ref(self.repo, data["number"]),
            id=str(data["number"]),
            title=data.get("title") or "",
            body=data.get("body") or "",
            status=work_github.status_of(labels),
            labels=labels,
            url=data.get("html_url") or "",
            source=self.name,
        )

    def get(self, ticket_id: str) -> Ticket:
        return self.get_issue(ticket_id)[0]

    def get_issue(self, ticket_id: str) -> tuple[Ticket, bool]:
        """(the ticket, whether the issue is open)."""
        try:
            data = self.api.api("GET", f"repos/{self.repo}/issues/{ticket_id}")
        except ForgeApiError as exc:
            if exc.status != 404:
                raise
            data = None
        if not isinstance(data, dict) or "number" not in data:
            raise HiveError(f"no issue {ticket_id} in {self.repo}")
        if data.get("pull_request"):  # null on a plain issue
            raise HiveError(
                f"#{ticket_id} in {self.repo} is a pull request, not an issue",
                hint="hive work takes issues as tickets",
            )
        return self._ticket(data), data.get("state", "open") == "open"

    def set_status(
        self, ticket_id: str, status: TicketStatus, *, workflow: str | None = None
    ) -> None:
        """Swap hive's label only (by id); the user's own labels and
        `hive:triage` stay. `workflow` is not stored: the run's artifacts
        already name it."""
        data = self.api.api("GET", f"repos/{self.repo}/issues/{ticket_id}") or {}
        want = f"{work_github.LABEL_PREFIX}{status}"
        base = f"repos/{self.repo}/issues/{ticket_id}/labels"
        names = []
        for label in data.get("labels") or ():
            names.append(label["name"])
            if label["name"] != want and work_github.status_label(label["name"]):
                self.api.api("DELETE", f"{base}/{int(label['id'])}")
        if want not in names:
            self.api.api("POST", base, {"labels": [self._label_id(want)]})

    def _repo_labels(self) -> dict[str, int]:
        if self._labels is None:
            items = self.api.pages(f"repos/{self.repo}/labels")
            self._labels = {str(i["name"]): int(i["id"]) for i in items}
        return self._labels

    def _label_id(self, name: str) -> int:
        """The repo label's id, made when missing. 409 or 422 on create:
        another runner made it meanwhile, so read the labels again."""
        if name in self._repo_labels():
            return self._repo_labels()[name]
        body = {"name": name, "color": LABEL_COLOR, "description": "hive work"}
        try:
            made = self.api.api("POST", f"repos/{self.repo}/labels", body) or {}
        except ForgeApiError as exc:
            if exc.status not in (409, 422):
                raise
            self._labels = None
            if name in self._repo_labels():
                return self._repo_labels()[name]
            raise
        self._repo_labels()[name] = int(made["id"])
        return int(made["id"])

    def list(self, status: TicketStatus | None = None) -> list[Ticket]:
        items = self.api.pages(f"repos/{self.repo}/issues?state=open&type=issues")
        tickets = [self._ticket(i) for i in items if not i.get("pull_request")]
        return [t for t in tickets if status is None or t.status == status]

    def bind_states(self, names: Any) -> None:
        """Every `states:` entry point binds first, before it writes: refuse
        there (states as labels, feedback and questions are not built for
        Gitea yet)."""
        raise HiveError(
            "`states:` workflows do not run on Gitea tickets yet",
            hint="use a `steps:` workflow, or a local or GitHub ticket",
        )


def _full_name(side: dict[str, Any]) -> str:
    repo = side.get("repo") or {}  # null: a deleted fork
    return str(repo.get("full_name") or "").lower()


def _pr(data: dict[str, Any]) -> PullRequest:
    title = data.get("title") or ""
    return PullRequest(
        number=int(data["number"]),
        url=data.get("html_url") or "",
        draft=bool(data.get("draft")) or is_wip(title),
        repo=_full_name(data.get("base") or {}),
        node_id="",
        open=data.get("state", "open") == "open",
        head_sha=(data.get("head") or {}).get("sha") or "",
    )


class GiteaForge(work_github.GitHubForge):
    """Pushes with git (inherited) and opens pull requests through the
    Gitea API. Gitea's PR list has no head filter: the repo's PRs are read
    once per branch and run, and those from this branch of this repo kept."""

    name = "gitea"
    capabilities = ForgeCapabilities()

    def __init__(self, api: GiteaApi, repo: str, remote: str = "origin"):
        super().__init__(api, repo, remote)  # type: ignore[arg-type]

    def prs(self, branch: str) -> list[PullRequest]:
        """Every PR from this branch, open, closed or merged; newest first."""
        if branch not in self._prs:
            found = self.gh.pages(f"repos/{self.repo}/pulls?state=all")
            mine = [
                d
                for d in found
                if (d.get("head") or {}).get("ref") == branch
                and _full_name(d.get("head") or {}) == self.repo.lower()
            ]
            mine.sort(key=lambda d: int(d["number"]), reverse=True)
            self._prs[branch] = [_pr(d) for d in mine]
        return self._prs[branch]

    def open_pr(
        self, branch: str, base: str, title: str, body: str, draft: bool
    ) -> PullRequest:
        data = {
            "title": f"WIP: {title}" if draft and not is_wip(title) else title,
            "head": branch,
            "base": base,
            "body": body,
        }
        pr = _pr(self.gh.api("POST", f"repos/{self.repo}/pulls", data))
        self._prs[branch] = [pr, *self.prs(branch)]
        return pr

    def mark_ready(self, pr: PullRequest) -> None:
        """Strip the WIP prefix from the title (read first: PullRequest
        does not carry it)."""
        if not pr.draft:
            return
        path = f"repos/{pr.repo or self.repo}/pulls/{pr.number}"
        title = (self.gh.api("GET", path) or {}).get("title") or ""
        if is_wip(title):
            self.gh.api("PATCH", path, {"title": strip_wip(title)})
        ready = replace(pr, draft=False)
        for branch, known in self._prs.items():
            self._prs[branch] = [ready if p.number == pr.number else p for p in known]
