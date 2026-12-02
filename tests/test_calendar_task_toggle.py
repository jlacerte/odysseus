from pathlib import Path


def test_toggle_listener_not_inside_render():
    """The tasks toggle click handler must not be re-attached on every _render() call.
    Verify that addEventListener for #cal-tasks-toggle is guarded or outside _render()."""
    source = Path("static/js/calendar.js").read_text(encoding="utf-8")
    assert "_handleTasksToggle" in source or "_tasksToggleBound" in source, \
        "Toggle listener must be guarded against re-attachment in _render()"


def test_bind_task_panel_events_only_on_creation():
    """_bindTaskPanelEvents() should only be called when the panel is freshly created,
    not on every _render() pass."""
    source = Path("static/js/calendar.js").read_text(encoding="utf-8")
    import re
    pattern = r"if \(!existing\)\s*\{[^}]*_bindTaskPanelEvents"
    assert re.search(pattern, source), \
        "_bindTaskPanelEvents() should be inside the if (!existing) block"
