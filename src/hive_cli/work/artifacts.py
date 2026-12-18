"""Step outcomes, findings and artifacts (markdown with YAML frontmatter).

Agents never write frontmatter: `hive work done` and the runner build it.
Artifacts are immutable per (step, round, attempt). `schema: 1` keeps old
runs readable when the format grows.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .common import AgentName, Severity

Outcome = Literal["pass", "fail", "error", "needs_input"]
FindingStatus = Literal["open", "fixed", "dismissed"]
StepKind = Literal["agent", "shell", "action", "fix", "restart", "state"]
# Records that are not step results: restarts and state changes.
RECORD_KINDS = frozenset({"restart", "state"})
BLOCKING = frozenset({"critical", "major"})
# Errors that fail the same way every time: retrying only burns time.
FATAL_ERRORS = frozenset({"startup", "bad_flag"})
# error_kind of a step that `hive work stop` ended: retried, never counted.
STOPPED = "stopped"
# error_kind of a step whose work hive could not commit (a locked signing
# agent): `kept_outcome` holds its result, which counts once it is committed.
COMMIT = "commit"
# error_kind of a step that hit the agent's usage limit.
USAGE_LIMIT = "usage_limit"


class FindingInput(BaseModel):
    """One finding as an agent passes it to `hive work done --findings`."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    path: str = Field(min_length=1)
    line: int | Annotated[list[int], Field(min_length=2, max_length=2)] | None = None
    severity: Severity
    category: str = ""
    body: str = Field(min_length=1)
    needs_decision: bool = False

    @field_validator("line")
    @classmethod
    def _positive(cls, value):
        lines = value if isinstance(value, list) else [value]
        if any(v is not None and v < 1 for v in lines):
            raise ValueError("line numbers start at 1")
        if isinstance(value, list) and value[0] > value[1]:
            raise ValueError("a line range must be [start, end] with start <= end")
        return value


class Finding(FindingInput):
    """A finding as stored: it always has an id and a status."""

    id: str
    status: FindingStatus = "open"

    @property
    def blocking(self) -> bool:
        return (
            self.status == "open"
            and self.severity in BLOCKING
            and not self.needs_decision
        )


class StateMove(BaseModel):
    """A state record's change (see work/ledger.py): the ticket moved from
    one state to another, entering `to` for its `visit`-th run."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: str | None = Field(default=None, alias="from")
    to: str
    visit: int = Field(ge=1)
    # check: a startup check failed before the state ran, or its work could
    # not be committed, or its steps ran out of tries on usage limits only
    # (and the rerun that takes it back); its visit goes on.
    by: Literal["start", "agent", "human", "check"]
    capped: bool = False
    comments: int = Field(default=0, ge=0)  # the ticket's comments by then


class ArtifactMeta(BaseModel):
    """Artifact frontmatter."""

    model_config = ConfigDict(extra="forbid")

    schema_: Literal[1] = Field(default=1, alias="schema")
    ticket: str
    workflow: str
    step: str  # slash path: verify/checks-and-reviews/security, verify/fix
    kind: StepKind
    round: int = Field(ge=1)
    attempt: int = Field(ge=1)
    outcome: Outcome
    agent: AgentName | None = None
    model: str | None = None
    session_id: str | None = None
    # Shared stores (s3): the host whose agent state holds that session.
    host: str | None = None
    exit_code: int | None = None
    # error only: why (usage_limit, rate_limit, timeout, startup, bad_flag,
    # commit, stopped), and when an agent's usage limit resets (ISO 8601, UTC).
    error_kind: str | None = None
    retry_at: str | None = None
    # error_kind COMMIT only: the step's own outcome, kept until hive commits.
    kept_outcome: Outcome | None = None
    kept_error_kind: str | None = None  # a kept `error`'s own kind
    # Claude reports the API price of every run, even on a subscription, so
    # cost_usd is an estimate unless auth names an API key.
    auth: str | None = None
    cost_usd: float | None = None
    premium_requests: float | None = None
    tokens: dict[str, int] = Field(default_factory=dict)
    question: str | None = None  # needs_input: what the agent asked
    options: list[str] = Field(default_factory=list)
    created: str = Field(
        default_factory=lambda: (
            datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
    )
    findings: list[Finding] = Field(default_factory=list)
    # Restarts. A run restarts a block in a new epoch when its workflow or
    # repo changed; older epochs' results of that block no longer count.
    # fingerprint: the step's definition when it ran; tree: the repo state
    # after the step's commit; restart_from: a restart record's block.
    epoch: int = Field(default=1, ge=1)
    fingerprint: str | None = None
    tree: str | None = None
    restart_from: str | None = None
    # States: the agent's `hive work done --move`, and a state record's change.
    move: str | None = None
    state_move: StateMove | None = None

    @property
    def key(self) -> tuple[str, int, int]:
        return (self.step, self.round, self.attempt)


class Artifact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meta: ArtifactMeta
    body: str = ""


def dump(artifact: Artifact) -> str:
    front = artifact.meta.model_dump(by_alias=True, exclude_none=True)
    for empty in ("tokens", "options", "findings"):
        if not front.get(empty):
            front.pop(empty, None)
    if front.get("epoch") == 1:
        front.pop("epoch")
    head = yaml.safe_dump(front, sort_keys=False, allow_unicode=True)
    return f"---\n{head}---\n{artifact.body}"


def parse(text: str) -> Artifact:
    """Read an artifact. Raises ValueError on a missing or bad frontmatter."""
    if not text.startswith("---\n"):
        raise ValueError("artifact has no frontmatter")
    head, sep, body = text[4:].partition("\n---\n")
    if not sep:
        raise ValueError("artifact frontmatter is not closed")
    meta = ArtifactMeta.model_validate(yaml.safe_load(head) or {})
    return Artifact(meta=meta, body=body)


# A person set one finding aside: (step, round, attempt, finding id).
Dismissal = tuple[str, int, int, str]


def with_dismissed(
    found: list[Artifact], marks: Collection[Dismissal]
) -> list[Artifact]:
    """Copies of the artifacts whose open findings a person dismissed, those
    findings reading status "dismissed". Artifacts stay immutable in their
    store; a dismissal is a record beside them (services/work_dismiss.py).
    No marks: `found` itself."""
    if not marks:
        return found
    by_key: dict[tuple[str, int, int], set[str]] = {}
    for step, round_, attempt, fid in marks:
        by_key.setdefault((step, round_, attempt), set()).add(fid)
    return [_dismissed(a, by_key.get(a.meta.key, set())) for a in found]


def _dismissed(a: Artifact, ids: set[str]) -> Artifact:
    if not any(f.id in ids and f.status == "open" for f in a.meta.findings):
        return a
    findings = [
        f.model_copy(update={"status": "dismissed"})
        if f.id in ids and f.status == "open"
        else f
        for f in a.meta.findings
    ]
    meta = a.meta.model_copy(update={"findings": findings})
    return a.model_copy(update={"meta": meta})
