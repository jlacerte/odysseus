"""Agent routing: FR/EN task requests select manage_calendar, not manage_tasks."""

from src.action_intents import classify_tool_intent


def test_en_add_task_to_calendar_routes_to_calendar():
    intent = classify_tool_intent("add a task to my Tasks list")
    assert intent.needs_tools
    assert intent.category == "calendar"


def test_en_add_todo_to_calendar_routes_to_calendar():
    intent = classify_tool_intent("add a to-do to my calendar")
    assert intent.needs_tools
    assert intent.category == "calendar"


def test_fr_ajoute_tache_routes_to_calendar():
    intent = classify_tool_intent("ajoute une tache dans ma liste Tasks de Nextcloud")
    assert intent.needs_tools
    assert intent.category == "calendar"


def test_fr_ajoute_todo_routes_to_calendar():
    intent = classify_tool_intent("ajoute un to-do dans mon calendrier")
    assert intent.needs_tools
    assert intent.category == "calendar"


def test_fr_cree_tache_routes_to_calendar():
    intent = classify_tool_intent("cree une tache acheter du lait")
    assert intent.needs_tools
    assert intent.category == "calendar"


def test_en_create_task_in_nextcloud_routes_to_calendar():
    intent = classify_tool_intent("create a task in my Nextcloud task list")
    assert intent.needs_tools
    assert intent.category == "calendar"


def test_scheduled_automation_still_routes_to_notes():
    """'add a note' without CalDAV/list context should still match notes."""
    intent = classify_tool_intent("add a note to my checklist")
    assert intent.needs_tools
    assert intent.category == "notes"
