"""Validation issues with positions, and the pydantic-error -> issue mapping.

Format (one block per issue, all issues in one pass):

    <file>:<line>:<col>: <yaml path>
      <what was found>
      allowed: <values>
      did you mean "<close value>"?
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from .actions import ACTIONS, ActionStepBase
from .models import (
    KIND_KEYS,
    STEP_TAGS,
    AgentStep,
    Defaults,
    Fix,
    Loop,
    ParallelBlock,
    ShellStep,
    StepsBlock,
    Workflow,
    found_kind_keys,
    step_kind,
)
from .templates import did_you_mean
from .yamlpos import Located, Path_, Pos


@dataclass(frozen=True)
class Issue:
    file: Path
    pos: Pos | None
    path: str
    message: str
    allowed: tuple[str, ...] = ()
    hint: str | None = None

    def format(self, display: str | None = None, *, warning: bool = False) -> str:
        where = display or str(self.file)
        if self.pos:
            where += f":{self.pos.line}:{self.pos.column}"
        if warning:
            where += ": warning"
        head = f"{where}: {self.path}" if self.path else where
        lines = [head, f"  {self.message}"]
        if self.allowed:
            lines.append("  allowed: " + ", ".join(self.allowed))
        if self.hint:
            lines.append(f"  {self.hint}")
        return "\n".join(lines)


def format_path(path: Path_) -> str:
    out = ""
    for part in path:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out


_NESTED: dict[str, type[BaseModel]] = {"defaults": Defaults, "loop": Loop, "fix": Fix}
_ACTION_BY_NAME = {a.model_fields["action"].annotation.__args__[0]: a for a in ACTIONS}
_ACTION_TAGS = frozenset(_ACTION_BY_NAME)


def _step_model(item: Any) -> type[BaseModel] | None:
    kind = step_kind(item)
    if kind == "action":
        return _ACTION_BY_NAME.get(item.get("action"), ActionStepBase)
    return {
        "agent": AgentStep,
        "shell": ShellStep,
        "steps": StepsBlock,
        "parallel": ParallelBlock,
    }.get(kind or "")


def _descend(node: Any, part: Any) -> Any:
    if isinstance(node, dict):
        return node.get(part)
    if isinstance(node, list) and isinstance(part, int) and part < len(node):
        return node[part]
    return None


def model_at(path: Path_, raw: Any) -> type[BaseModel] | None:
    """The model that validates the mapping at `path` in the raw data."""
    model: type[BaseModel] | None = Workflow
    node = raw
    parts = list(path)
    while parts and model is not None:
        part = parts.pop(0)
        node = _descend(node, part)
        if part in ("steps", "parallel") and parts:
            node = _descend(node, parts.pop(0))
            model = _step_model(node)
        else:
            model = _NESTED.get(part) if isinstance(part, str) else None
    return model


def clean_loc(loc: tuple[Any, ...], raw: Any) -> Path_:
    """Drop the discriminator tags pydantic puts in `loc`: one step-kind tag
    after each list index under steps/parallel, then an action-name tag."""
    out: list[str | int] = []
    skip: frozenset[str] = frozenset()
    for part in loc:
        if part in skip:
            skip = _ACTION_TAGS if part == "action" else frozenset()
            continue
        parent = out[-1] if out else None
        out.append(part)
        is_step = isinstance(part, int) and parent in ("steps", "parallel")
        skip = STEP_TAGS if is_step else frozenset()
    # A scalar the model wraps as a one-item list (`effort: high`) has no
    # index in the file: point at the scalar itself.
    if out and isinstance(out[-1], int) and isinstance(_value_at(out[:-1], raw), str):
        out.pop()
    return tuple(out)


def _value_at(path: Path_, raw: Any) -> Any:
    node = raw
    for part in path:
        try:
            node = node[part]
        except KeyError, IndexError, TypeError:
            return None
    return node


_QUOTED = re.compile(r"'([^']*)'")


@dataclass
class _Draft:
    """An issue being built from one pydantic error."""

    path: Path_
    pos: Pos | None
    message: str = ""
    allowed: tuple[str, ...] = ()
    hint: str | None = None
    item_model: type[BaseModel] | None = None  # list documents (findings)


def _extra(d: _Draft, err: dict, located: Located) -> None:
    key = str(d.path[-1])
    parent = d.path[:-1]
    if d.item_model and len(parent) == 1 and isinstance(parent[0], int):
        model: type[BaseModel] | None = d.item_model
    else:
        model = model_at(parent, located.data)
    d.allowed = tuple(model.model_fields) if model else ()
    d.message = f'unknown key "{key}"'
    d.hint = did_you_mean(key, d.allowed)
    d.pos = located.key_pos(d.path)


def _kind(d: _Draft, err: dict, located: Located) -> None:
    value = _value_at(d.path, located.data)
    found = found_kind_keys(value)
    d.allowed = KIND_KEYS
    if not isinstance(value, dict):
        d.message = "a step must be a mapping"
    elif found:
        d.message = "step has more than one kind key: " + ", ".join(found)
    else:
        d.message = "step has no kind key"
        hints = (did_you_mean(str(k), KIND_KEYS) for k in value)
        d.hint = next((h for h in hints if h), None)


def _action(d: _Draft, err: dict, located: Located) -> None:
    ctx = err.get("ctx") or {}
    tag = ctx.get("tag", "")
    d.allowed = tuple(_QUOTED.findall(ctx.get("expected_tags", "")))
    d.message = f'unknown action "{tag}"'
    d.hint = did_you_mean(tag, d.allowed)
    d.path = (*d.path, "action")
    d.pos = located.value_pos(d.path)


def _literal(d: _Draft, err: dict, located: Located) -> None:
    value = _value_at(d.path, located.data)
    d.allowed = tuple(_QUOTED.findall((err.get("ctx") or {}).get("expected", "")))
    # A list item is named after its list: `unknown effort "x"`.
    field = next((p for p in reversed(d.path) if isinstance(p, str)), "value")
    d.message = f'unknown {field} "{value}"'
    d.hint = did_you_mean(str(value), d.allowed)


def _missing(d: _Draft, err: dict, located: Located) -> None:
    d.message = f'missing required key "{d.path[-1]}"'
    d.pos = located.value_pos(d.path[:-1])


def _value(d: _Draft, err: dict, located: Located) -> None:
    d.message = err["msg"].removeprefix("Value error, ")


def _other(d: _Draft, err: dict, located: Located) -> None:
    value = _value_at(d.path, located.data)
    d.message = err["msg"]
    if value is not None and not isinstance(value, (dict, list)):
        d.message += f" (found {value!r})"


_HANDLERS = {
    "extra_forbidden": _extra,
    "step_kind": _kind,
    "union_tag_invalid": _action,
    "literal_error": _literal,
    "missing": _missing,
    "value_error": _value,
    "assertion_error": _value,
}


def from_validation_error(
    exc: ValidationError,
    located: Located,
    file: Path,
    *,
    item_model: type[BaseModel] | None = None,
) -> list[Issue]:
    """Issues for a workflow file; or, with `item_model`, for a document that
    is a list of `item_model` mappings (the findings input)."""
    issues = []
    for err in exc.errors():
        path = clean_loc(err["loc"], located.data)
        draft = _Draft(path, located.value_pos(path), item_model=item_model)
        _HANDLERS.get(err["type"], _other)(draft, err, located)
        issues.append(
            Issue(
                file,
                draft.pos,
                format_path(draft.path),
                draft.message,
                draft.allowed,
                draft.hint,
            )
        )
    return issues
