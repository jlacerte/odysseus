"""Task REST API endpoint structural tests — mirrors test_caldav_bidirectional_sync.py patterns."""

from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError


def test_task_list_endpoint_exists():
    source = Path("routes/calendar_routes.py").read_text()
    assert '@router.get("/tasks")' in source
    assert "async def list_tasks" in source


def test_task_create_endpoint_exists():
    source = Path("routes/calendar_routes.py").read_text()
    assert '@router.post("/tasks")' in source
    assert "async def create_task" in source


def test_task_complete_endpoint_exists():
    source = Path("routes/calendar_routes.py").read_text()
    assert '@router.post("/tasks/{uid}/complete")' in source
    assert "async def complete_task" in source
    assert '@router.post("/tasks/{uid}/uncomplete")' in source
    assert "async def uncomplete_task" in source


def test_task_update_endpoint_exists():
    source = Path("routes/calendar_routes.py").read_text()
    assert '@router.put("/tasks/{uid}")' in source
    assert "async def update_task" in source


def test_task_delete_records_tombstone():
    source = Path("routes/calendar_routes.py").read_text()
    assert '@router.delete("/tasks/{uid}")' in source
    assert "_record_caldav_delete_task_tombstone" in source
    assert "async def delete_task" in source


def test_task_pydantic_models_exist():
    source = Path("routes/calendar_routes.py").read_text()
    assert "class TaskCreate(BaseModel)" in source
    assert "class TaskUpdate(BaseModel)" in source


def test_task_routes_registered_in_setup():
    from routes.calendar_routes import setup_calendar_routes
    router = setup_calendar_routes()
    paths = [route.path for route in router.routes]
    assert "/api/calendar/tasks" in paths
    assert "/api/calendar/tasks/{uid}" in paths
    assert "/api/calendar/tasks/{uid}/complete" in paths


def test_task_to_dict_serializes_all_fields():
    """_task_to_dict produces the expected JSON shape."""
    from routes.calendar_routes import _task_to_dict

    task = MagicMock()
    task.uid = "task-abc"
    task.calendar_id = "cal-1"
    task.summary = "Buy groceries"
    task.description = "milk, eggs"
    task.due = datetime(2026, 12, 2, 10, 0)
    task.is_utc = True
    task.dtstart = None
    task.completed_at = datetime(2026, 12, 1, 15, 0)
    task.status = "completed"
    task.percent_complete = 100
    task.priority = 1
    task.categories = "Work,Personal"
    task.related_to = "parent-uid"
    task.all_day = False
    task.origin = "caldav"
    task.calendar = MagicMock()
    task.calendar.name = "Home"

    d = _task_to_dict(task)

    assert d["uid"] == "task-abc"
    assert d["calendar_id"] == "cal-1"
    assert d["summary"] == "Buy groceries"
    assert d["due"] == "2026-12-02T10:00:00Z"
    assert d["completed_at"] == "2026-12-01T15:00:00Z"
    assert d["status"] == "completed"
    assert d["percent_complete"] == 100
    assert d["priority"] == 1
    assert d["categories"] == "Work,Personal"
    assert d["related_to"] == "parent-uid"
    assert d["all_day"] is False
    assert d["origin"] == "caldav"
    assert d["calendar"] == "Home"


def test_task_to_dict_handles_none_fields():
    """_task_to_dict handles None gracefully for optional fields."""
    from routes.calendar_routes import _task_to_dict

    task = MagicMock()
    task.uid = "task-xyz"
    task.calendar_id = "cal-1"
    task.summary = None
    task.description = None
    task.due = None
    task.is_utc = False
    task.dtstart = None
    task.completed_at = None
    task.status = None
    task.percent_complete = None
    task.priority = None
    task.categories = None
    task.related_to = None
    task.all_day = False
    task.origin = "local"
    task.calendar = None

    d = _task_to_dict(task)

    assert d["summary"] == ""
    assert d["description"] == ""
    assert d["due"] is None
    assert d["completed_at"] is None
    assert d["status"] == "needs-action"
    assert d["priority"] == 0
    assert d["categories"] == ""
    assert "calendar" not in d


def test_task_update_validates_status():
    """TaskUpdate rejects invalid status values."""
    from routes.calendar_routes import TaskUpdate

    valid = TaskUpdate(status="completed")
    assert valid.status == "completed"

    valid2 = TaskUpdate(status="needs-action")
    assert valid2.status == "needs-action"

    with pytest.raises(ValidationError):
        TaskUpdate(status="invalid-status")


def test_task_update_validates_priority_bounds():
    """TaskUpdate rejects priority outside 0-9."""
    from routes.calendar_routes import TaskUpdate

    valid = TaskUpdate(priority=0)
    assert valid.priority == 0

    valid2 = TaskUpdate(priority=9)
    assert valid2.priority == 9

    with pytest.raises(ValidationError):
        TaskUpdate(priority=-1)

    with pytest.raises(ValidationError):
        TaskUpdate(priority=10)


def test_task_update_validates_percent_complete_bounds():
    """TaskUpdate rejects percent_complete outside 0-100."""
    from routes.calendar_routes import TaskUpdate

    valid = TaskUpdate(percent_complete=0)
    assert valid.percent_complete == 0

    valid2 = TaskUpdate(percent_complete=100)
    assert valid2.percent_complete == 100

    with pytest.raises(ValidationError):
        TaskUpdate(percent_complete=-1)

    with pytest.raises(ValidationError):
        TaskUpdate(percent_complete=101)
