"""Build the template context and render a whole workflow without running it.

`hive work config` uses `render_all` to show every prompt, shell line, env
value, context path and PR text a run would produce, against a real ticket
and placeholder artifacts.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import states, templates
from .actions import TEMPLATED_FIELDS, ActionStepBase
from .lookup import WorkflowSource
from .models import (
    AgentStep,
    Defaults,
    Loop,
    ParallelBlock,
    ShellStep,
    StepsBlock,
    effort_of,
)
from .models import Workflow as WorkflowModel
from .preamble import DEFAULT_PREAMBLE
from .validate import PREAMBLE_FILE


@dataclass(frozen=True)
class TicketVars:
    id: str
    ref: str
    title: str
    body: str
    url: str = ""
    labels: tuple[str, ...] = ()
    source: str = ""

    @property
    def slug(self) -> str:
        return slugify(self.title)


def slugify(text: str, limit: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:limit].rstrip("-") or "ticket"


BRANCH_PREFIX = {"github": "gh"}  # matches the issue picker's gh-<n>-...


def branch_prefix(source: str, ticket_id: str, scope: str = "") -> str:
    """What every branch of a ticket starts with: `<source>-[<scope>-]<id>-`
    (`gh-` for GitHub; scope names an issue's repo when it is not origin)."""
    prefix = BRANCH_PREFIX.get(source, source)
    return f"{prefix}-{scope}-{ticket_id}-" if scope else f"{prefix}-{ticket_id}-"


def branch_name(source: str, ticket_id: str, title: str, scope: str = "") -> str:
    """A new branch for a ticket: its prefix plus a slug of the title."""
    return branch_prefix(source, ticket_id, scope) + slugify(title, 32)


@dataclass(frozen=True)
class RepoVars:
    root: str
    default_branch: str
    worktree: str


def base_context(
    ticket: TicketVars, repo: RepoVars, source: WorkflowSource
) -> dict[str, Any]:
    """Variables that are the same for every step of a run."""
    return {
        "ticket": {
            "id": ticket.id,
            "ref": ticket.ref,
            "title": ticket.title,
            "body": ticket.body,
            "url": ticket.url,
            "labels": list(ticket.labels),
            "slug": ticket.slug,
            "source": ticket.source,
        },
        "repo": {
            "root": repo.root,
            "default_branch": repo.default_branch,
            "worktree": repo.worktree,
        },
        "pr": {"url": "", "number": "", "head_sha": ""},
        "workflow": {"name": source.name, "path": str(source.path)},
        "step": {"name": "", "agent": "", "model": "", "mode": "", "resumed": ""},
        "loop": {"round": "", "max": ""},
        "artifacts": {},
        "findings": [],
        "feedback": [],
        "state": {"name": "", "visit": "", "moves": [], "comments": []},
        "threads": [],  # `hive work fix`: the PR's review threads
    }


@dataclass(frozen=True)
class Rendered:
    step: str  # slash path, e.g. verify/checks-and-reviews/lint
    field: str
    text: str | None
    error: str | None = None


@dataclass(frozen=True)
class _Visit:
    path: str
    step: Any
    loop: Loop | None


def _walk(steps: list, prefix: str, loop: Loop | None) -> Iterator[_Visit]:
    for step in steps:
        path = f"{prefix}{step.name}"
        if isinstance(step, (StepsBlock, ParallelBlock)):
            children = step.steps if isinstance(step, StepsBlock) else step.parallel
            inner = step.loop or loop
            yield from _walk(children, f"{path}/", inner)
            if step.loop:
                yield _Visit(f"{path}/fix", step.loop.fix, step.loop)
        else:
            yield _Visit(path, step, loop)


def _placeholder_artifacts(visits: list[_Visit], upto: int) -> dict[str, Any]:
    out = {}
    for visit in visits[:upto]:
        if isinstance(visit.step, (AgentStep, ShellStep)):
            name = visit.step.name
            out[name] = {
                "meta": {"step": visit.path, "outcome": "pass"},
                "body": f"<artifact of {visit.path}>",
                "path": f".work/{visit.path}.md",
            }
    return out


def _step_vars(step: Any, defaults: Defaults) -> dict[str, str]:
    if isinstance(step, AgentStep):
        return {
            "name": step.name,
            "agent": step.agent or defaults.agent or "claude",
            "model": step.model or defaults.model or "",
            "effort": effort_of(step, defaults, 1),
            "mode": step.mode or defaults.mode or "headless",
            "resumed": "",
        }
    name = getattr(step, "name", "fix")
    return {
        "name": name,
        "agent": "",
        "model": "",
        "effort": "",
        "mode": "",
        "resumed": "",
    }


def _settings_fields(step: Any) -> Iterator[tuple[str, str, bool]]:
    for key, value in step.env.items():
        yield f"env.{key}", value, False
    for index, value in enumerate(step.context):
        yield f"context[{index}]", value, False


def _prompt_field(step: Any, folder: Path) -> Iterator[tuple[str, str, bool]]:
    if step.prompt is not None:
        yield "prompt", step.prompt, False
    elif step.prompt_file is not None:
        text = (folder / step.prompt_file).read_text(encoding="utf-8")
        yield f"prompt_file ({step.prompt_file})", text, False


def _fields(step: Any, folder: Path) -> Iterator[tuple[str, str, bool]]:
    """(field label, template text, shell?) for every templated field."""
    if isinstance(step, ShellStep):
        yield from _settings_fields(step)
        yield "shell", step.shell, True
    elif isinstance(step, ActionStepBase):
        for key in TEMPLATED_FIELDS.get(step.action, ()):
            if getattr(step, key) is not None:
                yield key, getattr(step, key), False
    elif isinstance(step, AgentStep):
        yield from _settings_fields(step)
        yield from _prompt_field(step, folder)
    elif step is not None:  # a loop's fix
        yield from _prompt_field(step, folder)


def render_all(
    model: WorkflowModel, source: WorkflowSource, base: dict[str, Any]
) -> list[Rendered]:
    """Every templated field of every step, rendered in run order. A states
    workflow renders each state's pipeline, paths under the state's name."""
    if model.states is not None:
        return _render_states(model, source, base)
    return _render_steps(model, source, base)


def _render_steps(
    model: WorkflowModel, source: WorkflowSource, base: dict[str, Any]
) -> list[Rendered]:
    search = templates.search_paths(source.folder)
    preamble_file = source.folder / PREAMBLE_FILE
    preamble = (
        preamble_file.read_text(encoding="utf-8")
        if source.is_folder and preamble_file.is_file()
        else DEFAULT_PREAMBLE
    )
    visits = list(_walk(model.steps, "", model.loop))
    out: list[Rendered] = []
    for index, visit in enumerate(visits):
        ctx = dict(base)
        ctx["step"] = _step_vars(visit.step, model.defaults)
        ctx["artifacts"] = _placeholder_artifacts(visits, index)
        if visit.loop:
            ctx["loop"] = {"round": 1, "max": visit.loop.max}
        is_fix = visit.path.endswith("/fix") and not isinstance(
            visit.step, (AgentStep, ShellStep, ActionStepBase)
        )
        if is_fix:
            ctx.update(_fix_context(visit))
        fields = list(_fields(visit.step, source.folder))
        if isinstance(visit.step, AgentStep) or is_fix:
            fields.insert(0, ("preamble", preamble, False))
        out += _render_fields(visit.path, fields, ctx, search)
    return out


def _render_fields(path: str, fields, ctx: dict[str, Any], search) -> list[Rendered]:
    out = []
    for label, text, shell in fields:
        try:
            rendered = templates.render(text, ctx, shell=shell, search=search)
            out.append(Rendered(path, label, rendered))
        except templates.RenderError as exc:
            out.append(Rendered(path, label, None, str(exc)))
    return out


def _fix_context(visit: _Visit) -> dict[str, Any]:
    """A fixer sees round 2 and one failed step."""
    assert visit.loop is not None  # a fixer is always in a loop
    failed = {
        "step": "<failed step>",
        "kind": "shell",
        "summary": "<last lines of its output>",
        "log_path": ".work/<failed step>.log",
        "findings": [],
    }
    return {"loop": {"round": 2, "max": visit.loop.max}, "feedback": [failed]}


def _render_states(
    model: WorkflowModel, source: WorkflowSource, base: dict[str, Any]
) -> list[Rendered]:
    out: list[Rendered] = []
    for name, state in (model.states or {}).items():
        pipeline = states.state_pipeline(model, name)
        if pipeline is None:
            continue
        moves = list(getattr(state, "moves", None) or [])
        comment = {"number": 1, "text": "<a comment>", "created": ""}
        ctx = {
            **base,
            "state": {"name": name, "visit": 1, "moves": moves, "comments": [comment]},
        }
        for item in _render_steps(pipeline, source, ctx):
            out.append(replace(item, step=f"{name}/{item.step}"))
    return out
