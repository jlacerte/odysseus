"""Task REST API endpoint structural tests — mirrors test_caldav_bidirectional_sync.py patterns."""

from pathlib import Path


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
