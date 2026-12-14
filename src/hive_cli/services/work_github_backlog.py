"""GitHub issues as a backlog (`hive work next|loop|resume --source github`).

One `search/issues` call per loop pass: `list()` serves a snapshot of the
search, and `refresh()` (once at the start of each pass) drops it. The
search asks for open issues with any of hive's markers (`hive:ready`,
`hive:in-progress`, `hive:needs-input`) or the label of a headless agent
state of any workflow (work_pick.search_labels), oldest first, one page
of 100. A pass whose page is full and holds nothing to take turns to the
next page (`turn_page`), so every match is looked at, one page per pass,
before a loop says the backlog is empty. Runs in flight on the pages
already looked at in a cycle still count (`list("in-progress")` keeps
them until the cursor is back on the first page), so a later page never
frees their slots. When the search shrank during a cycle (its total count
went down on a later page), matches left an earlier page and the rest
moved up a page, so the cycle starts over from the first page instead of
ending. A fresh issue with no hive label
is never picked. The search index can lag by seconds; every claim reads
the issue again (`get()`, live) before it counts.

Claims are marker comments (work_github_claims.py); a run takes the
backlog's claim over by owner. There is no admission lock across hosts
yet: per-ticket claims stay strict, but two loops on two machines can
each start `--max` runs at the same moment.

A ticket that holds a state label keeps it when its status changes: only
hive's marker moves (undo never adds `hive:ready` beside a state label).
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import replace

from ..work import feedback
from ..work.ports import Ticket, TicketStatus
from .work_github import Gh
from .work_github_claims import GitHubClaims
from .work_github_states import GitHubStateTickets

CLOSED = "closed"  # a status no TicketStatus has: a worker never takes it


PAGE = 100  # search results per page
MAX_PAGE = 10  # GitHub's search returns the first 1000 results only


def search_query(repo: str, labels: Sequence[str], query: str | None) -> str:
    any_of = ",".join(f'"{label}"' for label in labels)
    q = f"repo:{repo} is:issue is:open label:{any_of}"
    return f"{q} {query.strip()}" if query and query.strip() else q


class GitHubBacklog:
    name = "github"

    def __init__(
        self,
        gh: Gh,
        repo: str,
        tickets: GitHubStateTickets,
        *,
        claims_gh: Gh,
        search_labels: Sequence[str],
        state_labels: frozenset[str],
        quiet: float,
        clock: Callable[[], float] = time.time,
        recorded: Callable[[Ticket], str | None] = lambda ticket: None,
        host: str | None = None,
    ):
        self.gh = gh
        self.repo = repo
        self.tickets = tickets
        self.claims_gh = claims_gh  # claims have their own, unguarded client
        self.search_labels = list(search_labels)
        self.state_labels = state_labels
        self.quiet = quiet
        self.clock = clock
        self._snapshots: dict[str | None, list[Ticket]] = {}
        self._recorded = recorded  # ticket -> the workflow its run used
        self.host = host  # claims' host name; None: this machine's (tests: a pod)
        self._workflows: dict[str, str | None] = {}
        self._page = 1
        self._full = False  # the last search filled its page: more may follow
        # query -> in-progress tickets seen on earlier pages of this cycle
        self._earlier: dict[str | None, dict[str, Ticket]] = {}
        # query -> the search's total count, last seen in this cycle
        self._totals: dict[str | None, int] = {}
        self._shifted = False  # matches left an earlier page in this cycle

    @property
    def page(self) -> int:
        return self._page

    def refresh(self) -> None:
        """Search again on the next list()."""
        self._snapshots.clear()
        self._workflows.clear()

    def turn_page(self) -> bool:
        """Nothing to take in this page: the next pass searches the next one.
        After the last page, back to the first: True when the search shrank
        on a later page (the rest moved up: look again), else False."""
        if self._full and self._page < MAX_PAGE:
            for query, found in self._snapshots.items():
                earlier = self._earlier.setdefault(query, {})
                earlier.update((t.id, t) for t in found if t.status == "in-progress")
            self._page += 1
            self.refresh()
            return True
        again = self._shifted and self._page > 1
        self._page, self._shifted = 1, False
        self._earlier.clear()
        self._totals.clear()
        if again:
            self.refresh()
        return again

    def recorded_workflow(self, ticket: Ticket) -> str | None:
        """The workflow the ticket's run recorded in its artifacts (read
        once per pass: the run's store, its PRs too with the forge store)."""
        if ticket.id not in self._workflows:
            self._workflows[ticket.id] = self._recorded(ticket)
        return self._workflows[ticket.id]

    def newest_label(self, ticket_id: str, labels: list[str]) -> str | None:
        return self.tickets.newest_label(ticket_id, labels)

    def list(
        self, status: TicketStatus | None = None, query: str | None = None
    ) -> list[Ticket]:
        if query not in self._snapshots:
            q = search_query(self.repo, self.search_labels, query)
            page = self.gh.search(q, self._page)
            self._shrank(query, page.total)
            items = page.items
            self._full = len(items) >= PAGE
            self._snapshots[query] = [
                self.tickets.from_issue(i) for i in items if "pull_request" not in i
            ]
        found = self._snapshots[query]
        if status == "in-progress":  # runs on earlier pages keep their slots
            here = {t.id for t in found}
            earlier = self._earlier.get(query, {})
            found = found + [t for i, t in earlier.items() if i not in here]
        return [t for t in found if status is None or t.status == status]

    def _shrank(self, query: str | None, total: int) -> None:
        before = self._totals.get(query)
        if self._page > 1 and before is not None and total < before:
            self._shifted = True  # matches left an earlier page: the rest moved up
        self._totals[query] = total

    def get(self, ticket_id: str) -> Ticket:
        """The issue now. A closed one reads as `closed`, whatever its labels
        say: the search snapshot may still list it as open."""
        ticket, is_open = self.tickets.get_issue(ticket_id)
        return ticket if is_open else replace(ticket, status=CLOSED)

    def label_of(self, state: str) -> str:
        return self.tickets.label_of(state)

    def set_status(
        self, ticket_id: str, status: TicketStatus, *, workflow: str | None = None
    ) -> None:
        labels = self.tickets.raw_labels(ticket_id)
        if any(label in self.state_labels for label in labels):
            marker = None if status == "ready" else status
            self.tickets.set_marker(ticket_id, marker, labels, self.state_labels)
            return
        self.tickets.set_status(ticket_id, status, workflow=workflow)

    def claims(self, ticket_id: str) -> GitHubClaims:
        return GitHubClaims(self.claims_gh, self.repo, int(ticket_id), host=self.host)

    def admission(self) -> AbstractContextManager[object]:
        return contextlib.nullcontext()  # none across hosts yet (see above)

    def answered(self, ticket_id: str) -> bool:
        """hive's newest question has writers' replies, quiet long enough."""
        remarks = self.tickets.remarks(ticket_id, prs=False)
        return feedback.settled(remarks, quiet=self.quiet, now=self.clock())
