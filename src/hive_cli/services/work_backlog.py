"""Backlog mode: `hive work next` and `hive work loop --max N`.

Coded against the BacklogSource and ClaimStore protocols (work/ports.py),
so a forge source can plug in later. A forge claim is a marker comment,
which is not an atomic write: two runners can both "acquire" it. So every
claim is read back, and the runner that does not see itself as the owner
moves on to the next ticket. The source arbitrates who wins (see
`ClaimStore` in ports.py), and its admission lock keeps two loops from
sharing out the same free slots.

Each claimed ticket runs through `work_run.run` with the claim's run id, so
the run takes the claim over (same owner) and everything a run does applies:
recorded decisions, stops, approvals, lease checks. Local tickets only for
now: GitHub tickets need a search, an admission lock, and claims that a run
can take over by owner.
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
from . import work_local, work_run, work_sources

CLAIM_TTL = work_local.CLAIM_TTL
# How often a loop looks at the source for a slot freed by a run it does not
# own (another loop, another machine). Its own runs wake it at once.
POLL = 15.0
SOURCES = ("local",)


def ticket_source(name: str | None, main_repo: Path) -> BacklogSource:
    """The ticket source named on the command line (default: local)."""
    if name not in (None, "local"):
        raise HiveError(
            f"unknown ticket source {name!r} (known: {', '.join(SOURCES)})",
            hint="backlog mode takes local tickets for now",
        )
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


def _owns(claims: ClaimStore, owner: str) -> bool:
    back = claims.read()
    return back is not None and back.owner == owner


def try_claim(source: BacklogSource, ticket: Ticket, owner: str) -> Claim | None:
    """Claim one ticket: acquire, read back, check it is still ready. Returns
    None when someone else got it first; never steals a live claim."""
    claims = source.claims(ticket.id)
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
        if source.get(ticket.id).status != "ready":
            # Taken, run and finished between our list() and our claim.
            claims.release(claim)
            return None
        source.set_status(ticket.id, "in-progress")
    except BaseException:
        # Ctrl+C or an error halfway: leave no claim and no stranded ticket.
        _undo(source, ticket.id, claim.owner)
        raise
    return claim


def claim_next(
    source: BacklogSource,
    *,
    query: str | None = None,
    skip: frozenset[str] | set[str] = frozenset(),
    new_run_id: Callable[[], str] = lambda: uuid.uuid4().hex[:8],
    owner_of: Callable[[str], str] = work_local.owner_id,
) -> Claimed | None:
    """Claim the first ready ticket nobody else holds; None when there is
    none. The ticket is `in-progress` and the claim ours on return."""
    for ticket in source.list("ready", query):
        if ticket.id in skip:
            continue
        run_id = new_run_id()
        claim = try_claim(source, ticket, owner_of(run_id))
        if claim is not None:
            return Claimed(ticket, claim, run_id)
    return None


def _undo(source: BacklogSource, ticket_id: str, owner: str) -> None:
    """Take the claim (again: a run that failed early has released it
    already, with the ticket still in progress), set an in-progress ticket
    back to ready, then release. Someone else's live claim: leave it all."""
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
            source.set_status(ticket_id, "ready")
    finally:
        claims.release(claim)


def unclaim(source: BacklogSource, claimed: Claimed) -> None:
    """Undo a claim whose run did not end on its own: put an in-progress
    ticket back to ready, then release the claim, unless someone else holds
    it now."""
    _undo(source, claimed.ticket.id, claimed.claim.owner)


def in_flight(source: BacklogSource) -> list[Ticket]:
    """Tickets running anywhere: in progress with a live claim. A runner that
    was killed leaves a stale claim behind; that ticket takes no slot."""
    out = []
    for ticket in source.list("in-progress"):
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
    running: dict[Future[str], Claimed] = field(default_factory=dict)
    skip: set[str] = field(default_factory=set)
    report: LoopReport = field(default_factory=LoopReport)

    def run_one(self, claimed: Claimed) -> str:
        try:
            return self.start(claimed, self.cancel)
        except BaseException:
            unclaim(self.source, claimed)
            raise

    def fill(self, pool: ThreadPoolExecutor) -> None:
        """Start tickets until N run, counted at the source. Counting and
        claiming happen under the source's admission lock."""
        with self.source.admission():
            free = min(
                self.max_runs - len(in_flight(self.source)),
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
            claimed = self.claim(self.source, query=self.query, skip=self.skip)
            if claimed is None:
                return False
            try:
                self.on_start(claimed.ticket)
                self.running[pool.submit(self.run_one, claimed)] = claimed
            except BaseException:
                unclaim(self.source, claimed)  # failed before the run began
                raise
        return True

    def waiting(self) -> bool:
        """Ready tickets this loop may still start, once a slot frees up."""
        ready = self.source.list("ready", self.query)
        return any(t.id not in self.skip for t in ready)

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
) -> LoopReport:
    """Keep `max_runs` tickets in flight until no ready ticket is left.

    The count comes from the ticket source, so runs from another loop or
    machine take slots too; the loop waits for those to end when ready
    tickets remain. On Ctrl+C every run stops like `hive work stop`: its
    agents are killed, its ticket goes back to ready, its claim is released.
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
    """Claim the next ready ticket and run it; None when nothing is ready."""
    tickets = ticket_source(source, main_repo)
    claimed: Claimed | None = None
    try:
        # Ctrl+C waits until `claimed` is set, so this block cleans it up.
        with sigint.deferred():
            # Under the admission lock: a loop's count of runs never misses ours.
            with tickets.admission():
                claimed = claim_next(tickets, query=query)
        if claimed is None:
            return None
        opts.progress(f"claimed {claimed.ticket.ref}: {claimed.ticket.title}")
        return _run_claimed(claimed, main_repo, opts)
    except BaseException:
        if claimed is not None:
            unclaim(tickets, claimed)
        raise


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

    tickets = ticket_source(source, main_repo)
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
    )
