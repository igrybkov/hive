"""JSON Schema for workflow files, generated from the pydantic models.

The package ships the result as `work/workflow.schema.json`; a test keeps the
file and the models in step. Editors pick it up through a
`# yaml-language-server: $schema=...` line.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import Workflow

SHIPPED = Path(__file__).parent / "workflow.schema.json"
DIALECT = "https://json-schema.org/draft/2020-12/schema"


def workflow_schema() -> dict[str, Any]:
    return {"$schema": DIALECT, **Workflow.model_json_schema()}


def dumps(schema: dict[str, Any]) -> str:
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"
