"""Restarts: rerun the block where a run stands when continuing it as it
is would only repeat a stale or final answer.

When a run starts or continues, `plan` restarts the top-level block where
the run stands if:

- the run had stopped (needs-human or failed), or was interrupted after a
  step in that block failed: starting it again is the request to retry it,
  on fresh rounds, rather than to hand the failure to a fixer. A run that
  stopped, and goes on only because a person dismissed findings since, is
  continued instead;
- a step in that block, or after it, changed in the workflow (its command,
  prompt, partials, model ...): its old results describe another step;
- the repo state (HEAD plus uncommitted changes) differs from the state
  after the last recorded step: a fixed test, a new linter config, a bumped
  lock file.

`record` writes a restart record into the store, and the engine counts that
block's old results no more (fresh loop rounds, fresh error counts). A
changed step that already passed before that block is only reported:
rerunning it is the user's call (`--from STEP`). Old artifacts without a
fingerprint or tree count as unchanged. A finished run never restarts, and
neither does an open or just-answered question (only `--from` drops it).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ..core import proc
from ..core.errors import HiveError
from ..work import engine
from ..work.artifacts import RECORD_KINDS, STOPPED, Artifact, ArtifactMeta
from ..work.models import Workflow
from . import work_checks

GIT_TIMEOUT = 30.0


def tree_stamp(worktree: Path) -> str:
    """HEAD, plus a hash of uncommitted changes when there are any."""
    env = work_checks.git_env(worktree)
    head = proc.run(
        ["git", "rev-parse", "HEAD"], cwd=worktree, timeout=GIT_TIMEOUT, env=env
    )
    status = proc.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=worktree,
        timeout=GIT_TIMEOUT,
        env=env,
    )
    sha = head.stdout.strip()
    if not status.stdout:
        return sha
    diff = proc.run(
        ["git", "diff", "HEAD", "--binary"], cwd=worktree, timeout=GIT_TIMEOUT, env=env
    )
    digest = hashlib.sha256((status.stdout + diff.stdout).encode()).hexdigest()
    return f"{sha}+{digest[:12]}"


@dataclass(frozen=True)
class Plan:
    restart_from: str | None = None  # top-level step to restart at
    reason: str = ""
    warnings: list[str] = field(default_factory=list)


def _top(path: str) -> str:
    return path.split("/", 1)[0]


def _changed(metas: Sequence[ArtifactMeta], prints: Mapping[str, str]) -> list[str]:
    """Step paths whose latest counted artifact has another fingerprint."""
    latest: dict[str, ArtifactMeta] = {}
    for meta in sorted(metas, key=lambda m: (m.epoch, m.round, m.attempt)):
        latest[meta.step] = meta
    return [
        path
        for path, meta in latest.items()
        if meta.fingerprint and prints.get(path, meta.fingerprint) != meta.fingerprint
    ]


def _failed_in(counted: Sequence[ArtifactMeta], block: str, workflow: Workflow) -> bool:
    """Whether the block stands on a failure or an error: the latest attempt
    of a step (per round) failed. A stop is the user's call, not a failure:
    continuing keeps what passed beside it, even after an earlier error."""
    latest: dict[tuple[str, int], ArtifactMeta] = {}
    for m in sorted(counted, key=lambda m: m.attempt):
        if workflow.loop or _top(m.step) == block:
            latest[(m.step, m.round)] = m
    return any(
        m.outcome in ("fail", "error") and m.error_kind != STOPPED
        for m in latest.values()
    )


def _retry(
    workflow: Workflow,
    artifacts: Sequence[ArtifactMeta],
    counted: Sequence[ArtifactMeta],
    now: engine.Next,
    stands: str,
    error_retries: int,
    answers: Mapping[tuple[str, int, int], str] | None,
) -> str | None:
    """Why the block where the run stands is retried, if it is."""
    if now.finished in ("needs-human", "failed"):
        return f"retrying, it stopped ({now.reason})"
    if _unblocked(workflow, artifacts, error_retries, answers):
        return None  # a person dismissed what stopped it: go on, do not retry
    if _failed_in(counted, stands, workflow):
        return "retrying, it was interrupted after a failure"
    return None


def _unblocked(
    workflow: Workflow,
    artifacts: Sequence[ArtifactMeta],
    error_retries: int,
    answers: Mapping[tuple[str, int, int], str] | None,
) -> bool:
    """The run stopped, and only findings a person dismissed since (`hive
    work dismiss`) let it go on: continuing is the request to go past them,
    so the block keeps its rounds rather than starting over. Only
    dismissals on each step's latest result count: once the run went on,
    older ones change nothing here."""
    latest: dict[str, ArtifactMeta] = {}
    for m in sorted(artifacts, key=lambda m: (m.epoch, m.round, m.attempt)):
        if m.kind not in RECORD_KINDS:
            latest[m.step] = m
    if not any(f.status == "dismissed" for m in latest.values() for f in m.findings):
        return False
    before = [_undismissed(m) for m in artifacts]
    was = engine.advance(workflow, before, error_retries=error_retries, answers=answers)
    return was.finished in ("needs-human", "failed")


def _undismissed(m: ArtifactMeta) -> ArtifactMeta:
    findings = [
        f.model_copy(update={"status": "open"}) if f.status == "dismissed" else f
        for f in m.findings
    ]
    return m.model_copy(update={"findings": findings})


def _held_by_a_question(now: engine.Next) -> Plan | None:
    """No restart while a question is open (answer it, or --from) or just
    answered (the answer resumes that session): a rerun drops both."""
    if now.waiting:
        return Plan(warnings=[f"waiting for an answer at {', '.join(now.waiting)}"])
    if any(r.answer is not None for r in now.runs):
        return Plan()
    return None


def _last_trees(metas: Sequence[ArtifactMeta]) -> set[str]:
    """Repo states after the newest steps. `created` has whole seconds, so
    every artifact of the newest second counts."""
    with_tree = [m for m in metas if m.tree]
    if not with_tree:
        return set()
    newest = max(m.created for m in with_tree)
    return {m.tree for m in with_tree if m.created == newest and m.tree}


def _forced(workflow: Workflow, step: str) -> Plan:
    names = [s.name for s in workflow.steps]
    top = _top(step)
    if top not in names:
        known = ", ".join(names)
        raise HiveError(f'--from: no step "{step}" (top-level steps: {known})')
    return Plan(top, f"asked to rerun from {top}")


def plan(
    workflow: Workflow,
    artifacts: Sequence[ArtifactMeta],
    prints: Mapping[str, str],
    stamp: str,
    *,
    from_step: str | None = None,
    error_retries: int = 3,
    answers: Mapping[tuple[str, int, int], str] | None = None,
) -> Plan:
    """Whether to restart, where, and why; `from_step` forces it."""
    if from_step:
        return _forced(workflow, from_step)
    counted = engine.current(workflow, artifacts)
    stands = engine.frontier(
        workflow, artifacts, error_retries=error_retries, answers=answers
    )
    if not counted or stands is None:
        return Plan()  # nothing ran yet, or the run is done
    names = [s.name for s in workflow.steps]
    start = 0 if workflow.loop else names.index(stands)
    reasons, warnings = [], []
    now = engine.advance(
        workflow, artifacts, error_retries=error_retries, answers=answers
    )
    held = _held_by_a_question(now)
    if held:
        return held
    retry = _retry(workflow, artifacts, counted, now, stands, error_retries, answers)
    if retry:
        reasons.append(retry)
    for path in _changed(counted, prints):
        top = _top(path)
        if top in names and names.index(top) < start:
            warnings.append(
                f"{path} changed since it passed; rerun it with --from {top}"
            )
        else:
            reasons.append(f"{path} changed")
    last = _last_trees(artifacts)
    if last and stamp not in last:
        reasons.append("the repo changed since the last step")
    if not reasons:
        return Plan(warnings=warnings)
    return Plan(stands, "; ".join(reasons), warnings)


def epoch_after(artifacts: Sequence[ArtifactMeta]) -> int:
    """The epoch a new restart opens."""
    return max((m.epoch for m in artifacts), default=1) + 1


def current_epoch(artifacts: Sequence[ArtifactMeta]) -> int:
    return max((m.epoch for m in artifacts), default=1)


def record(
    ticket_ref: str, workflow_name: str, epoch: int, chosen: Plan, stamp: str
) -> Artifact:
    """The restart record that opens `epoch` at `chosen.restart_from`."""
    meta = ArtifactMeta(
        ticket=ticket_ref,
        workflow=workflow_name,
        step=engine.RESTART_STEP,
        kind="restart",
        round=1,
        attempt=epoch,
        epoch=epoch,
        outcome="pass",
        restart_from=chosen.restart_from,
        tree=stamp,
    )
    body = f"## Summary\n\nRestarted at `{chosen.restart_from}`: {chosen.reason}.\n"
    return Artifact(meta=meta, body=body)
