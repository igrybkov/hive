"""JSON Schema for hive.yml, generated from the settings models.

Shipped as `config/hive.schema.json`; a test keeps it in step with the models.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .settings import HiveSettings

SHIPPED = Path(__file__).parent / "hive.schema.json"
DIALECT = "https://json-schema.org/draft/2020-12/schema"


def hive_schema() -> dict[str, Any]:
    schema = HiveSettings.model_json_schema()
    schema["title"] = "hive.yml"
    return {"$schema": DIALECT, **schema}


def dumps(schema: dict[str, Any]) -> str:
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"
