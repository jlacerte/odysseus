"""VTODO pull sync coverage — mirrors test_caldav_bidirectional_sync.py for tasks.

Pins the invariants that keep CalDAV VTODO sync working without a live server.
"""

from datetime import datetime
from pathlib import Path

from src.caldav_writeback import build_task_ical


def test_task_to_ical_serializes_core_vtodo_fields():
    ical = build_task_ical({
        "uid": "task-123",
        "summary": "Buy groceries",
        "description": "milk, eggs, bread",
        "due": datetime(2026, 12, 2, 10, 0),
        "dtstart": None,
        "completed_at": None,
        "status": "needs-action",
        "percent_complete": None,
        "priority": 0,
        "categories": "",
        "all_day": False,
        "is_utc": True,
    })

    assert "BEGIN:VTODO" in ical and "END:VTODO" in ical
    assert "UID:task-123" in ical
    assert "SUMMARY:Buy groceries" in ical
    assert "STATUS:NEEDS-ACTION" in ical
    assert "DUE:20261202T100000Z" in ical
    assert "DESCRIPTION:milk" in ical


def test_caldav_pull_prune_skips_unsynced_or_pending_local_task_rows():
    source = Path("src/caldav_sync.py").read_text()

    # Tasks mirror the event prune guards
    assert "CalendarTask.remote_href.isnot(None)" in source
    assert "CalendarTask.caldav_sync_pending.is_(None)" in source
    assert 'existing.caldav_sync_pending in {"create", "update"}' in source


def test_http_task_writes_mark_pending_and_push_after_commit():
    source = Path("routes/calendar_routes.py").read_text()

    assert 'caldav_sync_pending="create" if cal.source == "caldav" else None' in source
    assert '_push_caldav_task_after_commit' in source
    assert '_record_caldav_delete_task_tombstone' in source


def test_agent_task_writes_share_caldav_push_path():
    source = Path("src/tools/calendar.py").read_text()

    assert "_push_caldav_task_after_commit" in source
    assert '_record_caldav_delete_task_tombstone' in source
    assert 'caldav_sync_pending="create" if cal.source == "caldav" else None' in source


def test_database_declares_calendar_task_model():
    source = Path("core/database.py").read_text()

    for needle in [
        "class CalendarTask",
        "class CalendarDeletedTask",
        '__tablename__ = "calendar_tasks"',
        '__tablename__ = "caldav_deleted_tasks"',
        "uid         = Column(String, primary_key=True",
        "due         = Column(DateTime",
        'status      = Column(String, default="needs-action")',
    ]:
        assert needle in source, f"Missing: {needle}"


def test_vtodo_pull_imports_status_and_completed():
    source = Path("src/caldav_sync.py").read_text()

    # The sync must handle VTODO status and completed fields
    assert 'comp.name != "VTODO"' in source or 'comp.name == "VTODO"' in source
    assert "task_status" in source
    assert "completed_dt" in source or "completed_raw" in source


def test_vtodo_pull_ignores_vevent():
    """VTODO processing coexists with VEVENT processing."""
    source = Path("src/caldav_sync.py").read_text()

    # Both VEVENT and VTODO loops exist
    assert 'comp.name != "VEVENT"' in source
    assert 'comp.name != "VTODO"' in source or 'comp.name == "VTODO"' in source
