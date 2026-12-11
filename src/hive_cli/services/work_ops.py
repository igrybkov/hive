"""The small `hive work` commands: done, ask, findings, show, status.

`done` and `ask` run inside an agent step. It never touches the store: it checks its
input and leaves a note in the worktree outbox (`HIVE_WORK_OUTBOX`). The
runner reads the note after the agent exits and builds the artifact. So the
call works the same inside Codex's sandbox, and agents never write
frontmatter.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from ..config import runtime
from ..core.errors import HiveError
from ..work import issues, yamlpos
from ..work.artifacts import Artifact, Finding, FindingInput
from . import work_local

_FINDINGS = TypeAdapter(list[FindingInput])


def _need_step() -> runtime.RuntimeSettings:
    rt = runtime.RuntimeSettings()
    if not (rt.work_outbox and rt.work_step):
        raise HiveError(
            "not inside a hive work step (HIVE_WORK_OUTBOX is not set)",
            hint="agents call this; the runner sets the step context",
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
) -> DoneNote:
    rt = _need_step()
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
    out = _write_note(rt, note)
    return DoneNote(out, verdict, len(findings))


def ask(question: str, options: list[str] | None = None) -> Path:
    """End the step as `needs_input`: the run pauses until
    `hive work answer` resumes this session with the answer."""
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
        if item.meta.kind != "restart":
            latest[item.meta.step] = item
    return latest


def current_findings(found: list[Artifact]) -> list[tuple[str, Finding]]:
    """Each step's latest artifact holds that step's current findings."""
    return [
        (step, f)
        for step, art in sorted(latest_per_step(found).items())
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
    if ref.startswith(("gh:", "#")):
        raise HiveError(
            f"{ref}: only local runs can be read here so far",
            hint="a GitHub run's artifacts are comments on its issue and pull "
            "request; inside a step, the runner's mirror is used",
        )
    from ..config import get_settings

    cfg = get_settings().work.checked()
    root = work_local.work_root(main_repo, cfg.artifacts.local_dir)
    ticket_id = ref.removeprefix("local:")
    return root / "runs" / ticket_id


def artifacts(run_dir: Path) -> list[Artifact]:
    return work_local.LocalStore(run_dir).all()


def answers(run_dir: Path) -> dict[tuple[str, int, int], str]:
    """The answers `hive work answer` recorded, by (step, round, attempt)."""
    return work_local.LocalStore(run_dir).answers()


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


def status(main_repo: Path) -> list[RunRow]:
    from ..config import get_settings

    cfg = get_settings().work.checked()
    root = work_local.work_root(main_repo, cfg.artifacts.local_dir)
    tickets = work_local.LocalTickets(root / "tickets")
    rows = []
    for ticket in tickets.list():
        run_dir = root / "runs" / ticket.id
        if not run_dir.is_dir():
            continue
        found = [a for a in artifacts(run_dir) if a.meta.kind != "restart"]
        last = max(found, key=lambda a: a.meta.created, default=None)
        claim = work_local.LocalClaims(run_dir).read()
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
            )
        )
    return rows
