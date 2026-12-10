"""JSON Schema for hive.yml, generated from the settings models.

Shipped as `config/hive.schema.json`; a test keeps it in step with the models.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import jsonschema
from .settings import HiveSettings

SHIPPED = Path(__file__).parent / "hive.schema.json"
dumps = jsonschema.dumps


def hive_schema() -> dict[str, Any]:
    return jsonschema.document(HiveSettings.model_json_schema(), "hive.yml")
