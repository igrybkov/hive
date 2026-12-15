"""Run events: what a run did, one fact each. Pure.

Two sources give the same events. A runner observes what it writes (an
artifact, a claim's step, the ticket's status) and publishes on the
session's control socket (`services/work_events`). A watcher with no
runner to listen to diffs two snapshots of the store and the claim
(`diff`). Both go through `from_artifact` and `started`, so a line reads
the same either way.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field, fields
from typing import Any

from .actions import MarkPrReady
from .artifacts import ArtifactMeta
from .models import Workflow
from .states import split_artifact_step, state_pipeline

KINDS = (
    "step_started",
    "step_finished",
    "question",
    "decision",
    "pr_ready",
    "exhausted",
    "state_changed",
    "run_ended",
)
TEXT_MAX = 2000


def _cut(text: str | None) -> str:
    return (text or "")[:TEXT_MAX]


@dataclass(frozen=True)
class WorkEvent:
    ticket: str  # canonical ref: local:7, gh:owner/repo#10
    kind: str  # one of KINDS
    workflow: str = ""
    state: str = ""  # states workflows; `step` is then pipeline-relative
    step: str = ""
    visit: int = 0  # the state's visit (`dev@2/...`); 0 in a plain workflow
    round: int = 0
    attempt: int = 0
    outcome: str = ""  # step_finished
    cost_usd: float | None = None
    text: str = ""  # question, finding, reason (cut to TEXT_MAX)
    options: tuple[str, ...] = ()
    finding: str = ""  # decision: the finding id
    status: str = ""  # run_ended: ticket status; state_changed: the state left
    at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["options"] = list(self.options)
        return out

    @classmethod
    def from_dict(cls, data: object) -> WorkEvent | None:
        """A WorkEvent from a wire dict; None for anything malformed."""
        if not isinstance(data, dict) or data.get("kind") not in KINDS:
            return None
        if not isinstance(data.get("ticket"), str):
            return None
        values: dict[str, Any] = {}
        for f in fields(cls):
            if f.name not in data:
                continue
            value = _field(f.name, data[f.name])
            if value is _BAD:
                return None
            values[f.name] = value
        return cls(**values)

    def key(self) -> tuple[object, ...]:
        """Two events with one key report the same fact (pushed and polled)."""
        return (
            self.kind,
            self.state,
            self.visit,
            self.step,
            self.round,
            self.attempt,
            self.finding,
            self.status if self.kind in ("run_ended", "state_changed") else "",
        )


_BAD = object()
_INTS = frozenset({"round", "attempt", "visit"})
_FLOATS = frozenset({"at"})


def _int_field(value: object) -> object:
    ok = isinstance(value, int) and not isinstance(value, bool)
    return value if ok else _BAD


def _float_field(value: object) -> object:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return _BAD
    return float(value)


def _options_field(value: object) -> object:
    if not isinstance(value, list | tuple):
        return _BAD
    if not all(isinstance(v, str) for v in value):
        return _BAD
    return tuple(value)


def _field(name: str, value: object) -> object:
    if name in _INTS:
        return _int_field(value)
    if name == "cost_usd" and value is None:
        return None
    if name in _FLOATS or name == "cost_usd":
        return _float_field(value)
    if name == "options":
        return _options_field(value)
    if not isinstance(value, str):
        return _BAD
    return _cut(value) if name == "text" else value


def split_step(step: str) -> tuple[str, str]:
    """`dev@2/implement` -> ("dev", "implement"); a plain path -> ("", path)."""
    state, _, path = split_visit(step)
    return state, path


def split_visit(step: str) -> tuple[str, int, str]:
    """`dev@2/implement` -> ("dev", 2, "implement"); plain -> ("", 0, step)."""
    parts = split_artifact_step(step)
    return parts if parts is not None else ("", 0, step)


# A `mark_pr_ready` step where it runs: (state, pipeline path); the state
# is "" in a plain `steps:` workflow.
Ready = frozenset[tuple[str, str]]


def _mark_ready_paths(
    steps: list[Any] | None, prefix: str, state: str, out: set[tuple[str, str]]
) -> None:
    for step in steps or ():
        path = f"{prefix}{step.name}"  # as engine.node names it
        if isinstance(step, MarkPrReady):
            out.add((state, path))
        inner = f"{path}/" if path else ""
        _mark_ready_paths(getattr(step, "steps", None), inner, state, out)
        _mark_ready_paths(getattr(step, "parallel", None), inner, state, out)


def pr_ready_steps(model: Workflow) -> Ready:
    """Where the `mark_pr_ready` steps run, in `steps:` and every state."""
    out: set[tuple[str, str]] = set()
    if model.states is None:
        _mark_ready_paths(model.steps, "", "", out)
    for name in model.states or {}:
        pipeline = state_pipeline(model, name)
        if pipeline is not None:
            _mark_ready_paths(pipeline.steps, "", name, out)
    return frozenset(out)


def _marked_ready(ticket: str, meta: ArtifactMeta, where: tuple, ready: Ready) -> bool:
    """A `mark_pr_ready` that passed on a forge. A local ticket has no forge:
    its action records a skip as `pass`, and no PR exists."""
    if ticket.startswith("local:"):
        return False
    return meta.kind == "action" and meta.outcome == "pass" and where in ready


def _state_record(ticket: str, meta: ArtifactMeta) -> list[WorkEvent]:
    move = meta.state_move
    if move is None:
        return []
    out = [
        WorkEvent(
            ticket,
            "state_changed",
            workflow=meta.workflow,
            state=move.to,
            status=move.from_ or "",
            text=f"by {move.by}",
        )
    ]
    if move.capped:
        out.append(
            WorkEvent(
                ticket,
                "exhausted",
                workflow=meta.workflow,
                state=move.to,
                text="cycle cap reached",
            )
        )
    return out


def from_artifact(ticket: str, meta: ArtifactMeta, ready: Ready) -> list[WorkEvent]:
    """The events one stored artifact stands for."""
    if meta.kind == "restart":
        return []
    if meta.kind == "state":
        return _state_record(ticket, meta)
    state, visit, step = split_visit(meta.step)
    base: dict[str, Any] = {
        "workflow": meta.workflow,
        "state": state,
        "visit": visit,
        "step": step,
        "round": meta.round,
        "attempt": meta.attempt,
    }
    out = [
        WorkEvent(
            ticket,
            "step_finished",
            outcome=meta.outcome,
            cost_usd=meta.cost_usd,
            text=_cut(meta.error_kind),
            **base,
        )
    ]
    if meta.outcome == "needs_input":
        out.append(
            WorkEvent(
                ticket,
                "question",
                text=_cut(meta.question),
                options=tuple(meta.options),
                **base,
            )
        )
    for f in meta.findings:
        if f.needs_decision and f.status == "open":
            body = f"[{f.severity}] {f.path}: {f.body}"
            out.append(
                WorkEvent(ticket, "decision", finding=f.id, text=_cut(body), **base)
            )
    if _marked_ready(ticket, meta, (state, step), ready):
        out.append(WorkEvent(ticket, "pr_ready", **base))
    return out


def started(
    ticket: str,
    workflow: str,
    state: str,
    before: frozenset[str],
    now: frozenset[str],
    visit: int = 0,
) -> list[WorkEvent]:
    """A `step_started` for each step running now that was not before.
    Steps of a states run are full keys (`dev@2/implement`) or paths
    relative to `state`'s `visit`."""
    out = []
    for full in sorted(now - before):
        own, at, step = split_visit(full)
        out.append(
            WorkEvent(
                ticket,
                "step_started",
                workflow=workflow,
                state=own or state,
                visit=at if own else visit,
                step=step,
            )
        )
    return out


@dataclass(frozen=True)
class Snapshot:
    """What a watcher sees of a ticket at one time."""

    status: str
    state: str
    held: bool  # a live claim (a runner or a chat's take)
    running: frozenset[str]  # the runner's claim step, split on ", "
    metas: tuple[ArtifactMeta, ...]
    workflow: str = ""


def diff(
    ticket: str, before: Snapshot, after: Snapshot, ready: Ready
) -> list[WorkEvent]:
    """The events between two snapshots of one ticket."""
    seen = {m.key for m in before.metas}
    fresh = sorted(
        (m for m in after.metas if m.key not in seen), key=lambda m: m.created
    )
    out: list[WorkEvent] = []
    for meta in fresh:
        out.extend(from_artifact(ticket, meta, ready))
    if after.held:
        out.extend(
            started(ticket, after.workflow, after.state, before.running, after.running)
        )
    if before.held and not after.held:
        out.append(
            WorkEvent(
                ticket,
                "run_ended",
                workflow=after.workflow,
                state=after.state,
                status=after.status,
            )
        )
    return out
