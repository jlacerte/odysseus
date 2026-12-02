from pathlib import Path


def test_toggle_listener_not_inside_render():
    """The tasks toggle click handler must not be re-attached on every _render() call.
    Verify that addEventListener for #cal-tasks-toggle is guarded or outside _render()."""
    source = Path("static/js/calendar.js").read_text(encoding="utf-8")
    assert "_handleTasksToggle" in source or "_tasksToggleBound" in source, \
        "Toggle listener must be guarded against re-attachment in _render()"


def test_toggle_listener_inside_wireAll():
    """The tasks toggle binding must live inside _wireAll(), not _render()."""
    import re
    source = Path("static/js/calendar.js").read_text(encoding="utf-8")
    wireall_match = re.search(r'function _wireAll\b.*?^}', source, re.DOTALL | re.MULTILINE)
    assert wireall_match, "_wireAll function must exist"
    assert '_handleTasksToggle' in wireall_match.group(), \
        "Toggle listener must be bound inside _wireAll()"


def test_inject_task_panel_in_all_renderers():
    """_injectTaskPanel() must be called in every async view renderer."""
    import re
    source = Path("static/js/calendar.js").read_text(encoding="utf-8")
    renderers = ['_renderMonth', '_renderWeek', '_renderAgenda', '_renderSearch', '_renderYear']
    for name in renderers:
        pattern = rf'async function {name}\b.*?_injectTaskPanel\(\)'
        assert re.search(pattern, source, re.DOTALL), \
            f"{name}() must call _injectTaskPanel()"


def test_bind_task_panel_events_only_on_creation():
    """_bindTaskPanelEvents() should only be called when the panel is freshly created,
    not on every _render() pass."""
    source = Path("static/js/calendar.js").read_text(encoding="utf-8")
    import re
    pattern = r"if \(!existing\)\s*\{[^}]*_bindTaskPanelEvents"
    assert re.search(pattern, source), \
        "_bindTaskPanelEvents() should be inside the if (!existing) block"
