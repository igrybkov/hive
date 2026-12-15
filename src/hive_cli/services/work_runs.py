"""Runs as local files see them: rows for the status board, and badges,
local tickets and a workflow choice for the worktree picker.

Local files only: the ticket folder, claim files, run folders and a forge
store's mirror in a worktree, plus runner stop sockets. Never the network.
One artifacts read per ticket with a run folder, nothing for the rest.
Module-level imports stay light: the board and the picker import this
before their first paint; the reads import what they need when they run.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

IN_FLIGHT = frozenset({"in-progress", "needs-input", "needs-human"})
_STATUSES = frozenset({"ready", "done", "failed", *IN_FLIGHT})


@dataclass(frozen=True)
class RunRow:
    ticket: str
    title: str = ""
    workflow: str = ""
    state: str = ""
    step: str = ""
    round: int = 0
    outcome: str = ""
    cost_usd: float = 0.0
    status: str = ""
    question: str = ""
    running: bool = False


def _pending(metas: list[Any], answers: dict) -> Any | None:
    """The newest question's artifact meta nobody answered yet."""
    asked = [m for m in metas if m.outcome == "needs_input" and m.key not in answers]
    return max(asked, key=lambda m: m.created, default=None)


def _pending_question(metas: list[Any], answers: dict) -> str:
    """The newest question nobody answered yet."""
    latest = _pending(metas, answers)
    return (latest.question or "") if latest else ""


def _state_of(ticket: Any) -> str:
    """A `states:` ticket's state; a plain ticket's `state` is its status."""
    state = ticket.state or ""
    return "" if state in _STATUSES else state


def _row(ticket: Any, run_dir: Path, running: bool) -> RunRow:
    from ..work.artifacts import RECORD_KINDS
    from ..work.events import split_step
    from . import work_local

    store = work_local.LocalStore(run_dir)
    metas = [a.meta for a in store.all()]
    steps = [m for m in metas if m.kind not in RECORD_KINDS]
    last = max(steps, key=lambda m: m.created, default=None)
    state, step = split_step(last.step) if last else ("", "")
    question = ""
    if ticket.status == "needs-input":
        question = _pending_question(steps, store.answers())
    return RunRow(
        ticket=ticket.ref,
        title=ticket.title,
        workflow=ticket.workflow or (last.workflow if last else ""),
        state=_state_of(ticket) or state,
        step=step,
        round=last.round if last else 0,
        outcome=last.outcome if last else "",
        cost_usd=sum(m.cost_usd or 0.0 for m in metas),
        status=ticket.status,
        question=question,
        running=running,
    )


def in_flight(main_repo: Path) -> list[RunRow]:
    """Local tickets in flight: an in-flight status, or a live claim."""
    from ..core.errors import HiveError
    from . import work_chat, work_sources

    try:
        root, tickets = work_sources.local_sources(main_repo)
        found = tickets.list()
    except HiveError:
        return []
    rows = []
    for ticket in found:
        claims = tickets.claims(ticket.id)
        claim = claims.read()
        live = claim is not None and not claims.stale(claim)
        if ticket.status not in IN_FLIGHT and not live:
            continue
        running = live and not work_chat.is_chat(claim)
        rows.append(_row(ticket, root / "runs" / ticket.id, running))
    return rows


# ---------------------------------------------------------------------------
# The worktree picker: badges, local tickets, branch -> ticket
# ---------------------------------------------------------------------------

GH_BRANCH = re.compile(r"^gh-(\d+)-")
MARKERS = ("running", "in-chat", "needs-input", "needs-human", "failed", "pr-ready")
_LOCAL_MARKED = {"needs-input", "needs-human", "failed"}


@dataclass(frozen=True)
class RunBadge:
    ref: str
    workflow: str = ""
    state: str = ""
    step: str = ""
    marker: str = ""  # one of MARKERS or ""
    runner: bool = False  # a live runner holds it: "stop" is offered
    question: str = ""  # the pending question (needs-input)
    options: tuple[str, ...] = ()
    question_step: str = ""  # its pipeline path: `hive work answer --step`
    has_session: bool = False  # an artifact names a session: "attach" is offered


@dataclass(frozen=True)
class TicketEntry:
    """A local ticket for the picker's issue section."""

    ref: str
    id: str
    title: str
    prefix: str  # what its branches start with
    status: str


def ref_of_branch(
    branch: str, origin: str | None, prefixes: Sequence[tuple[str, str]]
) -> str | None:
    """`gh-<n>-…` is origin's issue n (None without an origin); else the
    ticket whose branch prefix the branch starts with. Prefixes end in `-`,
    so `local-1-` never matches `local-12-…`."""
    if match := GH_BRANCH.match(branch):
        return f"gh:{origin}#{match[1]}" if origin else None
    return next((ref for prefix, ref in prefixes if branch.startswith(prefix)), None)


def local_prefixes(tickets: Iterable[Any]) -> tuple[tuple[str, str], ...]:
    """(branch prefix, ref) of each local ticket."""
    from ..work import render

    return tuple((render.branch_prefix("local", t.id), t.ref) for t in tickets)


@dataclass(frozen=True)
class PickerRuns:
    origin: str | None  # canonical "owner/repo", or None
    prefixes: tuple[tuple[str, str], ...]  # (branch prefix, ref), local tickets
    badges: Mapping[str, RunBadge]  # key: ref.casefold()
    tickets: tuple[TicketEntry, ...]  # local tickets not done, in id order

    def ref_of(self, branch: str) -> str | None:
        return ref_of_branch(branch, self.origin, self.prefixes)

    def badge(self, ref: str | None) -> RunBadge | None:
        return self.badges.get(ref.casefold()) if ref else None


@dataclass(frozen=True)
class _Facts:
    """What a run folder says, newest step first."""

    metas: tuple[Any, ...] = ()
    workflow: str = ""
    state: str = ""
    step: str = ""
    outcome: str = ""
    question: Any | None = None  # the pending question's meta
    has_session: bool = False


def _unresumed(steps: list[Any], answers: dict) -> Any | None:
    """A GitHub ticket's pending question: its answer is an issue comment,
    not a file here, so a question counts until its step writes a newer
    artifact (the step resumed with the answer)."""
    newest: dict[str, str] = {}
    for m in steps:
        newest[m.step] = max(newest.get(m.step, ""), m.created)
    open_ = [m for m in steps if m.created >= newest[m.step]]
    return _pending(open_, answers)


def _store_facts(run_dir: Path, github: bool = False) -> _Facts:
    from ..work.artifacts import RECORD_KINDS
    from ..work.events import split_step
    from . import work_local

    store = work_local.LocalStore(run_dir)
    metas = tuple(a.meta for a in store.all())
    steps = [m for m in metas if m.kind not in RECORD_KINDS]
    last = max(steps, key=lambda m: m.created, default=None)
    if last is None:
        return _Facts(metas)
    state, step = split_step(last.step)
    return _Facts(
        metas=metas,
        workflow=last.workflow,
        state=state,
        step=step,
        outcome=last.outcome,
        question=(_unresumed if github else _pending)(steps, store.answers()),
        has_session=any(m.session_id and m.agent for m in metas),
    )


def _marker_local(status: str, live: bool, chat: bool) -> str:
    if live:
        return "in-chat" if chat else "running"
    return status if status in _LOCAL_MARKED else ""


def _question(facts: _Facts) -> dict[str, Any]:
    """The pending question's RunBadge fields. `--step` takes the path in
    the state's pipeline (`review`), not the stored `dev@1/review`."""
    from ..work.events import split_step

    q = facts.question
    if q is None:
        return {}
    return {
        "question": q.question or "",
        "options": tuple(q.options),
        "question_step": split_step(q.step)[1],
    }


def _claim_where(claim: Any) -> tuple[str, str]:
    """(state, steps) a live claim names: a runner's running pipeline paths
    (`a, b`), or a chat's `<state>@<visit>/<path>`; nothing while it starts."""
    from ..work.events import split_step

    where = [split_step(s) for s in claim.step.split(", ") if s and s != "start"]
    state = next((st for st, _ in where if st), "")
    return state, ", ".join(path for _, path in where)


def _local_badge(ticket: Any, claims: Any, run_dir: Path) -> RunBadge | None:
    from . import work_chat

    claim = claims.read()
    live = claim is not None and not claims.stale(claim)
    chat = live and work_chat.is_chat(claim)
    marker = _marker_local(ticket.status, live, chat)
    facts = _store_facts(run_dir)
    if not marker and not facts.metas:
        return None
    # A live run is where its claim says, not where its last artifact was.
    state, step = _claim_where(claim) if live else (facts.state, facts.step)
    return RunBadge(
        ref=ticket.ref,
        workflow=ticket.workflow or facts.workflow,
        state=_state_of(ticket) or state or (facts.state if live else ""),
        step=step,
        marker=marker,
        runner=marker == "running",
        has_session=facts.has_session,
        **(_question(facts) if marker == "needs-input" else {}),
    )


def _local_view(
    root: Path, found: list[Any], cancel: threading.Event
) -> tuple[dict[str, RunBadge], list[TicketEntry]] | None:
    """Badges and entries of local tickets; None when cancelled. A ticket
    with no run folder has no claim and no artifacts: no reads."""
    from ..work import render
    from . import work_local

    tickets = work_local.LocalTickets(root / "tickets")
    badges: dict[str, RunBadge] = {}
    entries: list[TicketEntry] = []
    for ticket in found:
        if cancel.is_set():
            return None
        if ticket.status != "done":
            prefix = render.branch_prefix("local", ticket.id)
            entries.append(
                TicketEntry(ticket.ref, ticket.id, ticket.title, prefix, ticket.status)
            )
        run_dir = root / "runs" / ticket.id
        if not run_dir.is_dir():
            continue
        badge = _local_badge(ticket, tickets.claims(ticket.id), run_dir)
        if badge is not None:
            badges[ticket.ref.casefold()] = badge
    return badges, entries


def _ready_steps(name: str, main_repo: Path, cache: dict[str, frozenset]) -> frozenset:
    """Where workflow `name`'s `mark_pr_ready` steps run, from its file
    alone (no ticket read); empty when it does not load."""
    if name not in cache:
        cache[name] = frozenset()
        try:
            from ..work import events, lookup, validate

            source = lookup.find(name, main_repo)
            loaded = (
                validate.load_workflow(source, repo_root=main_repo) if source else None
            )
            if loaded is not None and loaded.model is not None:
                cache[name] = events.pr_ready_steps(loaded.model)
        except Exception:  # noqa: BLE001 - only the PR-ready marker needs it
            pass
    return cache[name]


def _pr_ready(facts: _Facts, ready: frozenset) -> bool:
    from ..work.events import split_step

    return any(
        m.kind == "action" and m.outcome == "pass" and split_step(m.step) in ready
        for m in facts.metas
    )


def _marker_github(facts: _Facts, ready: frozenset, running: bool) -> str:
    if running:
        return "running"
    if facts.question is not None:
        return "needs-input"
    if facts.outcome in ("fail", "error"):
        return "failed"
    return "pr-ready" if _pr_ready(facts, ready) else ""


def _github_badge(
    ref: str, run_dir: Path, main_repo: Path, running: bool, cache: dict
) -> RunBadge | None:
    facts = _store_facts(run_dir, github=True)
    if not facts.metas and not running:
        return None
    ready = (
        _ready_steps(facts.workflow, main_repo, cache)
        if facts.workflow
        else frozenset()
    )
    marker = _marker_github(facts, ready, running)
    return RunBadge(
        ref=ref,
        workflow=facts.workflow,
        state=facts.state,
        step=facts.step,
        marker=marker,
        runner=running,
        has_session=facts.has_session,
        **(_question(facts) if marker == "needs-input" else {}),
    )


def _github_dirs(
    root: Path, backend: str, worktrees: Sequence[tuple[str, Path]], main_repo: Path
) -> tuple[str | None, dict[str, Path]]:
    """(origin, ref -> folder with its artifacts as files). origin is read
    (one git spawn) only when a GitHub run may be there."""
    from . import work_sources

    if backend == "forge":
        mirrors = {
            m[1]: path / work_sources.MIRROR
            for branch, path in worktrees
            if (m := GH_BRANCH.match(branch)) and (path / work_sources.MIRROR).is_dir()
        }
        if not mirrors:
            return None, {}
        origin = work_sources.origin_repo(main_repo)
        return origin, {
            f"gh:{origin}#{n}": d for n, d in mirrors.items()
        } if origin else {}
    runs = root / "runs"
    if not runs.is_dir() or not any(runs.glob("gh-*")):
        return None, {}
    origin = work_sources.origin_repo(main_repo)
    if not origin:
        return None, {}
    found = {}
    for folder in runs.glob(f"gh-{work_sources.repo_key(origin)}-*"):
        number = folder.name.rpartition("-")[2]
        if number.isdigit() and folder.is_dir():
            found[f"gh:{origin}#{number}"] = folder
    return origin, found


def _github_badges(
    main_repo: Path, dirs: dict[str, Path], cancel: threading.Event
) -> dict[str, RunBadge] | None:
    from . import work_stops

    if not dirs:
        return {}
    runners = work_stops.local_runners(cancel)
    cache: dict[str, frozenset] = {}
    badges: dict[str, RunBadge] = {}
    for ref, run_dir in sorted(dirs.items()):
        if cancel.is_set():
            return None
        badge = _github_badge(ref, run_dir, main_repo, ref.casefold() in runners, cache)
        if badge is not None:
            badges[ref.casefold()] = badge
    return badges


def picker_view(
    main_repo: Path, worktrees: Sequence[tuple[str, Path]], cancel: threading.Event
) -> PickerRuns | None:
    """Badges and local tickets for the worktree picker. `worktrees`:
    (branch, path) of each worktree (a forge store's mirror sits in it).
    None: no work config, a broken one, nothing to show, or cancelled.
    Local files, runner sockets, and one git spawn when a GitHub run may be
    there."""
    from ..config import get_settings
    from ..core.errors import HiveError
    from . import work_local

    try:
        cfg = get_settings().work.checked()
        root = work_local.work_root(main_repo, cfg.artifacts.local_dir)
        found = work_local.LocalTickets(root / "tickets").list()
        local = _local_view(root, found, cancel)
        if local is None:
            return None
        origin, dirs = _github_dirs(root, cfg.artifacts.backend, worktrees, main_repo)
        github = _github_badges(main_repo, dirs, cancel)
    except HiveError, OSError:
        return None
    if github is None or cancel.is_set():
        return None
    badges, entries = local
    if not (badges or github or entries):
        return None
    return PickerRuns(
        origin=origin,
        prefixes=local_prefixes(found),
        badges={**badges, **github},
        tickets=tuple(entries),
    )


# ---------------------------------------------------------------------------
# The workflow a new run starts with
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkflowChoice:
    default: str  # "": decided at start (a GitHub issue's labels are not read here)
    reason: str
    names: tuple[str, ...] = field(default=())
    fixed: bool = False  # the run chose one already, or there is one: no list


def workflow_choice(ref: str, main_repo: Path, ran: str = "") -> WorkflowChoice:
    """The workflow `hive work <ref>` would start with, and the others the
    user may pick instead. `ran`: the workflow its artifacts name. Reads
    local files only."""
    from ..config import get_settings
    from ..work import lookup
    from . import work_sources

    names = tuple(lookup.list_all(main_repo))
    if ref.startswith("local:"):
        _, tickets = work_sources.local_sources(main_repo)
        ticket = tickets.get(ref.removeprefix("local:"))
        if ticket.workflow or ran:
            return WorkflowChoice(
                ticket.workflow or ran, "its run started with it", names, True
            )
        by_label = get_settings().work.checked().workflow_by_label
        choice = lookup.choose(None, ticket.labels, by_label)
        return WorkflowChoice(choice.name, choice.reason, names, len(names) <= 1)
    if ran:
        return WorkflowChoice(ran, "its run started with it", names, True)
    return WorkflowChoice("", "by the issue's labels", names, len(names) <= 1)
