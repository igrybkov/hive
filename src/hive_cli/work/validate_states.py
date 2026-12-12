"""Cross-state checks of a `states:` workflow, on the raw YAML.

Like the step checks in validate.py, they still run when the schema fails
elsewhere: every target names a known state, `start` names a state of this
workflow, no state takes a built-in name, and every state is reachable from
the start (a warning). The shape of each state (one of next/on/moves, a
human state needs moves or signals, `on` keys) is the schema's job.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from .issues import Issue, format_path
from .models import BUILTIN_STATES
from .templates import did_you_mean
from .yamlpos import Located, Path_

AddIssue = Callable[..., None]


def _on_targets(base: Path_, state: dict) -> Iterator[tuple[Path_, Any, bool]]:
    on = state.get("on")
    if not isinstance(on, dict):
        return
    if state.get("human"):  # a signal's key is its target
        for key in on:
            yield (*base, "on", key), key, True
        return
    for key in ("pass", "fail"):
        if key in on:
            yield (*base, "on", key), on[key], False


def _targets(name: str, state: Any) -> Iterator[tuple[Path_, Any, bool]]:
    """(path, target, at the key) for every state a state can lead to."""
    base: Path_ = ("states", name)
    if not isinstance(state, dict):
        return
    for key in ("next", "on_cap"):
        if key in state:
            yield (*base, key), state[key], False
    moves = state.get("moves")
    if isinstance(moves, list):
        for index, move in enumerate(moves):
            yield (*base, "moves", index), move, False
    yield from _on_targets(base, state)


def _edges(states: dict) -> dict[str, list[str]]:
    """Ordinary routes: every target but on_cap, which only a cap takes."""
    return {
        name: [
            t
            for path, t, _ in _targets(name, state)
            if isinstance(t, str) and path[-1] != "on_cap"
        ]
        for name, state in states.items()
    }


def _is_agent(states: dict, name: str) -> bool:
    state = states.get(name)
    return isinstance(state, dict) and not state.get("human")


def _closure(edges: dict[str, list[str]], seen: set[str], keep: Any) -> set[str]:
    """`seen` plus every state reachable from it through states `keep` takes."""
    todo = list(seen)
    while todo:
        for target in edges.get(todo.pop(), []):
            if target not in seen and keep(target):
                seen.add(target)
                todo.append(target)
    return seen


def _on_agent_cycle(states: dict, edges: dict[str, list[str]], name: str) -> bool:
    """A cap fires only on an agent state that an agent-only cycle re-enters."""
    if not _is_agent(states, name):
        return False
    agents = [t for t in edges.get(name, []) if _is_agent(states, t)]
    return name in _closure(edges, set(agents), lambda t: _is_agent(states, t))


def _reachable(states: dict, start: str, on_cap: Any) -> set[str]:
    edges = _edges(states)
    seen = _closure(edges, {start}, lambda _: True)
    while True:
        caps = set()
        for name in seen:
            if name in states and _on_agent_cycle(states, edges, name):
                target = states[name].get("on_cap") or on_cap
                if isinstance(target, str) and target not in seen:
                    caps.add(target)
        if not caps:
            return seen
        seen = _closure(edges, seen | caps, lambda _: True)


def _label(path: Path_, at_key: bool) -> str:
    """How an error names the field: next, on_cap, moves, on, on.pass."""
    if at_key or isinstance(path[-1], int):
        return str(path[-2])
    if len(path) > 1 and path[-2] == "on":
        return f"on.{path[-1]}"
    return str(path[-1])


# hive's own ticket statuses that are not states: a local ticket keeps its
# state in the same `status:` field, so a state can't take these names.
HIVE_STATUSES = ("ready", "in-progress", "needs-input", "failed")


def _check_names(states: dict, located: Located, add: AddIssue) -> None:
    for name in states:
        if name in BUILTIN_STATES:
            add(
                ("states", name),
                f'state "{name}" is built in: hive provides it',
                pos=located.key_pos(("states", name)),
                hint="rename the state, or move to the built-in one",
            )
        elif name in HIVE_STATUSES:
            add(
                ("states", name),
                f'state "{name}" is a hive ticket status',
                pos=located.key_pos(("states", name)),
                hint="rename the state, for example to todo or backlog",
            )


def _check_targets(raw: dict, located: Located, add: AddIssue) -> None:
    states = raw["states"]
    known = tuple(dict.fromkeys((*(str(n) for n in states), *BUILTIN_STATES)))
    pairs = [t for name in states for t in _targets(str(name), states[name])]
    if "on_cap" in raw:
        pairs.append((("on_cap",), raw["on_cap"], False))
    for path, target, at_key in pairs:
        if isinstance(target, str) and target not in known:
            add(
                path,
                f'{_label(path, at_key)} "{target}" is not a state',
                pos=located.key_pos(path) if at_key else None,
                allowed=known,
                hint=did_you_mean(target, known),
            )


def _warn_unreachable(
    raw: dict, start: str, located: Located, file: Any, warnings: list[Issue]
) -> None:
    states = raw["states"]
    reached = _reachable(states, start, raw.get("on_cap"))
    for name in states:
        if name in reached or name in BUILTIN_STATES:
            continue
        path = ("states", name)
        warnings.append(
            Issue(
                file,
                located.key_pos(path),
                format_path(path),
                f'state "{name}" is never reached from "{start}"',
                hint="add a next, on or moves that leads to it, or remove it",
            )
        )


def check(
    raw: dict,
    located: Located,
    file: Any,
    add: AddIssue,
    warnings: list[Issue],
) -> None:
    """Report problems through `add(path, message, **kw)`; append warnings."""
    states = raw.get("states")
    if not isinstance(states, dict) or not states:
        return
    _check_names(states, located, add)
    _check_targets(raw, located, add)
    defined = [str(name) for name in states]
    start = raw.get("start", defined[0])
    if not isinstance(start, str):
        return
    if start not in defined:
        add(
            ("start",),
            f'start "{start}" is not a state of this workflow',
            allowed=tuple(defined),
            hint=did_you_mean(start, defined),
        )
        return
    _warn_unreachable(raw, start, located, file, warnings)
