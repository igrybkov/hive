"""Shipped JSON Schemas match the models; the default workflow validates."""

from __future__ import annotations

import json

from hive_cli.config import jsonschema as hive_jsonschema
from hive_cli.work import jsonschema as wf_jsonschema
from hive_cli.work import lookup
from hive_cli.work.validate import load_workflow

REGEN = (
    "regenerate: uv run hive work schema > src/hive_cli/work/workflow.schema.json; "
    "uv run hive config schema > src/hive_cli/config/hive.schema.json"
)


def test_shipped_workflow_schema_matches_models():
    expected = wf_jsonschema.dumps(wf_jsonschema.workflow_schema())
    assert wf_jsonschema.SHIPPED.read_text() == expected, REGEN


def test_shipped_hive_schema_matches_models():
    expected = hive_jsonschema.dumps(hive_jsonschema.hive_schema())
    assert hive_jsonschema.SHIPPED.read_text() == expected, REGEN


def test_hive_schema_has_strict_work_section():
    schema = json.loads(hive_jsonschema.SHIPPED.read_text())
    work = schema["$defs"]["WorkConfig"]
    assert work["additionalProperties"] is False
    assert set(work["properties"]) == {
        "workflow_by_label",
        "artifacts",
        "agent_auth",
        "shell_env_deny",
        "forge_identity",
        "forge_reports",
        "gitea",
        "usage_limit_max_wait",
        "ticket_source",
        "state_labels",
        "answer_quiet_period",
    }


def test_state_labels_take_issue_labels_only():
    from hive_cli.config.work import WorkConfig

    ok = WorkConfig.lenient(
        {"state_labels": {"arch-review": {"type": "issue_label", "label": "arch"}}}
    )
    assert not ok._problems and ok.state_labels["arch-review"].label == "arch"
    field = {"type": "project_field", "label": "x"}
    assert WorkConfig.lenient({"state_labels": {"a": field}})._problems
    extra = {"type": "issue_label", "label": "x", "color": "red"}
    assert WorkConfig.lenient({"state_labels": {"a": extra}})._problems


def test_answer_quiet_period_defaults_to_five_minutes_and_is_positive():
    from hive_cli.config.work import WorkConfig

    assert WorkConfig().answer_quiet_period == "5m"
    assert WorkConfig.lenient({"answer_quiet_period": "0s"})._problems
    assert WorkConfig.lenient({"answer_quiet_period": 0})._problems
    assert not WorkConfig.lenient({"answer_quiet_period": "1h30m"})._problems


def test_workflow_schema_forbids_unknown_keys_everywhere():
    schema = json.loads(wf_jsonschema.SHIPPED.read_text())
    assert schema["additionalProperties"] is False
    for name, definition in schema["$defs"].items():
        assert definition.get("additionalProperties") is False, name


def test_action_enum_comes_from_the_registry():
    text = wf_jsonschema.SHIPPED.read_text()
    assert '"open_pr"' in text and '"mark_pr_ready"' in text


def test_shipped_default_workflow_is_valid(tmp_path):
    loaded = load_workflow(lookup.find("default", None), repo_root=None, home=tmp_path)
    assert loaded.issues == []


def _branch_matches(definition: dict, value: dict) -> bool:
    """A required-keys check of one oneOf branch: enough to see whether the
    state forms exclude each other."""
    if not set(value) <= set(definition.get("properties", {})):
        return False
    if not set(definition.get("required", [])) <= set(value):
        return False
    alternatives = definition.get("anyOf") or [{}]
    return any(set(a.get("required", [])) <= set(value) for a in alternatives)


def test_each_board_state_matches_exactly_one_schema_form():
    from pathlib import Path

    from hive_cli.work.yamlpos import load

    schema = json.loads(wf_jsonschema.SHIPPED.read_text())
    states = schema["properties"]["states"]["anyOf"][0]["patternProperties"]
    (forms,) = states.values()
    defs = [schema["$defs"][f["$ref"].rsplit("/", 1)[1]] for f in forms["oneOf"]]
    board = Path(__file__).parent / "fixtures" / "work" / "states" / "board.yml"
    for name, state in load(board.read_text()).data["states"].items():
        matches = [d["title"] for d in defs if _branch_matches(d, state)]
        assert len(matches) == 1, (name, matches)


def test_workflow_schema_needs_steps_or_states():
    schema = json.loads(wf_jsonschema.SHIPPED.read_text())
    assert schema["oneOf"] == [{"required": ["steps"]}, {"required": ["states"]}]
