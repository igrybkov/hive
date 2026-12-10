"""One way to export JSON Schema files (hive.yml and workflows).

Stdlib only: callers pass the schema dict their pydantic models produce.
"""

from __future__ import annotations

import json
from typing import Any

DIALECT = "https://json-schema.org/draft/2020-12/schema"


def document(schema: dict[str, Any], title: str) -> dict[str, Any]:
    """The schema with the dialect and a title, ready to ship."""
    return {"$schema": DIALECT, **schema, "title": title}


def dumps(schema: dict[str, Any]) -> str:
    """Stable text: shipped files are compared byte for byte in tests."""
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"
