"""The seams of `hive work`: ticket sources and artifact stores.

Protocols only; implementations live in services/ (local folder and GitHub
now; s3 and Gitea later). Capabilities that only some adapters have are flags, so the
core checks a flag and never an adapter's type.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from .artifacts import Artifact

TicketStatus = Literal[
    "ready", "in-progress", "needs-input", "needs-human", "failed", "done"
]


@dataclass(frozen=True)
class Ticket:
    ref: str  # local:12, gh:owner/repo#12
    id: str
    title: str
    body: str
    status: TicketStatus = "ready"
    labels: tuple[str, ...] = ()
    url: str = ""
    source: str = ""
    workflow: str | None = None  # the workflow its run uses, once started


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


@dataclass(frozen=True)
class StoreCapabilities:
    conditional_writes: bool = True  # put() refuses to overwrite
    # put_status(run_id, text) keeps one status note per run, edited in place
    status_comment: bool = False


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
    """Who runs a ticket now. acquire() raises HiveError when someone else
    holds a live claim; renew() raises when the claim was taken over."""

    def read(self) -> Claim | None: ...

    def acquire(self, owner: str, step: str, ttl: float) -> Claim: ...

    def renew(self, claim: Claim, ttl: float, **changes: str | None) -> Claim: ...

    def release(self, claim: Claim) -> None: ...


@dataclass(frozen=True)
class ForgeCapabilities:
    """What a forge can do beyond pushing and pull requests (phase 4b uses
    them; the core checks a flag, never the adapter type)."""

    line_comments: bool = False  # review comments on diff lines
    check_runs: bool = False  # check runs (else commit statuses)
    thread_resolve: bool = False  # resolve review threads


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
    """Pushes branches and opens and updates pull requests."""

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
