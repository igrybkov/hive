"""The small `hive work` commands: done, ask, findings, show, status,
dismiss, undismiss.

`done` and `ask` run inside an agent step. It never touches the store: it checks its
input and leaves a note in the worktree outbox (`HIVE_WORK_OUTBOX`). The
runner reads the note after the agent exits and builds the artifact. So the
call works the same inside Codex's sandbox, and agents never write
frontmatter. `dismiss` and `undismiss` are a person's: they set one current
finding aside and take that back, with a record beside its artifact
(work_dismiss), or on its review thread (forge store: work_github_dismiss).
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from ..config import runtime
from ..core.errors import HiveError
from ..work import issues, states, yamlpos
from ..work.artifacts import RECORD_KINDS, Artifact, Finding, FindingInput
from ..work.ports import Ticket
from . import work_dismiss, work_local

_FINDINGS = TypeAdapter(list[FindingInput])


def _need_step() -> runtime.RuntimeSettings:
    rt = runtime.RuntimeSettings()
    if not (rt.work_outbox and rt.work_step):
        raise HiveError(
            "not inside a hive work step (HIVE_WORK_OUTBOX is not set)",
            hint="agents call this; the runner sets the step context "
            "(a chat session that took a state passes --ticket and --take to done)",
        )
    return rt


def read_findings(path: Path) -> list[Finding]:
    """Parse a findings file (YAML or JSON). Errors carry file:line:col, so
    the agent can fix the file and call again."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HiveError(f"cannot read findings file {path}: {exc.strerror}") from exc
    try:
        located = yamlpos.load(text)
    except yamlpos.YamlSyntaxError as exc:
        raise HiveError(f"{path}: {exc}") from exc
    data = located.data if located.data is not None else []
    try:
        items = _FINDINGS.validate_python(data)
    except ValidationError as exc:
        found = issues.from_validation_error(
            exc, located, path, item_model=FindingInput
        )
        details = "\n".join(i.format() for i in found)
        raise HiveError(f"invalid findings:\n{details}") from exc
    taken = {f.id for f in items if f.id}
    out, n = [], 0
    for item in items:
        fid = item.id
        while not fid:
            n += 1
            fid = f"F{n}" if f"F{n}" not in taken else None
        out.append(Finding(**{**item.model_dump(), "id": fid}))
    return out


@dataclass(frozen=True)
class DoneNote:
    path: Path
    verdict: str
    findings: int


def done(
    verdict: Literal["pass", "fail"],
    summary_file: Path | None = None,
    findings_file: Path | None = None,
    move: str | None = None,
) -> DoneNote:
    """`move`: the next state an agent state with `moves:` picks (the runner
    checks it against the list)."""
    rt = _need_step()
    if move is not None and not move.strip():
        raise HiveError("--move needs a state name")
    findings = read_findings(findings_file) if findings_file else []
    summary = ""
    if summary_file:
        try:
            summary = summary_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise HiveError(f"cannot read summary {summary_file}: {exc.strerror}")
    note = {
        "verdict": verdict,
        "summary": summary,
        "findings": [f.model_dump(exclude_none=True) for f in findings],
    }
    if move:
        note["move"] = move.strip()
    out = _write_note(rt, note)
    return DoneNote(out, verdict, len(findings))


def ask(question: str, options: list[str] | None = None) -> Path:
    """End the step as `needs_input`: the run pauses until
    `hive work answer` resumes this session with the answer."""
    if runtime.RuntimeSettings().take_id:  # fresh, like _need_step
        raise HiveError(
            "this step runs in a pane with the user present: ask them directly "
            "in this chat, not with `hive work ask`"
        )
    rt = _need_step()
    if not question.strip():
        raise HiveError("the question is empty")
    note = {
        "verdict": "ask",
        "question": question.strip(),
        "options": [o.strip() for o in options or [] if o.strip()],
    }
    return _write_note(rt, note)


def _write_note(rt: runtime.RuntimeSettings, note: dict) -> Path:
    note = {
        **note,
        "step": rt.work_step,
        "round": rt.work_round,
        "attempt": rt.work_attempt,
    }
    out = Path(rt.work_outbox)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(note, indent=2), encoding="utf-8")
    tmp.replace(out)  # a second call replaces the first: the agent may retry
    return out


# ---------------------------------------------------------------------------
# Reading a run
# ---------------------------------------------------------------------------


def latest_per_step(found: list[Artifact]) -> dict[str, Artifact]:
    latest: dict[str, Artifact] = {}
    order = sorted(found, key=lambda a: (a.meta.epoch, a.meta.round, a.meta.attempt))
    for item in order:
        if item.meta.kind not in RECORD_KINDS:
            latest[item.meta.step] = item
    return latest


def current_findings(found: list[Artifact]) -> list[tuple[str, Finding]]:
    """Each step's latest artifact holds that step's current findings; in a
    `states:` run, only the newest visit of each state counts (`show` keeps
    the history)."""
    newest = states.last_visits(a.meta for a in found)

    def counts(step: str) -> bool:
        split = states.split_artifact_step(step)
        return split is None or split[1] == newest[split[0]]

    return [
        (step, f)
        for step, art in sorted(latest_per_step(found).items())
        if counts(step)
        for f in art.meta.findings
    ]


def filter_findings(
    items: list[tuple[str, Finding]],
    severity: str | None = None,
    status: str | None = None,
) -> list[tuple[str, Finding]]:
    order = ("nit", "minor", "major", "critical")
    floor = order.index(severity) if severity else 0
    return [
        (step, f)
        for step, f in items
        if order.index(f.severity) >= floor and (status is None or f.status == status)
    ]


def run_dir_for(ticket: str | None, main_repo: Path | None) -> Path:
    """The run folder: from the step context, or from a ticket ref."""
    rt = runtime.RuntimeSettings()
    if ticket is None and rt.work_dir:
        return Path(rt.work_dir)
    ref = ticket or rt.work_ticket
    if not ref:
        raise HiveError(
            "which ticket? pass one (local:<id>), or run inside a hive work step"
        )
    if main_repo is None:
        raise HiveError("not inside a git repository")
    if ref.startswith(("gh:", "#", "gitea:")):  # a bare id stays a local ticket
        from . import work_sources  # forge refs only: keep `done` light

        return work_sources.run_dir_of(ref, main_repo)
    from ..config import get_settings

    cfg = get_settings().work.checked()
    root = work_local.work_root(main_repo, cfg.artifacts.local_dir)
    ticket_id = ref.removeprefix("local:")
    return root / "runs" / ticket_id


def synced_run_dir(ticket: str | None, main_repo: Path | None) -> Path:
    """run_dir_for, first copying the bucket's artifacts into the run
    folder when a ticket is named, the s3 store is set and this shell holds
    the S3 keys (a runner's shell; steps never get them). Read only: no
    probe, no write."""
    run_dir = run_dir_for(ticket, main_repo)
    if ticket is not None:
        _sync_from_bucket(run_dir, os.environ)
    return run_dir


def _sync_from_bucket(run_dir: Path, env: Mapping[str, str]) -> None:
    from ..config import get_settings
    from . import work_s3  # s3 users only: keep `done` light

    store = get_settings().work.checked().artifacts
    if store.backend != "s3" or store.s3 is None or not work_s3.has_keys(env):
        return
    client = work_s3.make_client(store.s3, env)
    s3 = work_s3.S3Store(client, store.s3, run_dir.name, run_dir)
    s3.check_mirror()  # a folder from another store: refuse, as a run does
    s3.all()


def artifacts(run_dir: Path) -> list[Artifact]:
    return work_local.LocalStore(run_dir).all()


def answers(run_dir: Path) -> dict[tuple[str, int, int], str]:
    """The answers `hive work answer` recorded, by (step, round, attempt)."""
    return work_local.LocalStore(run_dir).answers()


def ticket_state(ticket: Ticket, found: list[Artifact]) -> str:
    """A states ticket's state ("" for a steps workflow): its run has state
    records."""
    states = any(a.meta.kind == "state" for a in found)
    return (ticket.state or "") if states else ""


def show_state(ref: str, main_repo: Path | None) -> str:
    """The state of a local ticket for `hive work show` ("" when none)."""
    if main_repo is None or not ref.startswith("local:"):
        return ""
    run_dir = run_dir_for(ref, main_repo)
    tickets = work_local.LocalTickets(run_dir.parent.parent / "tickets")
    try:
        ticket = tickets.get(ref.removeprefix("local:"))
    except HiveError:
        return ""
    return ticket_state(ticket, artifacts(run_dir))


@dataclass(frozen=True)
class RunRow:
    ticket: str
    title: str
    status: str
    steps: int
    last_step: str
    last_outcome: str
    cost_usd: float
    claimed_by: str | None
    state: str = ""  # a states workflow: the ticket's state


@dataclass
class WorkflowSummary:
    """What one workflow cost and how its runs ended, to compare workflows.

    rounds: the highest round each run reached, summed (rounds / runs is the
    average). outcomes: how many runs are in each ticket status; a run that
    moved on to another workflow counts as "switched" here, since the
    ticket's status belongs to the workflow it moved to.
    """

    workflow: str
    runs: int = 0
    rounds: int = 0
    steps: int = 0
    outcomes: dict[str, int] = field(default_factory=dict)
    cost_usd: float = 0.0
    premium_requests: float = 0.0
    tokens: dict[str, int] = field(default_factory=dict)

    def add(self, ticket_status: str, found: list[Artifact]) -> None:
        self.runs += 1
        self.rounds += max(a.meta.round for a in found)
        self.steps += len(found)
        self.outcomes[ticket_status] = self.outcomes.get(ticket_status, 0) + 1
        for a in found:
            self.cost_usd += a.meta.cost_usd or 0.0
            self.premium_requests += a.meta.premium_requests or 0.0
            for key, value in a.meta.tokens.items():
                self.tokens[key] = self.tokens.get(key, 0) + value


def workflow_summaries(
    runs: list[tuple[str, list[Artifact]]],
) -> list[WorkflowSummary]:
    """Per workflow, from each run's (ticket status, artifacts). A run that
    switched workflows counts once under each, with that workflow's steps."""
    out: dict[str, WorkflowSummary] = {}
    for ticket_status, found in runs:
        by_workflow: dict[str, list[Artifact]] = {}
        for a in found:
            by_workflow.setdefault(a.meta.workflow, []).append(a)
        latest = max(found, key=lambda a: a.meta.created).meta.workflow if found else ""
        for name, items in by_workflow.items():
            ended = ticket_status if name == latest else "switched"
            out.setdefault(name, WorkflowSummary(name)).add(ended, items)
    return [out[name] for name in sorted(out)]


@dataclass(frozen=True)
class WorkStatus:
    runs: list[RunRow]
    workflows: list[WorkflowSummary]


def status(main_repo: Path) -> WorkStatus:
    from ..config import get_settings

    cfg = get_settings().work.checked()
    root = work_local.work_root(main_repo, cfg.artifacts.local_dir)
    tickets = work_local.LocalTickets(root / "tickets")
    rows, runs = [], []
    for ticket in tickets.list():
        run_dir = root / "runs" / ticket.id
        if not run_dir.is_dir():
            continue
        every = artifacts(run_dir)
        found = [a for a in every if a.meta.kind not in RECORD_KINDS]
        runs.append((ticket.status, found))
        last = max(found, key=lambda a: a.meta.created, default=None)
        claim = tickets.claims(ticket.id).read()
        rows.append(
            RunRow(
                ticket=ticket.ref,
                title=ticket.title,
                status=ticket.status,
                steps=len(found),
                last_step=last.meta.step if last else "",
                last_outcome=last.meta.outcome if last else "",
                cost_usd=sum(a.meta.cost_usd or 0 for a in found),
                claimed_by=claim.owner if claim else None,
                state=ticket_state(ticket, every),
            )
        )
    return WorkStatus(rows, workflow_summaries(runs))


# ---------------------------------------------------------------------------
# Dismiss
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Dismissed:
    ref: str  # the ticket, always with its prefix (local:N, #N, gh:..., gitea:...)
    step: str
    round: int
    attempt: int
    finding: Finding


def dismiss(
    ref: str,
    finding_id: str,
    main_repo: Path,
    *,
    step: str | None = None,
    reason: str = "",
) -> Dismissed:
    """Set one open current finding aside: a write-once record beside its
    artifact, or its review thread resolved (forge store). Only each step's
    latest artifact counts (current_findings), so a re-review that reports
    the problem again makes a new finding. The run does not continue here;
    its next `advance` reads the dismissal."""
    store, done = _pick_current(ref, finding_id, main_repo, step, "dismiss")
    what, finding = f"{finding_id} of {done.step}", done.finding
    if finding.status != "open":
        raise HiveError(f"{what} is {finding.status} already")
    key = (done.step, done.round, done.attempt)
    text = work_dismiss.record(finding.id, reason, _now())
    try:
        if isinstance(store, work_local.LocalStore):
            work_dismiss.put_local(store.run_dir, key, finding.id, text)
        else:
            store.dismiss(key, finding.id, text)
    except FileExistsError:
        raise HiveError(f"{what} is dismissed already") from None
    return done


def undismiss(
    ref: str, finding_id: str, main_repo: Path, *, step: str | None = None
) -> Dismissed:
    """Undo a person's dismissal of a current finding: it is open again.
    Local: its record is deleted; s3: a newer record; forge: the review
    thread is opened again."""
    store, done = _pick_current(ref, finding_id, main_repo, step, "undismiss")
    what, finding = f"{finding_id} of {done.step}", done.finding
    if finding.status != "dismissed":
        raise HiveError(f"{what} is not dismissed (it is {finding.status})")
    key = (done.step, done.round, done.attempt)
    try:
        if isinstance(store, work_local.LocalStore):
            work_dismiss.delete_local(store.run_dir, key, finding.id)
        else:
            text = work_dismiss.record(finding.id, "", _now())
            store.undismiss(key, finding.id, text)
    except FileNotFoundError:  # the step itself reported it as dismissed
        raise HiveError(f"{what} was not dismissed with hive work dismiss") from None
    except FileExistsError:
        raise HiveError(
            f"the dismissals of {done.step} changed meanwhile; run it again"
        ) from None
    return done


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _pick_current(
    ref: str, finding_id: str, main_repo: Path, step: str | None, command: str
) -> tuple[Any, Dismissed]:
    """The ticket's store and the current finding `command` is about."""
    rt = runtime.RuntimeSettings()
    if rt.work_outbox or rt.work_step or rt.take_id:  # agent, shell or pane step
        raise HiveError(
            f"hive work {command} is a person's call, not a step's",
            hint="ask the user with `hive work ask` instead",
        )
    ref = _dismiss_ref(ref)
    store = _dismiss_store(ref, main_repo)
    found = store.all()
    where, finding = _pick_finding(current_findings(found), finding_id, step)
    key = latest_per_step(found)[where].meta.key
    return store, Dismissed(ref, *key, finding)


def _dismiss_ref(ref: str) -> str:
    """The ticket, named without doubt. A bare number is refused: `hive
    work findings N` reads local:N while `hive work N` runs GitHub's #N,
    so a dismissal must never guess which one the finding came from."""
    ref = ref.strip()
    if ref.isdigit():
        raise HiveError(
            f"which ticket is {ref}? name it local:{ref} or '#{ref}'",
            hint=f"`hive work findings {ref}` reads local:{ref}, "
            f"`hive work {ref}` runs GitHub issue #{ref}",
        )
    if not ref.startswith(("local:", "gh:", "#", "gitea:")):
        raise HiveError(
            f"not a ticket reference: {ref!r}",
            hint="use local:<id>, '#N', gh:owner/repo#N or gitea:owner/repo#N",
        )
    return ref


def _dismiss_store(ref: str, main_repo: Path):
    """The ticket's store: local, s3 (probed, with this shell's keys), or a
    GitHub ticket's forge store."""
    from ..config import get_settings

    cfg = get_settings().work.checked().artifacts
    if cfg.backend == "forge":
        if not ref.startswith(("gh:", "#")):
            raise HiveError(
                "hive work dismiss needs a GitHub ticket on the forge store",
                hint="local and Gitea tickets keep their artifacts in the run "
                "folder: use backend local or s3",
            )
        from . import work_github_dismiss  # forge users only

        return work_github_dismiss.open_store(ref, main_repo)
    run_dir = run_dir_for(ref, main_repo)
    if cfg.backend == "s3" and cfg.s3 is not None:
        from . import work_s3  # s3 users only

        return work_s3.open_store(cfg.s3, run_dir.name, run_dir, os.environ)
    return work_local.LocalStore(run_dir)


def _pick_finding(
    items: list[tuple[str, Finding]], finding_id: str, step: str | None
) -> tuple[str, Finding]:
    match = [(s, f) for s, f in items if f.id == finding_id and step in (None, s)]
    if not match:
        ids = ", ".join(f"{f.id} [{s}]" for s, f in items) or "none"
        where = f" in {step}" if step else ""
        raise HiveError(
            f"no current finding {finding_id}{where} (current: {ids})",
            hint="`hive work findings <ticket>` lists them",
        )
    if len(match) > 1:
        steps = ", ".join(s for s, _ in match)
        raise HiveError(
            f"{len(match)} steps have a finding {finding_id} ({steps})",
            hint="pick one with --step",
        )
    return match[0]
