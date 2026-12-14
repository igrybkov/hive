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
backlog's claim over by owner. With the s3 store, `admission()` holds a
lease in the bucket (work_s3_lock.py), so loops on several hosts count
and claim in turn; `admitting()` renews it before each claim and says
stop once it is lost. The lease lists tickets set in progress under it:
`confirm_admit()` writes each one there before its run starts, and a
claim it cannot write is handed back. `list("in-progress")` adds those
(read live) that the search does not show in progress (it lags, or they
sit on another page). A ticket leaves the list once a pass reads it live
and it is no longer in progress, or finds the issue deleted. With
other stores (or a bucket without If-Match) there is no
lock: per-ticket claims stay strict, but two loops on two machines can
each start `--max` runs at the same moment.

A ticket that holds a state label keeps it when its status changes: only
hive's marker moves (undo never adds `hive:ready` beside a state label).
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import replace
from typing import Protocol, cast

from ..work import feedback
from ..work.artifacts import ArtifactMeta
from ..work.ledger import Ledger
from ..work.ports import Ticket, TicketStatus
from .work_github import Gh, GhError
from .work_github_claims import GitHubClaims
from .work_github_states import GitHubStateTickets
from .work_s3_lock import Admitted, Lease

CLOSED = "closed"  # a status no TicketStatus has: a worker never takes it
GONE = (404, 410)  # what GitHub answers for a deleted issue


PAGE = 100  # search results per page
MAX_PAGE = 10  # GitHub's search returns the first 1000 results only


class AdmissionLock(Protocol):
    def acquire(self) -> Lease | None: ...

    def renew(self, lease: Lease, recent: Iterable[Admitted]) -> Lease | None: ...

    def record(self, lease: Lease, admitted: Iterable[Admitted]) -> Lease | None: ...

    def release(self, lease: Lease, admitted: Iterable[Admitted]) -> bool: ...


_UNOPENED = object()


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
        history: Callable[[Ticket], list[ArtifactMeta]] = lambda ticket: [],
        host: str | None = None,
        lock: Callable[[], AdmissionLock | None] = lambda: None,
        warn: Callable[[str], None] = lambda line: None,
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
        self._history = history  # ticket -> its run's artifacts (metas)
        self.host = host  # claims' host name; None: this machine's (tests: a pod)
        self._histories: dict[str, list[ArtifactMeta]] = {}
        self._page = 1
        self._full = False  # the last search filled its page: more may follow
        # query -> in-progress tickets seen on earlier pages of this cycle
        self._earlier: dict[str | None, dict[str, Ticket]] = {}
        # query -> the search's total count, last seen in this cycle
        self._totals: dict[str | None, int] = {}
        self._shifted = False  # matches left an earlier page in this cycle
        self._lock_factory = lock  # opened on the first admission()
        self._lock: object = _UNOPENED
        self.warn = warn
        self._lease: Lease | None = None
        self._lost = False  # the lease was taken over during this pass
        self._recent: list[Admitted] = []  # admitted lately, from the lease
        self._admitted: list[Admitted] = []  # set in progress under it
        # recent tickets read this pass; None: the issue is gone
        self._live: dict[str, Ticket | None] = {}

    @property
    def page(self) -> int:
        return self._page

    def refresh(self) -> None:
        """Search again on the next list()."""
        self._snapshots.clear()
        self._histories.clear()
        self._live.clear()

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
        latest = max(self._metas(ticket), key=lambda m: m.created, default=None)
        return latest.workflow if latest else None

    def _metas(self, ticket: Ticket) -> list[ArtifactMeta]:
        if ticket.id not in self._histories:
            self._histories[ticket.id] = self._history(ticket)
        return self._histories[ticket.id]

    def _waits(self, ticket_id: str, state: str) -> feedback.Waits:
        """What the ticket waits on, from its run's records: the visit of
        `state` it is in and that visit's open questions. Only the state
        when the records do not say (a person's move not recorded yet).
        A ticket this pass did not list is read live."""
        found = (t for ts in self._snapshots.values() for t in ts if t.id == ticket_id)
        ticket = next(found, None) or self.get(ticket_id)
        metas = self._metas(ticket)
        last = Ledger(metas).last
        if last is None or last.to != state:
            return feedback.Waits(state)
        keys = feedback.open_keys(metas, state, last.visit)
        return feedback.Waits(state, last.visit, keys)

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
            found = found + self._recent_running(found)
        return [t for t in found if status is None or t.status == status]

    def _recent_running(self, found: list[Ticket]) -> list[Ticket]:
        """Tickets the lease says another pass admitted lately that this
        search does not show in progress yet (the index lags): read live."""
        have = {t.id for t in found if t.status == "in-progress"}
        out = []
        for item in self._recent:
            if item.ticket in have:
                continue
            have.add(item.ticket)
            if item.ticket not in self._live:
                self._live[item.ticket] = self._still_there(item.ticket)
            live = self._live[item.ticket]
            if live is not None and live.status == "in-progress":
                out.append(live)
        return out

    def _still_there(self, ticket_id: str) -> Ticket | None:
        """The issue now; None when GitHub says it is gone (deleted): its
        run has ended. Any other failure raises."""
        try:
            return self.get(ticket_id)
        except GhError as exc:
            if exc.status in GONE:
                return None
            raise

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
        else:
            self.tickets.set_status(ticket_id, status, workflow=workflow)
        if status == "in-progress" and self._lease is not None:
            self._admitted.append(Admitted(ticket_id, self.clock()))

    def _carried(self) -> list[Admitted]:
        """The lease's list for the next holder: this pass's admits, and
        earlier ones unless this pass read them live and they have ended."""
        ended = {
            i for i, t in self._live.items() if t is None or t.status != "in-progress"
        }
        newest = {a.ticket: a for a in self._recent if a.ticket not in ended}
        newest.update((a.ticket, a) for a in self._admitted)
        return list(newest.values())

    def admitting(self) -> bool:
        """May this pass claim one more? Under the lease: renew it when half
        its life is gone; False (after one warning) once it is lost, since
        another host may be counting now. Without a lease: True."""
        lease = self._lease
        if lease is None:
            return not self._lost
        if self.clock() < lease.renew_at:
            return True
        lock = cast(AdmissionLock, self._lock)
        return self._kept(
            lock.renew(lease, self._carried()),
            "the admission lock expired during a long pass: this loop claims "
            "nothing more until its next pass",
        )

    def confirm_admit(self, ticket_id: str) -> bool:
        """Write the lease again with this just-claimed ticket listed (and
        a fresh expiry), before its run starts. False (after one warning)
        when that is not confirmed: the lease was lost or the write failed,
        so another host may count without it; the caller hands the claim
        back. Without a lease: True."""
        lease = self._lease
        if lease is None:
            return not self._lost
        lock = cast(AdmissionLock, self._lock)
        return self._kept(
            lock.record(lease, self._carried()),
            f"could not write #{ticket_id} to the admission lock (another "
            "host took it over, or the write failed): that ticket goes back "
            "and this loop claims nothing more until its next pass",
        )

    def _kept(self, lease: Lease | None, lost: str) -> bool:
        """Hold the rewritten lease; None: it is lost, say so once."""
        self._lease = lease
        if lease is None:
            self._lost = True
            self.warn(lost)
        return lease is not None

    def claims(self, ticket_id: str) -> GitHubClaims:
        return GitHubClaims(self.claims_gh, self.repo, int(ticket_id), host=self.host)

    def _open_lock(self) -> AdmissionLock | None:
        if self._lock is _UNOPENED:
            self._lock = self._lock_factory()
        return cast(AdmissionLock | None, self._lock)

    @contextlib.contextmanager
    def admission(self) -> Iterator[None]:
        """Held while a loop counts runs in flight and claims more. With the
        s3 lease (work_s3_lock) loops on other hosts wait their turn; without
        it (local or forge store, or a bucket without If-Match) this is a
        no-op and two hosts can overshoot --max for a moment. A stopping
        loop gets no lease and should claim nothing."""
        lock = self._open_lock()
        lease = lock.acquire() if lock is not None else None
        if lock is None or lease is None:
            yield
            return
        self._lease, self._recent, self._admitted = lease, list(lease.recent), []
        self._lost = False
        try:
            yield
        finally:
            held, self._lease = self._lease, None
            carried, self._recent = self._carried(), []
            if held is not None and not lock.release(held, carried):
                self.warn(
                    "could not release the admission lock (it expired while "
                    "this loop held it, or the write failed): another host "
                    "may have counted at the same time"
                )

    def answered(self, ticket_id: str, state: str | None = None) -> bool:
        """hive's newest question has writers' replies, quiet long enough.
        With `state` (the ticket's state now), only a question it waits
        on counts (`_waits`)."""
        remarks = self.tickets.remarks(ticket_id, prs=False)
        w = self._waits(ticket_id, state) if state else feedback.Waits()
        return feedback.settled(
            remarks, quiet=self.quiet, now=self.clock(),
            state=w.state, visit=w.visit, keys=w.keys,
        )  # fmt: skip
