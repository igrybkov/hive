"""Step fingerprints: a hash of everything in the workflow a step's result
depends on.

An artifact records its step's fingerprint. When the workflow changes, the
fingerprint changes, and a run can see that an old result no longer
describes the step as it is now. The hash covers the step's own settings,
the defaults it inherits, its prompt file, the preamble, every partial the
templates include (followed recursively), and the files of a skill that a
`/name` prompt runs. It never covers rendered text: that holds run ids and
artifacts, which change on every run.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from jinja2 import Environment, TemplateSyntaxError, meta

from . import skills, templates
from .models import AgentStep, Fix, ShellStep, Workflow
from .validate import PREAMBLE_FILE

_PARSER = Environment()


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _find(name: str, search: list[Path]) -> Path | None:
    for root in search:
        path = root / name
        if path.is_file():
            return path
    return None


def _with_includes(text: str, search: list[Path]) -> list[str]:
    """`text` plus the text of every template it includes, recursively."""
    out, todo, seen = [text], [text], set()
    while todo:
        try:
            names = meta.find_referenced_templates(_PARSER.parse(todo.pop()))
        except TemplateSyntaxError:
            continue
        for name in names:
            if name is None or name in seen:
                continue  # a computed name cannot be followed
            seen.add(name)
            path = _find(name, search)
            body = _read(path) if path else ""
            out += [f"include {name}", body]
            todo.append(body)
    return out


def _skill_files(prompt: str, folder: Path | None) -> list[str]:
    name = skills.slash_name(prompt)
    if not folder or not name:
        return []
    root = folder / "skills"
    files = [root / f"{name}.md"] if (root / f"{name}.md").is_file() else []
    if (root / name).is_dir():
        files += sorted(p for p in (root / name).rglob("*") if p.is_file())
    return [f"{p.relative_to(root)}\n{_read(p)}" for p in files]


def _prompt(step: AgentStep | Fix, folder: Path | None) -> str:
    if step.prompt is not None:
        return step.prompt
    return _read(folder / step.prompt_file) if folder and step.prompt_file else ""


def _parts(step: Any, workflow: Workflow, folder: Path | None) -> list[str]:
    search = templates.search_paths(folder)
    own = step.model_dump(mode="json", exclude_none=True)
    data: dict[str, Any] = {"step": own}
    texts: list[str] = []
    if isinstance(step, (AgentStep, Fix)):
        data["defaults"] = workflow.defaults.model_dump(mode="json", exclude_none=True)
        prompt = _prompt(step, folder)
        preamble = _read(folder / PREAMBLE_FILE) if folder else ""
        texts += _with_includes(prompt, search) + _with_includes(preamble, search)
        texts += _skill_files(prompt, folder)
    elif isinstance(step, ShellStep):
        data["timeout"] = workflow.defaults.timeout
        texts += _with_includes(step.shell, search)
    return [json.dumps(data, sort_keys=True), *texts]


def _digest(parts: list[str]) -> str:
    sha = hashlib.sha256()
    for part in parts:
        sha.update(part.encode("utf-8"))
        sha.update(b"\0")
    return sha.hexdigest()[:16]


def _leaves(steps: list[Any], prefix: str) -> Iterator[tuple[str, Any]]:
    for step in steps:
        path = f"{prefix}{step.name}"
        children = getattr(step, "steps", None) or getattr(step, "parallel", None)
        if children is None:
            yield path, step
            continue
        yield from _leaves(children, f"{path}/")
        loop = getattr(step, "loop", None)
        if loop and loop.fix:
            yield f"{path}/fix", loop.fix


def fingerprints(workflow: Workflow, folder: Path | None) -> dict[str, str]:
    """Step path (a loop's fixer is `<block>/fix`) -> fingerprint."""
    leaves = list(_leaves(workflow.steps, ""))
    if workflow.loop and workflow.loop.fix:
        leaves.append(("fix", workflow.loop.fix))
    return {path: _digest(_parts(step, workflow, folder)) for path, step in leaves}
