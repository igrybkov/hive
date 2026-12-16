"""Publish a batch's results: commit its work once, push it, store them.

A step that finished is final, so its work gets a commit. When the commit
fails (a locked signing agent, a failing hook), the agent's result is kept
in the store as a COMMIT error (`kept_outcome`, work_commits.hold) before
any wait, and only the commit is retried, with the error backoff. A commit
that keeps failing ends the run for a person; the changes stay staged. The
next run commits that held work first (`recover`, before restart planning),
records the kept result as the next attempt, and goes on. The agent never
runs again for it, and the commit is never made unsigned.

A push that fails after the commit is held the same way: the retry's
commit is then empty and it pushes again.

With a store shared across hosts, held work is held in one host's
worktree: another host refuses it and says where it is.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..core import hostid
from ..core.cancel import Cancel
from ..core.errors import HiveError
from ..work import engine
from ..work.artifacts import COMMIT, STOPPED, Artifact
from . import work_commits, work_restart

STOPPED_REASON = "stopped by `hive work stop`"
FAILED_SECTION = "\n## Commit failed\n"


@dataclass
class Marks:
    """What every new artifact records for restarts (see work_restart)."""

    epoch: int
    prints: Mapping[str, str]


@dataclass(frozen=True)
class Publisher:
    env: Any  # work_steps.StepEnv
    store: Any  # an ArtifactStore, or a work_states.StateView
    beat: Any  # work_local.Heartbeat
    model: Any  # the Workflow (a state's pipeline) the store's results are of
    sleep: Callable[[float], object]
    cancel: Cancel
    progress: Callable[[str], None]
    waits: tuple[float, ...]  # before each retry of a failed commit


def waits(error_retries: int) -> tuple[float, ...]:
    """The error backoff, once per retry: 30, 120, 300 s with 3 retries."""
    last = len(engine.BACKOFF) - 1
    return tuple(engine.BACKOFF[min(i, last)] for i in range(error_retries))


def stamped(
    artifact: Artifact, marks: Marks, tree: str, host: str | None = None
) -> Artifact:
    """The artifact with its restart marks; `host` (shared stores) where its
    session lives, or where its held work is staged."""
    meta = artifact.meta
    keep_host = meta.session_id or meta.error_kind == COMMIT
    meta = meta.model_copy(
        update={
            "epoch": marks.epoch,
            "fingerprint": marks.prints.get(meta.step),
            "tree": tree,
            "host": host if keep_host else None,
        }
    )
    return artifact.model_copy(update={"meta": meta})


def store(
    target: Any, artifact: Artifact, log: str | None, progress: Callable[[str], None]
) -> None:
    try:
        target.put(artifact, log=log)
    except FileExistsError:
        # Someone else wrote this (step, round, attempt) first. Artifacts are
        # final: keep theirs, and let the next advance() read it.
        progress(f"  {artifact.meta.step}: already recorded, keeping that one")


def _push(p: Publisher) -> str | None:
    """Shared stores: the commit goes out before its results are stored.
    The marked error text when the push fails, else None."""
    if not (p.env.shared and p.env.forge):
        return None
    try:
        p.env.forge.push(p.env.worktree, p.env.branch)
    except HiveError as exc:
        return work_commits.push_error(str(exc))
    return None


def publish(p: Publisher, results, marks: Marks) -> engine.Next | None:
    """Commit the batch, then store one artifact per step, each write only
    while this run still holds the claim. A Next when the run ends here: a
    stop cut a step short, or the commit kept failing."""
    p.beat.check()
    # A stop that finished nothing leaves the work uncommitted for takeover;
    # a finished step's commit takes its stopped siblings' work along.
    finished = [a for a, _ in results if a.meta.error_kind != STOPPED]
    stopped = [a.meta.step for a, _ in results if a.meta.error_kind == STOPPED]
    message = work_commits.batch_message(finished, stopped)
    error = work_commits.commit_changes(p.env.worktree, message) if message else None
    if message and not error:
        error = _push(p)  # committed but not pushed: held the same way
    held = work_commits.hold(finished, error) if error else []
    tree = work_restart.tree_stamp(p.env.worktree)
    host = hostid.this_host() if p.env.shared else None
    for artifact, log in results:
        artifact = stamped(artifact, marks, tree, host)
        p.beat.check()
        store(p.store, artifact, log, p.progress)
        p.progress(f"  {artifact.meta.step}: {artifact.meta.outcome}")
        auth = artifact.meta.auth
        if auth and auth != "subscription":
            p.progress(f"  warning: {artifact.meta.step} was billed to an {auth}")
    reports = getattr(p.env, "reports", None)
    if reports is not None:  # in_progress check runs end with their results
        reports.settle(p.store)
    nxt = _retry(p, error) if held and error else None
    if nxt is None and stopped:
        return engine.Next(reason=STOPPED_REASON)
    return nxt


def _retry(p: Publisher, error: str) -> engine.Next | None:
    """Retry the failed commit alone, with the error backoff (the caller
    renews the claim meanwhile). None once it is committed."""
    held: engine.Next | None = None
    for wait in p.waits:
        line = work_commits.headline(error)
        what = "push" if error.startswith(work_commits.PUSH_FAILED) else "commit"
        p.progress(f"  {what} failed ({line}); trying again in {wait:g}s")
        p.sleep(wait)
        if p.cancel.is_set():
            return engine.Next(reason=STOPPED_REASON)
        held = recover(p)
        if held is None:
            return None
    reason = work_commits.failure_reason(error)
    return held or engine.Next(finished="needs-human", reason=reason)


def held_back(items: Iterable[Artifact], model: Any = None) -> list[Artifact]:
    """Results whose work hive could not commit: the newest attempt of each
    (step, round) is a COMMIT error with a kept outcome. With `model`, only
    results that still count (a restart drops the rest)."""
    items = list(items)
    counted = None
    if model is not None:
        counted = {m.key for m in engine.current(model, [a.meta for a in items])}
    newest: dict[tuple[str, int], Artifact] = {}
    for item in items:
        key = (item.meta.step, item.meta.round)
        if key not in newest or item.meta.attempt > newest[key].meta.attempt:
            newest[key] = item
    return sorted(
        (
            a
            for a in newest.values()
            if a.meta.outcome == "error"
            and a.meta.error_kind == COMMIT
            and a.meta.kept_outcome
            and (counted is None or a.meta.key in counted)
        ),
        key=lambda a: a.meta.step,
    )


def _elsewhere(p: Publisher, held: list[Artifact]) -> engine.Next | None:
    for item in held:
        host = item.meta.host
        if host and not hostid.is_here(host):
            top = item.meta.step.split("/", 1)[0]
            return engine.Next(
                finished="needs-human",
                reason=(
                    f"{item.meta.step}: its work is held in the worktree on "
                    f"{host}: rerun it there, or rerun with --from {top} to "
                    "start over"
                ),
            )
    return None


def recover(p: Publisher) -> engine.Next | None:
    """Commit the work a failed commit left staged, and record each kept
    result as its next attempt. None when nothing is held (or now it is
    committed); else a Next that ends the run for a person."""
    held = held_back(p.store.all(), p.model)
    if not held:
        return None
    if away := _elsewhere(p, held):
        return away
    p.beat.check()
    message = work_commits.commit_message([_kept(a, "") for a in held])
    error = work_commits.commit_changes(p.env.worktree, message) or _push(p)
    if error:
        return engine.Next(
            finished="needs-human", reason=work_commits.failure_reason(error)
        )
    tree = work_restart.tree_stamp(p.env.worktree)
    for item in held:
        copy = _kept(item, tree)
        p.beat.check()
        store(p.store, copy, None, p.progress)
        p.progress(f"  {item.meta.step}: {copy.meta.outcome} (committed now)")
    return None


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _kept(item: Artifact, tree: str) -> Artifact:
    """The held result as the step's next attempt, now that its work is
    committed. It carries no cost: attempt N already counted it."""
    m = item.meta
    meta = m.model_copy(
        update={
            "attempt": m.attempt + 1,
            "outcome": m.kept_outcome,
            "error_kind": m.kept_error_kind,
            "kept_outcome": None,
            "kept_error_kind": None,
            "cost_usd": None,
            "premium_requests": None,
            "tokens": {},
            "tree": tree,
            "created": _now(),
        }
    )
    body = item.body.split(FAILED_SECTION, 1)[0].rstrip("\n")
    note = (
        f"Recorded once hive committed its work (attempt {m.attempt}'s "
        "commit had failed)."
    )
    return Artifact(meta=meta, body=f"{body}\n\n{note}\n")
