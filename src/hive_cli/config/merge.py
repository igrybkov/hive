"""Deep merge utility for configuration dictionaries."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

# Config sections that a higher layer replaces whole instead of merging into.
# Their keys only make sense together: a repo's `artifacts: {backend: forge}`
# must not inherit a global `bucket:` meant for the s3 backend.
REPLACE_WHOLE: frozenset[tuple[str, ...]] = frozenset(
    {
        ("work", "artifacts"),
        ("work", "forge_identity"),
    }
)


def deep_merge(
    base: dict[str, Any],
    override: dict[str, Any],
    replace_paths: Collection[tuple[str, ...]] = REPLACE_WHOLE,
    _path: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Deep merge two dictionaries.

    Nested dicts are merged recursively. Lists and other values are replaced.
    A dict at a path listed in ``replace_paths`` is replaced whole.

    Args:
        base: Base dictionary.
        override: Dictionary with values to override.
        replace_paths: Key paths (from the root) whose value is never merged.

    Returns:
        New dictionary with merged values.

    Examples:
        >>> deep_merge({"a": {"b": 1}}, {"a": {"c": 2}})
        {'a': {'b': 1, 'c': 2}}
        >>> deep_merge({"a": [1, 2]}, {"a": [3, 4]})
        {'a': [3, 4]}
        >>> deep_merge({"a": {"b": 1}}, {"a": {"c": 2}}, replace_paths=[("a",)])
        {'a': {'c': 2}}
    """
    result = base.copy()

    for key, value in override.items():
        path = (*_path, key)
        if (
            key in result
            and isinstance(result[key], dict)
            and isinstance(value, dict)
            and path not in replace_paths
        ):
            # Recursively merge nested dicts
            result[key] = deep_merge(result[key], value, replace_paths, path)
        else:
            # Replace value (including lists and replace-whole sections)
            result[key] = value

    return result
