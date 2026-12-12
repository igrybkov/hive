"""Load YAML and keep where every key and value starts.

`load()` returns the plain data (for pydantic) plus a map from a path like
("steps", 4, "action") to positions, so every error can name file:line:col.
PyYAML marks are 0-based; `Pos` is 1-based like editors show.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import yaml

Path_ = tuple[str | int, ...]


@dataclass(frozen=True)
class Pos:
    line: int
    column: int


@dataclass
class Located:
    """Parsed YAML plus positions. `problems` holds (pos, message) for YAML
    issues that still let parsing finish, such as duplicate keys."""

    data: Any
    keys: dict[Path_, Pos] = field(default_factory=dict)
    values: dict[Path_, Pos] = field(default_factory=dict)
    problems: list[tuple[Path_, Pos, str]] = field(default_factory=list)

    def key_pos(self, path: Path_) -> Pos | None:
        """Where the key of `path` starts (falls back to its value)."""
        return self.keys.get(path) or self.values.get(path)

    def value_pos(self, path: Path_) -> Pos | None:
        """Where the value at `path` starts, or its nearest known parent."""
        while True:
            if path in self.values:
                return self.values[path]
            if not path:
                return None
            path = path[:-1]


class YamlSyntaxError(Exception):
    def __init__(self, message: str, pos: Pos | None):
        super().__init__(message)
        self.pos = pos


def _pos(mark: yaml.Mark | None) -> Pos | None:
    return Pos(mark.line + 1, mark.column + 1) if mark else None


def _walk(node: yaml.Node, path: Path_, out: Located) -> None:
    out.values[path] = Pos(node.start_mark.line + 1, node.start_mark.column + 1)
    if isinstance(node, yaml.MappingNode):
        seen: set[str] = set()
        for key_node, value_node in node.value:
            key = key_node.value
            child = (*path, key)
            if key in seen:
                out.problems.append(
                    (child, _pos(key_node.start_mark), f'duplicate key "{key}"')
                )
            seen.add(key)
            out.keys[child] = _pos(key_node.start_mark)
            _walk(value_node, child, out)
    elif isinstance(node, yaml.SequenceNode):
        for index, item in enumerate(node.value):
            _walk(item, (*path, index), out)


class _Loader(yaml.SafeLoader):
    """SafeLoader whose mapping keys that read as booleans keep their text:
    YAML 1.1 reads a plain `on` as true, but a workflow key is a name."""

    def construct_mapping(self, node, deep=False):
        for key_node, _ in node.value:
            if isinstance(key_node, yaml.ScalarNode) and key_node.tag.endswith(":bool"):
                key_node.tag = "tag:yaml.org,2002:str"
        return super().construct_mapping(node, deep=deep)


def load(text: str) -> Located:
    """Parse one YAML document. Raises YamlSyntaxError with a position."""
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
        data = yaml.load(text, Loader=_Loader)  # noqa: S506 - a SafeLoader
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        problem = exc.problem or "invalid YAML"
        if exc.context:
            problem = f"{problem} ({exc.context})"
        raise YamlSyntaxError(problem, _pos(mark)) from exc
    except yaml.YAMLError as exc:
        raise YamlSyntaxError(str(exc), None) from exc
    out = Located(data=data)
    if node is not None:
        _walk(node, (), out)
    return out
