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
