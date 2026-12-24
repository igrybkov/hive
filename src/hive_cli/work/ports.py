"""The seams of `hive work`: ticket sources and artifact stores.

Protocols only; implementations live in services/ (local folder, GitHub
and Gitea). Capabilities that only some adapters have are flags, so the
core checks a flag and never an adapter's type.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from ..core.errors import HiveError
from .artifacts import Artifact

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .signals import Facts


class ForgeApiError(HiveError):
    """A forge API call failed (GitHub's `gh api`, Gitea's REST API);
    `status` is the HTTP code when there is one."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class ClaimTaken(HiveError):
    """`ClaimStore.acquire`: someone else holds a live claim on the ticket.
    Any other error from a source (no access, network) is not contention."""


TicketStatus = Literal[
    "ready", "in-progress", "needs-input", "needs-human", "failed", "done"
]


@dataclass(frozen=True)
class Ticket:
    ref: str  # local:12, gh:owner/repo#12
    id: str
    title: str
    body: str
    # hive's status (a TicketStatus). A `states:` ticket that waits in a
    # state with no hive marker on it shows the state's name here.
    status: str = "ready"
    labels: tuple[str, ...] = ()
    url: str = ""
    source: str = ""
    workflow: str | None = None  # the workflow its run uses, once started
    # The workflow state on the platform, for a `states:` workflow (a local
    # ticket's `status:`); a value that names no state means the start.
    state: str | None = None


@dataclass(frozen=True)
class Comment:
    """Feedback on a ticket (`hive work comment`), numbered in order."""

    number: int
    text: str
    created: str  # ISO 8601, UTC
    url: str = ""  # where a platform shows it


class TicketSource(Protocol):
    name: str

    def get(self, ticket_id: str) -> Ticket: ...

    def set_status(
        self, ticket_id: str, status: TicketStatus, *, workflow: str | None = None
    ) -> None:
        """Set the status; `workflow` records the run's workflow (kept when
        None), so a paused run continues with the same one."""
        ...

    def list(self, status: TicketStatus | None = None) -> list[Ticket]: ...


class StateSource(TicketSource, Protocol):
    """A source that holds a `states:` ticket's workflow state and comments."""

    def set_state(
        self,
        ticket_id: str,
        state: str,
        *,
        marker: TicketStatus | None = None,
        workflow: str | None = None,
    ) -> None: ...

    def comments(self, ticket_id: str) -> list[Comment]: ...


class PlatformBoard(StateSource, Protocol):
    """A state source on a platform (GitHub). Each method is optional:
    services/work_states_board.py looks each one up and skips it when absent."""

    def bind_states(self, names: Iterable[str]) -> None:
        """Which states the run's workflow has: only their labels are states."""
        ...

    def label_of(self, state: str) -> str: ...

    def move_actor(self, ticket_id: str, state: str) -> tuple[str, bool, str] | None:
        """(login, counts, when) of who set the state last; None when unknown."""
        ...

    def signal_facts(self, ticket_id: str) -> Facts: ...

    def post_once(self, ticket_id: str, kind: str, key: Any, body: str) -> bool:
        """Post hive's comment unless one of this kind and key exists."""
        ...


class BacklogSource(TicketSource, Protocol):
    """A ticket source that backlog mode (`hive work next`, `hive work loop`)
    can pick from: search, a claim per ticket, and an admission lock."""

    def list(
        self, status: TicketStatus | None = None, query: str | None = None
    ) -> list[Ticket]:
        """Tickets in source order. `query` is in the source's own search
        language (a forge search string; words for the local folder)."""
        ...

    def claims(self, ticket_id: str) -> ClaimStore:
        """Who runs this ticket now: a lock file, or a marker comment."""
        ...

    def admission(self) -> AbstractContextManager[object]:
        """Held while a runner counts the runs in flight and claims more, so
        two loops with `--max N` never both see a free slot and start 2N.
        GitHub has one only with the s3 store (a lease in the bucket);
        otherwise it is a no-op and across hosts `--max` can overshoot."""
        ...

    # Optional, looked up with getattr (GitHub has them, local tickets not):
    #   refresh() -> None: forget the cached search; the next list() asks
    #     the source again (one search per loop pass).
    #   answered(ticket_id, state=None) -> bool: a needs-input ticket whose
    #     question (with `state`: a question of that state's visit) has a
    #     settled reply, so a runner may continue it.
    #   admitting() -> bool: under admission(), may it claim one more
    #     (False once the s3 lease is lost).
    #   confirm_admit(ticket_id) -> bool: under admission(), list a claimed
    #     ticket in the lock before its run starts; False: hand it back.


@dataclass(frozen=True)
class StoreCapabilities:
    conditional_writes: bool = True  # put() refuses to overwrite
    # put_status(run_id, text) keeps one status note per run, edited in place
    status_comment: bool = False
    # one answer answers every open question (a platform's shared reply window)
    answers_together: bool = False


class ArtifactStore(Protocol):
    capabilities: StoreCapabilities

    def put(self, artifact: Artifact, log: str | None = None) -> str:
        """Store an artifact (and its full log); returns where it went.
        Raises FileExistsError when (step, round, attempt) already exists."""
        ...

    def all(self) -> list[Artifact]: ...

    def log(self, step: str, round_: int, attempt: int) -> str | None: ...

    def put_answer(self, step: str, round_: int, attempt: int, text: str) -> None:
        """Record the user's answer to a `needs_input` artifact. Raises
        FileExistsError when that artifact was answered already."""
        ...

    def answers(self) -> dict[tuple[str, int, int], str]:
        """Answers by the key of the artifact they answer."""
        ...


@dataclass(frozen=True)
class Claim:
    owner: str  # host:pid:run
    step: str
    expires: float  # epoch seconds
    session_id: str | None = None
    # When the owner's process started (opaque text, compared for equality):
    # a live pid with another start time is a reused pid, so a stale claim.
    started: str | None = None
    extra: dict[str, str] = field(default_factory=dict)


class ClaimStore(Protocol):
    """Who runs a ticket now. renew() raises HiveError when the claim was
    taken over.

    Arbitration must be stable: once a claim is live, `read()` returns the
    same owner to every reader, and a later contender never displaces it.
    Either `acquire` is atomic (a claim file changed under flock), or the
    source decides by a fixed order (the oldest live marker comment wins).
    A plain last-writer-wins write is not enough.
    """

    def read(self) -> Claim | None: ...

    def stale(self, claim: Claim) -> bool:
        """Past its expiry, or its owner's process is gone."""
        ...

    def acquire(self, owner: str, step: str, ttl: float) -> Claim:
        """Write a claim for `owner`; raises ClaimTaken when someone else
        holds a live one. `owner` may take its own live claim again: it is
        extended (backlog mode hands a claim to its run that way)."""
        ...

    def hand_over(
        self, claim: Claim, owner: str, step: str, ttl: float, extra: dict[str, str]
    ) -> Claim:
        """Give `claim` to `owner` (a chat takes a run's claim, `done` takes
        the chat's). Raises ClaimTaken when `claim.owner` does not hold the
        ticket now. Two hand-overs of one claim never both win."""
        ...

    def renew(self, claim: Claim, ttl: float, **changes: str | None) -> Claim: ...

    def retake(self, claim: Claim, ttl: float) -> Claim:
        """Extend our own claim after it expired (the machine slept).
        ClaimTaken when it was released, or another owner holds or replaced
        it."""
        ...

    def release(self, claim: Claim) -> None:
        """Remove this owner's claim; never another owner's."""
        ...


@dataclass(frozen=True)
class ForgeCapabilities:
    """What a forge can do beyond pushing and pull requests (the core checks
    a flag, never the adapter type)."""

    line_comments: bool = False  # review comments on diff lines
    check_runs: bool = False  # check runs (else commit statuses)
    # The forge can list review threads and retire them; how (resolve, or
    # a won't-fix note the adapter reads back as resolved) is its business.
    thread_resolve: bool = False
    commit_statuses: bool = False  # a status per step on the head commit


Key = tuple[str, int, int]  # an artifact's (step, round, attempt)


@dataclass(frozen=True)
class ThreadComment:
    """One comment of a review thread."""

    id: str  # node id (what resolve and minimize take)
    author: str  # login; "" for a deleted account
    body: str
    created: str
    hive: bool  # by hive's account AND starts with a hive marker
    writer: bool  # a person with write access (never a bot), not hive's
    minimized: bool = False  # collapsed (hive's retire minimizes its own)


@dataclass(frozen=True)
class ReviewThread:
    """A review thread on a pull request, oldest comment first."""

    id: str  # node id
    path: str
    line: int | None  # None: the line is gone (an outdated thread)
    resolved: bool
    outdated: bool
    comments: tuple[ThreadComment, ...]
    resolved_by: str = ""  # who resolved it; "": nobody, a bot, or not known
    # That person has write access. Read only for hive's finding threads.
    resolver_writes: bool = False


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str
    draft: bool
    repo: str = ""  # owner/name
    node_id: str = ""  # GraphQL id, when the forge has one
    open: bool = True  # False: closed or merged
    head_sha: str = ""  # the head commit when the forge was last asked


class Forge(Protocol):
    """Pushes branches and opens and updates pull requests.

    Optional methods, each behind a capability flag (the core checks the
    flag, never the type; work_reports and work_fix call them):

        review_keys(pr) -> set[Key]             line_comments: the artifact
            keys hive posted a review for
        post_review(pr, key, findings, title)   line_comments: one review
            (COMMENT) for one result; the adapter places each finding on a
            diff line, on the file, or in the review body
        threads(pr) -> list[ReviewThread]       thread_resolve
        retire(threads, replies=None)           thread_resolve: retire them
            (GitHub resolves them and minimizes hive's comments in them;
            Gitea resolves them, or posts a won't-fix review it reads back
            as resolved where the server cannot resolve). `replies` maps a
            thread id to hive's reply, posted first where the forge can
            (GitHub; Gitea ignores it)
        post_status(sha, context, state, description, url)
                                                commit_statuses
        post_check(sha, name, state, title, url, findings, run_id=None)
                                                check_runs: one check run
            per result, with the open findings as annotations; replaces
            post_status. `run_id`: complete that started run instead
        start_check(sha, name, url) -> int      check_runs: an in_progress
            run for a step that starts now (its id)
        pr_commits(pr) -> set[str]              commit_statuses or
            check_runs: the PR's own commits (a status or a check run
            never goes on a shared base commit)
    """

    name: str
    capabilities: ForgeCapabilities

    def push(self, worktree: Path, branch: str) -> None: ...

    def find_pr(self, branch: str) -> PullRequest | None:
        """The open pull request for a branch, if there is one."""
        ...

    def open_pr(
        self, branch: str, base: str, title: str, body: str, draft: bool
    ) -> PullRequest: ...

    def mark_ready(self, pr: PullRequest) -> None: ...
