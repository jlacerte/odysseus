"""VTODO write-back tests — mirrors test_caldav_writeback.py for tasks.

Unit-tests the pure pieces against fake caldav objects (no network).
"""

from datetime import datetime

from src.caldav_writeback import (
    build_task_ical,
    find_remote_calendar,
    push_task,
    _stable_cal_id,
)

REMOTE_URL = "https://p69-caldav.icloud.com/123/calendars/home/"
CAL_ID = _stable_cal_id(REMOTE_URL)


class FakeTask:
    def __init__(self, url="https://p69-caldav.icloud.com/123/calendars/home/task-1.ics"):
        self.url = url
        self.etag = '"abc123"'
        self.data = "OLD"
        self.saved = False
        self.deleted = False

    def save(self):
        self.saved = True

    def delete(self):
        self.deleted = True


class FakeTaskCalendar:
    def __init__(self, url, existing=None):
        self.url = url
        self._existing = existing
        self.saved_ical = None
        self.created = FakeTask(str(url).rstrip("/") + "/created.ics")

    def todo_by_uid(self, uid):
        if self._existing is None:
            raise Exception("not found")
        return self._existing

    def save_todo(self, ical):
        self.saved_ical = ical
        return self.created


def _task(**over):
    base = dict(
        uid="task-1", summary="Buy groceries", description="milk, eggs",
        due=datetime(2026, 12, 2, 10, 0), dtstart=None,
        completed_at=None, status="needs-action",
        percent_complete=None, priority=0, categories="",
        all_day=False, is_utc=True,
    )
    base.update(over)
    return base


def test_build_task_ical_has_vtodo_fields():
    ical = build_task_ical(_task())
    assert "BEGIN:VTODO" in ical and "END:VTODO" in ical
    assert "UID:task-1" in ical
    assert "SUMMARY:Buy groceries" in ical
    assert "STATUS:NEEDS-ACTION" in ical
    assert "DUE:20261202T100000Z" in ical


def test_build_task_ical_completed_has_timestamp():
    ical = build_task_ical(_task(
        status="completed",
        completed_at=datetime(2026, 11, 29, 15, 0),
        percent_complete=100,
    ))
    assert "STATUS:COMPLETED" in ical
    assert "COMPLETED:20261129T150000Z" in ical
    assert "PERCENT-COMPLETE:100" in ical


def test_build_task_ical_all_day_uses_date():
    ical = build_task_ical(_task(all_day=True, is_utc=False))
    assert "DUE;VALUE=DATE:20261202" in ical


def test_push_task_creates_on_remote():
    cal = FakeTaskCalendar(REMOTE_URL)
    result = push_task([cal], CAL_ID, _task())
    assert result["ok"]
    assert result.get("created")
    assert cal.saved_ical is not None
    assert "BEGIN:VTODO" in cal.saved_ical


def test_push_task_updates_existing():
    existing = FakeTask()
    cal = FakeTaskCalendar(REMOTE_URL, existing=existing)
    result = push_task([cal], CAL_ID, _task())
    assert result["ok"]
    assert result.get("updated")
    assert existing.saved
    assert "BEGIN:VTODO" in existing.data


def test_push_task_deletes_on_remote():
    existing = FakeTask()
    cal = FakeTaskCalendar(REMOTE_URL, existing=existing)
    result = push_task([cal], CAL_ID, _task(), delete=True)
    assert result["ok"]
    assert existing.deleted


def test_push_task_delete_absent_is_ok():
    cal = FakeTaskCalendar(REMOTE_URL)
    result = push_task([cal], CAL_ID, _task(), delete=True)
    assert result["ok"]
    assert "already absent" in result.get("note", "")


def test_build_task_ical_includes_categories():
    ical = build_task_ical(_task(categories="Work,Personal"))
    assert "CATEGORIES" in ical
    assert "Work" in ical
    assert "Personal" in ical


def test_build_task_ical_single_category():
    ical = build_task_ical(_task(categories="Work"))
    assert "CATEGORIES" in ical
    assert "Work" in ical


def test_build_task_ical_priority():
    ical = build_task_ical(_task(priority=1))
    assert "PRIORITY:1" in ical


def test_build_task_ical_no_priority_when_zero():
    ical = build_task_ical(_task(priority=0))
    assert "PRIORITY" not in ical


def test_push_task_missing_uid_returns_error():
    cal = FakeTaskCalendar(REMOTE_URL)
    result = push_task([cal], CAL_ID, {"summary": "no uid"})
    assert not result["ok"]
    assert "uid is required" in result["error"]


def test_push_task_no_matching_calendar_returns_error():
    cal = FakeTaskCalendar(REMOTE_URL)
    result = push_task([cal], "wrong-cal-id", _task())
    assert not result["ok"]
    assert "not found" in result["error"]
