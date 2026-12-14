"""Backlog mode: `hive work next` and `hive work loop --max N`.

Coded against the BacklogSource and ClaimStore protocols (work/ports.py):
local tickets, or GitHub issues with `--source github`
(work_github_backlog.py). A forge claim is a marker comment,
which is not an atomic write: two runners can both "acquire" it. So every
claim is read back, and the runner that does not see itself as the owner
moves on to the next ticket. The source arbitrates who wins (see
`ClaimStore` in ports.py), and its admission lock keeps two loops from
sharing out the same free slots: a file lock for local tickets, a lease
in the bucket for GitHub on the s3 store. With other stores two loops on
two hosts can overshoot `--max` for a moment.

Each claimed ticket runs through `work_run.run` with the claim's run id, so
the run takes the claim over (same owner) and everything a run does applies:
recorded decisions, stops, approvals, lease checks.

Which tickets a worker picks is work_pick's rule: ready ones, ones in a
headless agent state, and needs-input ones with a settled reply. A source
with `refresh()` (GitHub) searches once per loop pass. A ticket a run of
this loop ended is not picked again until its status or labels change: a
run may follow another workflow than the one its labels suggest now.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..core import sigint
from ..core.cancel import Cancel
from ..core.errors import HiveError
from ..work.ports import BacklogSource, Claim, ClaimStore, ClaimTaken, Ticket
from . import work_local, work_pick, work_run, work_sources

CLAIM_TTL = work_local.CLAIM_TTL
# How often a loop looks at the source for a slot freed by a run it does not
# own (another loop, another machine). Its own runs wake it at once.
POLL = 15.0
SOURCES = ("local", "github")
Pick = Callable[[Ticket], bool]


def _ready(ticket: Ticket) -> bool:
    return ticket.status == "ready"


def ticket_source(
    name: str | None,
    main_repo: Path,
    *,
    cancel: Cancel | None = None,
    warn: Callable[[str], None] = lambda line: None,
) -> BacklogSource:
    """The ticket source named on the command line (default: local).
    `cancel` ends a wait for the admission lock; `warn` reports a lock that
    cannot be had (GitHub on the s3 store only)."""
    if name == "github":
        return work_sources.github_backlog(main_repo, cancel=cancel, warn=warn)
    if name not in (None, "local"):
        raise HiveError(f"unknown ticket source {name!r} (known: {', '.join(SOURCES)})")
    from ..config import get_settings

    if get_settings().work.checked().artifacts.backend == "forge":
        # Every run would fail on it: say so once, before claiming anything.
        raise HiveError(
            "the forge artifact store needs a forge ticket (gh:owner/repo#N)",
            hint="use backend: local or s3 for backlog mode",
        )
    return work_sources.local_sources(main_repo)[1]


@dataclass(frozen=True)
class Claimed:
    ticket: Ticket
    claim: Claim
    run_id: str
    before: str = "ready"  # the status it had: an undo sets it back


def _owns(claims: ClaimStore, owner: str) -> bool:
    back = claims.read()
    return back is not None and back.owner == owner


def try_claim(
    source: BacklogSource, ticket: Ticket, owner: str, pick: Pick = _ready
) -> tuple[Claim, str] | None:
    """Claim one ticket: acquire, read back, check it may still be picked.
    (claim, the status it had), or None when someone else got it first;
    never steals a live claim."""
    claims = source.claims(ticket.id)
    fresh: Ticket | None = None
    try:
        claim = claims.acquire(owner, "start", CLAIM_TTL)
    except ClaimTaken:
        return None  # someone else holds it; other errors are real failures
    except BaseException:
        # Ctrl+C after our claim was written but before acquire returned:
        # withdraw it by owner (release never touches another owner's).
        claims.release(Claim(owner=owner, step="start", expires=0.0))
        raise
    try:
        if not _owns(claims, owner):
            # Lost the race: theirs came first. Withdraw ours (release never
            # touches another owner's claim), so it cannot win later.
            claims.release(claim)
            return None
        fresh = source.get(ticket.id)
        if not pick(fresh):
            # Taken, run and finished between our list() and our claim.
            claims.release(claim)
            return None
        source.set_status(ticket.id, "in-progress")
    except BaseException:
        # Ctrl+C or an error halfway: leave no claim and no stranded ticket.
        _undo(source, ticket.id, claim.owner, fresh.status if fresh else "ready")
        raise
    return claim, fresh.status


def claim_next(
    source: BacklogSource,
    *,
    query: str | None = None,
    skip: frozenset[str] | set[str] = frozenset(),
    new_run_id: Callable[[], str] = lambda: uuid.uuid4().hex[:8],
    owner_of: Callable[[str], str] = work_local.owner_id,
    pick: Pick = _ready,
) -> Claimed | None:
    """Claim the first ticket `pick` takes that nobody else holds; None when
    there is none, or when the source's admission lock says stop (its
    `admitting()`: lost to another host, or its `confirm_admit()`: the
    claim could not be written to the lock, so it was handed back). The
    ticket is `in-progress` and the claim ours on return."""
    admitting = getattr(source, "admitting", lambda: True)
    for ticket in source.list(None, query):
        if ticket.id in skip or not pick(ticket):
            continue
        if not admitting():
            return None
        run_id = new_run_id()
        got = try_claim(source, ticket, owner_of(run_id), pick)
        if got is not None:
            return _confirmed(source, Claimed(ticket, got[0], run_id, got[1]))
    return None


def _confirmed(source: BacklogSource, claimed: Claimed) -> Claimed | None:
    """The claim once the source's admission lock lists it (before its run
    starts, so another host counts it); else handed back, and None."""
    confirm = getattr(source, "confirm_admit", None)
    if confirm is None:
        return claimed
    try:
        if confirm(claimed.ticket.id):
            return claimed
    except BaseException:
        unclaim(source, claimed)
        raise
    unclaim(source, claimed)
    return None


def _undo(
    source: BacklogSource, ticket_id: str, owner: str, before: str = "ready"
) -> None:
    """Take the claim (again: a run that failed early has released it
    already, with the ticket still in progress), set an in-progress ticket
    back to what it was (needs-input, else ready), then release. Someone
    else's live claim: leave it all."""
    claims = source.claims(ticket_id)
    try:
        claim = claims.acquire(owner, "start", CLAIM_TTL)
    except ClaimTaken:
        return
    try:
        # Ready first, while the claim still holds: released first, another
        # runner could claim and start it, and our late "ready" would hide
        # that run from in_flight().
        if source.get(ticket_id).status == "in-progress":
            back = "needs-input" if before == "needs-input" else "ready"
            source.set_status(ticket_id, back)
    finally:
        claims.release(claim)


def unclaim(source: BacklogSource, claimed: Claimed) -> None:
    """Undo a claim whose run did not end on its own: put an in-progress
    ticket back to what it was, then release the claim, unless someone else
    holds it now."""
    _undo(source, claimed.ticket.id, claimed.claim.owner, claimed.before)


def in_flight(source: BacklogSource, query: str | None = None) -> list[Ticket]:
    """Tickets running anywhere: in progress with a live claim. A runner that
    was killed leaves a stale claim behind; that ticket takes no slot."""
    out = []
    for ticket in source.list("in-progress", query):
        claims = source.claims(ticket.id)
        claim = claims.read()
        if claim is not None and not claims.stale(claim):
            out.append(ticket)
    return out


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Finished:
    ticket: str
    result: str  # the run's end state, or "error: <message>", or "stopped"


@dataclass
class LoopReport:
    finished: list[Finished] = field(default_factory=list)
    interrupted: bool = False


# A run: (claimed ticket, stop flag) -> its end state (done, failed, ...).
Start = Callable[[Claimed, Cancel], str]
_Seen = tuple[str, frozenset[str]]


def _seen(ticket: Ticket) -> _Seen:
    return ticket.status, frozenset(ticket.labels)


@dataclass
class _Loop:
    source: BacklogSource
    max_runs: int
    start: Start
    query: str | None
    cancel: Cancel
    on_start: Callable[[Ticket], None]
    on_finish: Callable[[Finished], None]
    claim: Callable[..., Claimed | None]
    poll: float
    pick: Pick = _ready
    running: dict[Future[str], Claimed] = field(default_factory=dict)
    skip: set[str] = field(default_factory=set)
    report: LoopReport = field(default_factory=LoopReport)
    # Tickets a run of this loop ended -> (status, labels) right after it
    # (read live; None when that read failed): not picked again while those
    # stay. A search index may lag, so a change is confirmed live first.
    ran: dict[str, _Seen | None] = field(default_factory=dict)
    # This page cycle started a run or waited for a slot: pages may have
    # shifted or replies settled since, so the first page is read again.
    again: bool = False

    def picks(self, ticket: Ticket) -> bool:
        """`pick`, except a ticket this loop ran that has not changed since."""
        if ticket.id not in self.ran or ticket.status == "needs-input":
            return self.pick(ticket)
        if self.ran[ticket.id] is None:
            self.ran[ticket.id] = _seen(ticket)
        if _seen(ticket) == self.ran[ticket.id]:
            return False
        fresh = self.source.get(ticket.id)  # the snapshot may be stale
        if _seen(fresh) == self.ran[ticket.id]:
            return False
        del self.ran[ticket.id]  # moved since: pick it like any other
        return self.pick(fresh)

    def _ended(self, ticket_id: str) -> None:
        try:
            self.ran[ticket_id] = _seen(self.source.get(ticket_id))
        except HiveError:
            self.ran[ticket_id] = None  # the next snapshot is the baseline

    def _count_query(self) -> str | None:
        """A searching source counts runs from the same search (one per
        pass, `--query` applies); the local folder counts every ticket."""
        return self.query if hasattr(self.source, "refresh") else None

    def run_one(self, claimed: Claimed) -> str:
        try:
            return self.start(claimed, self.cancel)
        except BaseException:
            unclaim(self.source, claimed)
            raise

    def fill(self, pool: ThreadPoolExecutor) -> None:
        """Start tickets until N run, counted at the source. Counting and
        claiming happen under the source's admission lock; a source with
        `refresh` searches once for the whole pass."""
        if len(self.running) >= self.max_runs:
            return
        with self.source.admission():
            if self.cancel.is_set():
                return  # stopped while waiting for the lock: no search
            if refresh := getattr(self.source, "refresh", None):
                refresh()
            free = min(
                self.max_runs - len(in_flight(self.source, self._count_query())),
                self.max_runs - len(self.running),
            )
            for _ in range(free):
                if not self.start_one(pool):
                    return

    def start_one(self, pool: ThreadPoolExecutor) -> bool:
        """Claim a ticket and hand it to a worker. Ctrl+C waits until the
        future is registered, so the outer handler always finds the run."""
        with sigint.deferred():
            if self.cancel.is_set():
                return False  # stopping: claim nothing more
            running = {c.ticket.id for c in self.running.values()}
            claimed = self.claim(
                self.source, query=self.query, skip=self.skip | running,
                pick=self.picks,
            )  # fmt: skip
            if claimed is None:
                return False
            if self.cancel.is_set():  # the stop came during the claim
                unclaim(self.source, claimed)
                return False
            self.again = True
            try:
                self.on_start(claimed.ticket)
                self.running[pool.submit(self.run_one, claimed)] = claimed
            except BaseException:
                unclaim(self.source, claimed)  # failed before the run began
                raise
        return True

    def waiting(self) -> bool:
        """Tickets this loop may still start, once a slot frees up. A
        source with pages (GitHub) looks at each before it says none, and
        looks again from the first when, on a later page, it started a run
        or waited for a slot (a reply may have settled, or a ticket that
        left the search moved the rest up a page)."""
        found = self.source.list(None, self.query)
        if any(t.id not in self.skip and self.picks(t) for t in found):
            self.again = True
            return True
        turn = getattr(self.source, "turn_page", None)
        if turn is None:
            return False
        paged = getattr(self.source, "page", 1) > 1
        if turn():
            return True
        again, self.again = paged and self.again, False
        return again

    def step(self, wait_for) -> bool:
        """Wait for a run to end or for the next look at the source; False
        when there is nothing left to do."""
        if self.running:
            done, _ = wait_for(
                set(self.running), timeout=self.poll, return_when=FIRST_COMPLETED
            )
            self.collect(done)
            return True
        if not self.waiting():
            return False
        # Every slot is taken by runs this loop does not own.
        self.cancel.wait(self.poll)
        return True

    def drain(self) -> None:
        """Stopping: wait for the runs (they stop too), claim nothing more."""
        self.report.interrupted = True
        done, _ = wait(set(self.running))
        self.collect(done)

    def collect(self, done: set[Future[str]]) -> None:
        for future in done:
            claimed = self.running.pop(future)
            ref = claimed.ticket.ref
            try:
                item = Finished(ref, future.result())
                self._ended(claimed.ticket.id)
            except Exception as exc:
                # It went back to ready; do not pick it again in this loop.
                self.skip.add(claimed.ticket.id)
                cancelled = self.cancel.is_set()
                item = Finished(ref, "stopped" if cancelled else f"error: {exc}")
            self.report.finished.append(item)
            self.on_finish(item)


def loop(
    source: BacklogSource,
    max_runs: int,
    start: Start,
    *,
    query: str | None = None,
    on_start: Callable[[Ticket], None] = lambda t: None,
    on_finish: Callable[[Finished], None] = lambda f: None,
    wait_for: Callable[..., tuple[set[Future[str]], set[Future[str]]]] = wait,
    claim: Callable[..., Claimed | None] = claim_next,
    cancel: Cancel | None = None,
    poll: float = POLL,
    pick: Pick = _ready,
) -> LoopReport:
    """Keep `max_runs` tickets in flight until no ticket `pick` takes is left.

    The count comes from the ticket source, so runs from another loop or
    machine take slots too; the loop waits for those to end when tickets
    remain. Across machines the s3 store's lease serializes loops on
    GitHub; with other stores (or a bucket without If-Match) two loops
    there can overshoot `--max` for a moment. On Ctrl+C every run
    stops like `hive work stop`: its agents are killed, its ticket goes
    back to what it was, its claim is released.
    """
    if max_runs < 1:
        raise HiveError("--max must be 1 or more")
    state = _Loop(
        source,
        max_runs,
        start,
        query,
        cancel or Cancel(),
        on_start,
        on_finish,
        claim,
        poll,
        pick,
    )
    with ThreadPoolExecutor(max_workers=max_runs) as pool:
        try:
            while not state.cancel.is_set():
                state.fill(pool)
                if not state.step(wait_for):
                    break
        except KeyboardInterrupt:
            # Agents and shell steps lead their own sessions, so Ctrl+C never
            # reached them: each run's stop kills them, and any that start
            # from now on.
            state.cancel.set()
        if state.cancel.is_set():
            state.drain()
    return state.report


# ---------------------------------------------------------------------------
# Entry points for `hive work next` and `hive work loop`
# ---------------------------------------------------------------------------


def _run_claimed(
    claimed: Claimed, main_repo: Path, opts: work_run.Options
) -> work_run.RunReport:
    """Run the claimed ticket under the claim's run id: the run takes the
    claim over as its owner, so there is no moment without one."""
    return work_run.run(
        claimed.ticket.ref, main_repo, replace(opts, run_id=claimed.run_id)
    )


def run_next(
    main_repo: Path,
    opts: work_run.Options,
    *,
    source: str | None = None,
    query: str | None = None,
) -> work_run.RunReport | None:
    """Claim the next ticket a worker may take and run it; None when there
    is none."""
    tickets = _source(source, main_repo, opts)
    pick = work_pick.Picker(main_repo, tickets, opts.workflow)
    claimed: Claimed | None = None
    try:
        # Under the admission lock: a loop's count of runs never misses ours.
        # Its wait stays outside the Ctrl+C hold, and a stop ends it.
        with tickets.admission():
            # Ctrl+C waits until `claimed` is set, so this block cleans it up.
            with sigint.deferred():
                if not opts.cancel.is_set():
                    claimed = _claim_first(tickets, query, pick)
        if claimed is not None and opts.cancel.is_set():
            # The stop came during the claim or as the lock was let go.
            unclaim(tickets, claimed)
            claimed = None
        if claimed is None:
            return None
        opts.progress(f"claimed {claimed.ticket.ref}: {claimed.ticket.title}")
        return _run_claimed(claimed, main_repo, opts)
    except BaseException:
        if claimed is not None:
            unclaim(tickets, claimed)
        raise


def _source(name: str | None, main_repo: Path, opts: work_run.Options):
    return ticket_source(
        name, main_repo, cancel=opts.cancel,
        warn=lambda line: opts.progress(f"warning: {line}"),
    )  # fmt: skip


def _claim_first(tickets: BacklogSource, query: str | None, pick: Pick):
    """One search, page after page, until a ticket is claimed."""
    if refresh := getattr(tickets, "refresh", None):
        refresh()
    claimed = claim_next(tickets, query=query, pick=pick)
    turn = getattr(tickets, "turn_page", None)
    while claimed is None and turn and turn():  # the next page
        claimed = claim_next(tickets, query=query, pick=pick)
    return claimed


def _ended(report: work_run.RunReport) -> str:
    if report.finished:
        return report.finished
    return "stopped" if report.reason == work_run.STOPPED_REASON else "needs-input"


def run_loop(
    main_repo: Path,
    max_runs: int,
    opts: work_run.Options,
    *,
    source: str | None = None,
    query: str | None = None,
    on_start: Callable[[Ticket], None] = lambda t: None,
    on_finish: Callable[[Finished], None] = lambda f: None,
    wait_for: Callable[..., tuple[set[Future[str]], set[Future[str]]]] = wait,
    poll: float = POLL,
) -> LoopReport:
    """`hive work loop`. `opts.cancel` stops the loop and every run in it
    (Ctrl+C, or SIGUSR1 from `hive work stop`). Each run has its own stop
    under it, so one run's failure never stops its siblings."""

    def start(claimed: Claimed, cancel: Cancel) -> str:
        ref = claimed.ticket.ref
        own = Cancel()
        run_opts = replace(
            opts, cancel=own, progress=lambda line: opts.progress(f"[{ref}] {line}")
        )
        with cancel.on_set(own.set):
            return _ended(_run_claimed(claimed, main_repo, run_opts))

    tickets = _source(source, main_repo, opts)
    return loop(
        tickets,
        max_runs,
        start,
        query=query,
        on_start=on_start,
        on_finish=on_finish,
        wait_for=wait_for,
        cancel=opts.cancel,
        poll=poll,
        pick=work_pick.Picker(main_repo, tickets, opts.workflow),
    )
