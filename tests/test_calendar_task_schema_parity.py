"""Verify that the manage_calendar schema argument names match what the executor reads."""

import json
from pathlib import Path


def _get_manage_calendar_schema():
    """Extract the manage_calendar tool schema from tool_schemas.py."""
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    for tool in FUNCTION_TOOL_SCHEMAS:
        if tool.get("function", {}).get("name") == "manage_calendar":
            return tool["function"]["parameters"]["properties"]
    raise AssertionError("manage_calendar not found in ALL_TOOLS")


def test_create_task_schema_args_match_executor():
    """Model calling create_task with schema arg names must work."""
    props = _get_manage_calendar_schema()
    # The executor reads these exact keys from args
    executor_keys = {"summary", "due", "calendar_href", "calendar",
                     "description", "priority"}
    # All executor keys must be present in the schema
    missing = executor_keys - set(props.keys())
    assert not missing, f"Schema missing keys used by create_task executor: {missing}"
    # task_summary / task_due / task_uid must NOT be in the schema
    for stale in ("task_summary", "task_due", "task_status", "task_uid"):
        assert stale not in props, f"Stale key {stale!r} still in schema"


def test_complete_task_schema_args_match_executor():
    """complete_task needs uid in the schema."""
    props = _get_manage_calendar_schema()
    assert "uid" in props, "Schema must expose 'uid' for complete_task/delete_task"


def test_update_task_schema_args_match_executor():
    """update_task reads summary, description, due, status, priority, percent_complete, uid."""
    props = _get_manage_calendar_schema()
    executor_keys = {"uid", "summary", "description", "due", "status",
                     "priority", "percent_complete"}
    missing = executor_keys - set(props.keys())
    assert not missing, f"Schema missing keys used by update_task executor: {missing}"


def test_delete_task_schema_args_match_executor():
    """delete_task needs uid in the schema."""
    props = _get_manage_calendar_schema()
    assert "uid" in props
