"""Agent task action structural tests — mirrors test_caldav_bidirectional_sync.py patterns."""

from pathlib import Path


def test_manage_calendar_list_tasks_action():
    source = Path("src/tools/calendar.py").read_text()
    assert 'elif action == "list_tasks"' in source
    assert "CalendarTask" in source


def test_manage_calendar_create_task_action():
    source = Path("src/tools/calendar.py").read_text()
    assert 'elif action == "create_task"' in source
    assert "summary is required for create_task" in source


def test_manage_calendar_complete_task_action():
    source = Path("src/tools/calendar.py").read_text()
    assert 'elif action == "complete_task"' in source
    assert 'task.status = "completed"' in source
    assert "task.completed_at" in source


def test_manage_calendar_delete_task_action():
    source = Path("src/tools/calendar.py").read_text()
    assert 'elif action == "delete_task"' in source
    assert "_record_caldav_delete_task_tombstone" in source


def test_agent_tool_selection_includes_task_keywords():
    source = Path("src/agent_loop.py").read_text(encoding="utf-8")
    # "vtodo", "to-do", "task", "tasks" should map to manage_calendar in the same tuple
    assert '"vtodo"' in source
    assert '"to-do"' in source
    # Find the line that contains both "vtodo" and "manage_calendar"
    for line in source.splitlines():
        if '"vtodo"' in line and '"manage_calendar"' in line:
            assert '"task"' in line, '"task" keyword missing from calendar tool routing'
            assert '"tasks"' in line, '"tasks" keyword missing from calendar tool routing'
            break
    else:
        raise AssertionError('"vtodo" and "manage_calendar" are not on the same line')


def test_agent_tool_error_message_lists_task_actions():
    source = Path("src/tools/calendar.py").read_text()
    assert "list_tasks" in source
    assert "create_task" in source
    assert "complete_task" in source
    assert "delete_task" in source
