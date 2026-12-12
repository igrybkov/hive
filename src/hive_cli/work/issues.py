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
    SIGNAL_TAGS,
    SIGNALS,
    STATE_KIND_KEYS,
    STATE_MODELS,
    STATE_TAGS,
    STEP_TAGS,
    AgentStep,
    Defaults,
    Fix,
    HumanState,
    Loop,
    ParallelBlock,
    ShellStep,
    StepsBlock,
    Verdicts,
    Workflow,
    found_kind_keys,
    state_kind,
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


_SIGNAL_BY_TYPE = {m.model_fields["type"].annotation.__args__[0]: m for m in SIGNALS}
_STATE_MODEL_SET = frozenset(STATE_MODELS.values())


def _child(
    model: type[BaseModel], part: Any, parts: list, node: Any
) -> tuple[type[BaseModel] | None, Any]:
    """The model (and raw node) one key below `model`; keys that name a list
    item or a map entry take the next part too."""
    if part in ("steps", "parallel") and parts:
        node = _descend(node, parts.pop(0))
        return _step_model(node), node
    if part == "states" and model is Workflow and parts:
        node = _descend(node, parts.pop(0))
        return STATE_MODELS.get(state_kind(node) or ""), node
    if part == "on" and model is HumanState and parts:
        node = _descend(node, parts.pop(0))
        kind = node.get("type") if isinstance(node, dict) else None
        return _SIGNAL_BY_TYPE.get(kind), node
    if part == "on" and model in _STATE_MODEL_SET:
        return Verdicts, node
    return (_NESTED.get(part) if isinstance(part, str) else None), node


def model_at(path: Path_, raw: Any) -> type[BaseModel] | None:
    """The model that validates the mapping at `path` in the raw data."""
    model: type[BaseModel] | None = Workflow
    node = raw
    parts = list(path)
    while parts and model is not None:
        part = parts.pop(0)
        model, node = _child(model, part, parts, _descend(node, part))
    return model


def _tags_after(out: list[str | int], part: Any) -> frozenset[str]:
    """The discriminator tag pydantic puts in `loc` after `part`, if any."""
    parent = out[-2] if len(out) > 1 else None
    if isinstance(part, int) and parent in ("steps", "parallel"):
        return STEP_TAGS
    if len(out) == 2 and parent == "states":
        return STATE_TAGS
    if len(out) == 4 and parent == "on" and out[0] == "states":
        return SIGNAL_TAGS
    return frozenset()


def clean_loc(loc: tuple[Any, ...], raw: Any) -> Path_:
    """Drop the discriminator tags pydantic puts in `loc`: one step-kind tag
    after each list index under steps/parallel, then an action-name tag;
    one state-kind tag after a state name; one signal tag after a key of a
    human state's `on:`; and the `[key]` marker of a bad map key."""
    out: list[str | int] = []
    skip: frozenset[str] = frozenset()
    for part in loc:
        if part in skip:
            skip = _ACTION_TAGS if part == "action" else frozenset()
            continue
        if part == "[key]":
            continue
        out.append(part)
        skip = _tags_after(out, part)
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


def _keys_of(model: type[BaseModel]) -> tuple[str, ...]:
    """The keys a model takes, as written in the file (aliases)."""
    keys = tuple(f.alias or n for n, f in model.model_fields.items())
    if model in _STATE_MODEL_SET:  # a state's name is its key
        keys = tuple(k for k in keys if k != "name")
    return keys


def _extra(d: _Draft, err: dict, located: Located) -> None:
    key = str(d.path[-1])
    parent = d.path[:-1]
    if d.item_model and len(parent) == 1 and isinstance(parent[0], int):
        model: type[BaseModel] | None = d.item_model
    else:
        model = model_at(parent, located.data)
    d.allowed = _keys_of(model) if model else ()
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


def _state_kind(d: _Draft, err: dict, located: Located) -> None:
    value = _value_at(d.path, located.data)
    found = found_kind_keys(value)
    d.allowed = STATE_KIND_KEYS
    if not isinstance(value, dict):
        d.message = "a state must be a mapping"
    elif found == ["action"]:
        d.message = "an action cannot be a state by itself"
        d.hint = "put it in the state's steps:"
    elif found:
        d.message = "state has more than one kind key: " + ", ".join(found)
    else:
        d.message = "state has no kind key"
        hints = (did_you_mean(str(k), STATE_KIND_KEYS) for k in value)
        d.hint = next((h for h in hints if h), None)


def _action(d: _Draft, err: dict, located: Located) -> None:
    """An unknown tag of a key-discriminated union: an action or a signal."""
    ctx = err.get("ctx") or {}
    tag = ctx.get("tag", "")
    key = ctx.get("discriminator", "'action'").strip("'")
    d.allowed = tuple(_QUOTED.findall(ctx.get("expected_tags", "")))
    d.message = f'unknown {"signal type" if key == "type" else key} "{tag}"'
    d.hint = did_you_mean(tag, d.allowed)
    d.path = (*d.path, key)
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
    "state_kind": _state_kind,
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
