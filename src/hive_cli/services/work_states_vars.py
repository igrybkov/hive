"""Template variables of a states visit: the sessions a state's steps
resume, the results of other visits, and `hive work fix`'s threads."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from ..work import engine, states
from ..work.artifacts import Artifact, ArtifactMeta
from ..work.models import Workflow


def fix_threads(fix: Any, first: bool) -> dict[str, Any]:
    """`hive work fix` on a states workflow: the PR's threads as the
    `threads` variable of the first visit this run runs (every step of it
    sees them, as with state.comments); nothing for later visits."""
    if fix is None or not first:
        return {}
    return {"threads": [asdict(t) for t in fix.threads]}


def carried(
    store: Any, state: str, visit: int, agents: Mapping[str, str]
) -> dict[str, str]:
    """Agent step path -> its session in the state's newest earlier visit
    that has one, where it ran the agent `agents` names for it (the
    pipeline's step_agents; a chat take: claude for every step)."""
    best: dict[str, tuple[tuple, str]] = {}
    for item in store.all():
        split = states.split_artifact_step(item.meta.step)
        m = item.meta
        if not split or split[0] != state or split[1] >= visit:
            continue
        path = split[2]
        if not m.session_id or agents.get(path) != m.agent:
            continue
        rank = (split[1], m.epoch, m.round, m.attempt)
        if path not in best or rank > best[path][0]:
            best[path] = (rank, m.session_id)
    return {path: session for path, (_, session) in best.items()}


def artifact_vars(item: Artifact, path: Any) -> dict[str, Any]:
    """One entry of the template `artifacts` variable."""
    return {
        "meta": item.meta.model_dump(by_alias=True),
        "body": item.body,
        "path": str(path),
    }


def retained(store: Any, model: Workflow, state: str, visit: int) -> dict[str, Any]:
    """Template `artifacts` from every other visit of every state: by step
    name, the newest result that counts in its visit. The current visit's
    own results go over these (work_run._refresh)."""
    groups: dict[tuple[str, int], list[ArtifactMeta]] = {}
    items: dict[tuple, Artifact] = {}
    for item in store.all():
        split = states.split_artifact_step(item.meta.step)
        if split and split[:2] != (state, visit):
            meta = item.meta.model_copy(update={"step": split[2]})
            groups.setdefault(split[:2], []).append(meta)
            items[(split[0], split[1], *meta.key)] = item
    latest: dict[str, tuple[tuple, Artifact]] = {}
    for (name, number), metas in groups.items():
        # A state since removed from the workflow keeps its artifacts in
        # the store; they no longer count.
        pipeline = (
            states.state_pipeline(model, name) if name in (model.states or {}) else None
        )
        for m in engine.current(pipeline, metas) if pipeline else ():
            rank = (m.created, number, m.epoch, m.round, m.attempt)
            step = m.step.rsplit("/", 1)[-1]
            if step not in latest or rank > latest[step][0]:
                latest[step] = (rank, items[(name, number, *m.key)])
    return {
        step: artifact_vars(item, store.path_of(*item.meta.key))
        for step, (_, item) in latest.items()
    }
