"""The seams of `hive work`: ticket sources and artifact stores.

Protocols only; implementations live in services/ (local folder now; forge
and s3 later). Capabilities that only some adapters have are flags, so the
core checks a flag and never an adapter's type.
"""

from __future__ import annotations

from dataclasses import dataclass, field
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


class TicketSource(Protocol):
    name: str

    def get(self, ticket_id: str) -> Ticket: ...

    def set_status(self, ticket_id: str, status: TicketStatus) -> None: ...

    def list(self, status: TicketStatus | None = None) -> list[Ticket]: ...


@dataclass(frozen=True)
class StoreCapabilities:
    conditional_writes: bool = True  # put() refuses to overwrite


class ArtifactStore(Protocol):
    capabilities: StoreCapabilities

    def put(self, artifact: Artifact, log: str | None = None) -> str:
        """Store an artifact (and its full log); returns where it went.
        Raises FileExistsError when (step, round, attempt) already exists."""
        ...

    def all(self) -> list[Artifact]: ...

    def log(self, step: str, round_: int, attempt: int) -> str | None: ...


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
