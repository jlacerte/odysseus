"""Tests for _default_task_calendar selection logic."""

from unittest.mock import MagicMock, patch, PropertyMock
from pathlib import Path

import pytest


def _make_cal(id, name, source="caldav", owner="test"):
    cal = MagicMock()
    cal.id = id
    cal.name = name
    cal.source = source
    cal.owner = owner
    cal.color = "#000"
    return cal


def test_prefers_caldav_calendar_with_existing_tasks():
    """Priority 1: CalDAV calendar that already holds tasks."""
    from routes.calendar_routes import _default_task_calendar

    cal_a = _make_cal("a", "Personal", "caldav")
    cal_b = _make_cal("b", "Work", "caldav")

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [cal_a, cal_b]
    # cal_a has 0 tasks, cal_b has 3 tasks
    def count_side_effect(*args, **kwargs):
        mock = MagicMock()
        # Inspect the filter call to determine which calendar
        return mock
    db.query.return_value.filter.return_value.count.side_effect = [0, 3]

    result = _default_task_calendar(db, "test")
    assert result.id == "b"


def test_prefers_task_named_calendar():
    """Priority 2: CalDAV calendar named 'Tasks' or 'Taches'."""
    from routes.calendar_routes import _default_task_calendar

    cal_a = _make_cal("a", "Personal", "caldav")
    cal_b = _make_cal("b", "Tasks", "caldav")

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [cal_a, cal_b]
    # Both have 0 tasks
    db.query.return_value.filter.return_value.count.return_value = 0

    result = _default_task_calendar(db, "test")
    assert result.id == "b"


def test_prefers_taches_named_calendar():
    """Priority 2: French 'Taches' also matches."""
    from routes.calendar_routes import _default_task_calendar

    cal_a = _make_cal("a", "Personal", "caldav")
    cal_b = _make_cal("b", "T\u00e2ches", "caldav")

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [cal_a, cal_b]
    db.query.return_value.filter.return_value.count.return_value = 0

    result = _default_task_calendar(db, "test")
    assert result.id == "b"


def test_skips_birthday_calendar():
    """Priority 3: Skip birthday/contact calendars."""
    from routes.calendar_routes import _default_task_calendar

    cal_a = _make_cal("a", "Contact birthdays", "caldav")
    cal_b = _make_cal("b", "Work", "caldav")

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [cal_a, cal_b]
    db.query.return_value.filter.return_value.count.return_value = 0

    result = _default_task_calendar(db, "test")
    assert result.id == "b"


def test_falls_back_to_ensure_default():
    """Priority 4: No CalDAV calendars -> falls back to _ensure_default_calendar."""
    from routes.calendar_routes import _default_task_calendar

    local_cal = _make_cal("local", "Personal", "local")

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [local_cal]

    with patch("routes.calendar_routes._ensure_default_calendar", return_value=local_cal) as mock_ensure:
        result = _default_task_calendar(db, "test")
        mock_ensure.assert_called_once_with(db, "test")
        assert result.id == "local"


def test_default_task_calendar_function_exists():
    """Structural: the function is importable."""
    source = Path("routes/calendar_routes.py").read_text()
    assert "def _default_task_calendar(" in source


def test_rest_create_task_uses_default_task_calendar():
    """REST POST /tasks uses _default_task_calendar when calendar_href is omitted."""
    source = Path("routes/calendar_routes.py").read_text()
    # Find the create_task endpoint section
    idx = source.index("async def create_task")
    section = source[idx:idx+500]
    assert "_default_task_calendar" in section


def test_agent_create_task_uses_default_task_calendar():
    """Agent create_task uses _default_task_calendar when calendar_href is omitted."""
    source = Path("src/tools/calendar.py").read_text()
    idx = source.index('elif action == "create_task"')
    section = source[idx:idx+800]
    assert "_default_task_calendar" in section


def test_list_calendars_exposes_default_task_href():
    """The /calendars endpoint returns default_task_href."""
    source = Path("routes/calendar_routes.py").read_text()
    assert "default_task_href" in source
