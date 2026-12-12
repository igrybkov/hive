"""Live ticket text and comments, for `hive ticket show`.

GitHub only for now (through `gh`). The `hive work` ticket sources (local
folder, Gitea) will plug in behind the same `TicketView`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..core import proc
from ..core.errors import HiveError

_REF = re.compile(r"^(?:gh:(?P<repo>[\w.-]+/[\w.-]+))?#?(?P<number>\d+)$")


@dataclass(frozen=True)
class TicketRef:
    """A parsed ticket reference: `123`, `#123` or `gh:owner/repo#123`."""

    number: int
    repo: str | None = None  # owner/name; None = the repo in the cwd


@dataclass(frozen=True)
class TicketComment:
    author: str
    created: str
    body: str


@dataclass(frozen=True)
class TicketView:
    ref: TicketRef
    title: str
    state: str
    url: str
    body: str
    labels: list[str] = field(default_factory=list)
    comments: list[TicketComment] = field(default_factory=list)


def parse_ref(text: str) -> TicketRef:
    match = _REF.match(text.strip())
    if not match:
        raise HiveError(
            f"not a ticket reference: {text!r}",
            hint="use 123, #123 or gh:owner/repo#123",
        )
    return TicketRef(number=int(match["number"]), repo=match["repo"])


def show(ref: TicketRef, cwd: Path) -> TicketView:
    """Fetch the ticket's current text, labels and comments from GitHub."""
    argv = [
        "gh",
        "issue",
        "view",
        str(ref.number),
        "--json",
        "number,title,state,url,body,labels,comments",
    ]
    if ref.repo:
        argv += ["--repo", ref.repo]
    result = proc.run(argv, cwd=cwd, timeout=15)
    if not result.ok:
        detail = result.stderr.strip() or f"gh exited {result.returncode}"
        raise HiveError(f"could not read ticket #{ref.number}: {detail}")
    try:
        data = json.loads(result.stdout)
        return TicketView(
            ref=ref,
            title=data["title"],
            state=data.get("state", ""),
            url=data.get("url", ""),
            body=data.get("body") or "",
            labels=[label["name"] for label in data.get("labels") or []],
            comments=[
                TicketComment(
                    author=(c.get("author") or {}).get("login", "?"),
                    created=c.get("createdAt", ""),
                    body=c.get("body") or "",
                )
                for c in data.get("comments") or []
            ],
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise HiveError(f"unexpected gh output for ticket #{ref.number}") from exc


@dataclass(frozen=True)
class NewTicket:
    ref: str  # local:3, gh:owner/repo#42
    title: str
    url: str = ""


def _split(text: str) -> tuple[str, str]:
    title, _, rest = text.strip().partition("\n")
    if not title.strip():
        raise HiveError("the ticket text is empty")
    return title.strip(), rest.strip()


def create(text: str, main_repo: Path, source: str | None) -> NewTicket:
    """Make a ticket from text (the first line is the title) at `source`,
    else `work.ticket_source`. Neither set: a HiveError, so the caller asks."""
    from ..config import get_settings

    source = source or get_settings().work.checked().ticket_source
    if source is None:
        raise HiveError(
            "no ticket source: pass --source local or --source github",
            hint="or set work.ticket_source in .hive.yml",
        )
    title, body = _split(text)
    if source == "local":
        from . import work_sources

        _, tickets = work_sources.local_sources(main_repo)
        ticket = tickets.create(title, body or title)
        return NewTicket(ticket.ref, ticket.title)
    if source != "github":
        raise HiveError(f"unknown ticket source {source!r} (local or github)")
    return _create_github(title, body, main_repo)


_ISSUE_URL = re.compile(r"/(?P<repo>[\w.-]+/[\w.-]+)/issues/(?P<number>\d+)/?$")


def _create_github(title: str, body: str, cwd: Path) -> NewTicket:
    argv = ["gh", "issue", "create", "--title", title, "--body", body or title]
    result = proc.run(argv, cwd=cwd, timeout=30)
    if not result.ok:
        detail = result.stderr.strip() or f"gh exited {result.returncode}"
        raise HiveError(f"could not create the GitHub issue: {detail}")
    url = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    match = _ISSUE_URL.search(url)
    if not match:
        raise HiveError(f"unexpected gh output: {result.stdout.strip()!r}")
    # gh's default repo may not be origin (a fork): name the repo in the ref.
    ref = f"gh:{match['repo']}#{match['number']}"
    return NewTicket(ref, title, url)
