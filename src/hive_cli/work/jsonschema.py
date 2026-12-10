"""JSON Schema for workflow files, generated from the pydantic models.

The package ships the result as `work/workflow.schema.json`; a test keeps the
file and the models in step. Editors pick it up through a
`# yaml-language-server: $schema=...` line.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import jsonschema
from .models import Workflow

SHIPPED = Path(__file__).parent / "workflow.schema.json"
dumps = jsonschema.dumps


def workflow_schema() -> dict[str, Any]:
    return jsonschema.document(Workflow.model_json_schema(), "hive work workflow")
