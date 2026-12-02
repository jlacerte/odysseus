"""Unit tests for routes/archon_routes.py -- API endpoints.

Stubs archon_status and archon_watcher to avoid needing a real Archon DB.
"""

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from datetime import datetime, timezone, timedelta

import pytest

from src import archon_pr_status, archon_status, archon_watcher


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

_SCHEMA = """\
CREATE TABLE remote_agent_workflow_runs (
    id TEXT PRIMARY KEY, conversation_id TEXT, codebase_id TEXT,
    workflow_name TEXT, user_message TEXT, status TEXT,
    current_step_index INTEGER, metadata TEXT,
    started_at TEXT, completed_at TEXT, last_activity_at TEXT, working_path TEXT
);
CREATE TABLE remote_agent_workflow_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, workflow_run_id TEXT,
    event_type TEXT, step_index INTEGER, step_name TEXT, data TEXT, created_at TEXT
);
CREATE TABLE remote_agent_codebases (id TEXT PRIMARY KEY, name TEXT,
    repository_url TEXT, default_cwd TEXT, default_branch TEXT);
CREATE TABLE remote_agent_isolation_environments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, workflow_id TEXT,
    branch_name TEXT, working_path TEXT, status TEXT);
CREATE TABLE remote_agent_conversations (id TEXT PRIMARY KEY, title TEXT);
"""


class _AdminRequest(SimpleNamespace):
    """Fake request that passes require_admin."""
    def __init__(self):
        super().__init__(
            headers={},
            state=SimpleNamespace(current_user="admin"),
            app=SimpleNamespace(state=SimpleNamespace(
                auth_manager=SimpleNamespace(
                    is_configured=True,
                    is_admin=lambda u: u == "admin",
                ),
            )),
        )


class _NonAdminRequest(SimpleNamespace):
    """Fake request that fails require_admin."""
    def __init__(self):
        super().__init__(
            headers={},
            state=SimpleNamespace(current_user="user"),
            app=SimpleNamespace(state=SimpleNamespace(
                auth_manager=SimpleNamespace(
                    is_configured=True,
                    is_admin=lambda u: False,
                ),
            )),
        )


def _ts(minutes_ago=0):
    dt = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture
def archon_routes():
    fastapi = pytest.importorskip("fastapi")
    from routes.archon_routes import setup_archon_routes
    router = setup_archon_routes()

    def endpoint(path, method="GET"):
        for route in router.routes:
            if getattr(route, "path", "") == path and method in getattr(route, "methods", set()):
                return route.endpoint
        raise AssertionError(f"{method} {path} not found in router")

    return endpoint, fastapi.HTTPException


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_status_requires_admin(archon_routes):
    endpoint_fn, http_exc = archon_routes
    get_status = endpoint_fn("/api/archon/status")

    with pytest.raises(http_exc) as exc:
        asyncio.run(get_status(_NonAdminRequest()))
    assert exc.value.status_code == 403


def test_status_returns_data(archon_routes, tmp_path, monkeypatch):
    endpoint_fn, _ = archon_routes

    db_path = str(tmp_path / "archon.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(_SCHEMA)
    conn.commit()
    conn.close()

    monkeypatch.setattr(archon_status, "get_archon_db_path", lambda: db_path)

    get_status = endpoint_fn("/api/archon/status")
    result = asyncio.run(get_status(_AdminRequest()))
    assert result["status"] == "success"
    assert result["global_status"] == "idle"
    assert "active_runs" in result
    assert "recent_runs" in result


def test_badge_returns_state(archon_routes, tmp_path, monkeypatch):
    endpoint_fn, _ = archon_routes

    state_path = str(tmp_path / "state.json")
    archon_watcher.save_state(state_path, {
        **archon_watcher._DEFAULT_STATE,
        "pending_badge": "success",
    })
    monkeypatch.setattr(archon_watcher, "ARCHON_WATCHER_STATE_FILE", state_path)

    get_badge = endpoint_fn("/api/archon/badge")
    result = asyncio.run(get_badge(_AdminRequest()))
    assert result["status"] == "success"
    assert result["pending_badge"] == "success"


def test_badge_clear_works(archon_routes, tmp_path, monkeypatch):
    endpoint_fn, _ = archon_routes

    state_path = str(tmp_path / "state.json")
    archon_watcher.save_state(state_path, {
        **archon_watcher._DEFAULT_STATE,
        "pending_badge": "error",
    })
    monkeypatch.setattr(archon_watcher, "ARCHON_WATCHER_STATE_FILE", state_path)

    clear_badge = endpoint_fn("/api/archon/badge/clear", "POST")
    result = asyncio.run(clear_badge(_AdminRequest()))
    assert result["status"] == "success"

    state = archon_watcher.load_state(state_path)
    assert state["pending_badge"] is None


def test_log_requires_admin(archon_routes):
    endpoint_fn, http_exc = archon_routes
    get_log = endpoint_fn("/api/archon/log/{run_id}")

    with pytest.raises(http_exc) as exc:
        asyncio.run(get_log(_NonAdminRequest(), run_id="run1"))
    assert exc.value.status_code == 403


def test_log_returns_events(archon_routes, tmp_path, monkeypatch):
    endpoint_fn, _ = archon_routes

    db_path = str(tmp_path / "archon.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(_SCHEMA)
    conn.commit()
    conn.close()

    monkeypatch.setattr(archon_status, "get_archon_db_path", lambda: db_path)

    get_log = endpoint_fn("/api/archon/log/{run_id}")
    result = asyncio.run(get_log(_AdminRequest(), run_id="nonexistent"))
    assert result["status"] == "success"
    assert result["events"] == []


def test_badge_requires_admin(archon_routes):
    endpoint_fn, http_exc = archon_routes
    get_badge = endpoint_fn("/api/archon/badge")

    with pytest.raises(http_exc) as exc:
        asyncio.run(get_badge(_NonAdminRequest()))
    assert exc.value.status_code == 403


def test_badge_clear_requires_admin(archon_routes):
    endpoint_fn, http_exc = archon_routes
    clear_badge = endpoint_fn("/api/archon/badge/clear", "POST")

    with pytest.raises(http_exc) as exc:
        asyncio.run(clear_badge(_NonAdminRequest()))
    assert exc.value.status_code == 403


def test_missing_db_returns_not_found_status(archon_routes, tmp_path, monkeypatch):
    endpoint_fn, _ = archon_routes

    monkeypatch.setattr(archon_status, "get_archon_db_path",
                        lambda: str(tmp_path / "nonexistent.db"))

    get_status = endpoint_fn("/api/archon/status")
    result = asyncio.run(get_status(_AdminRequest()))
    assert result["status"] == "success"
    assert result["global_status"] == "not_found"


def test_pr_status_requires_admin(archon_routes):
    endpoint_fn, http_exc = archon_routes
    get_pr_status = endpoint_fn("/api/archon/pr-status")

    with pytest.raises(http_exc) as exc:
        asyncio.run(get_pr_status(_NonAdminRequest()))
    assert exc.value.status_code == 403


def test_pr_status_returns_data(archon_routes, tmp_path, monkeypatch):
    endpoint_fn, _ = archon_routes

    db_path = str(tmp_path / "archon.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(_SCHEMA)
    conn.commit()
    conn.close()

    monkeypatch.setattr(archon_status, "get_archon_db_path", lambda: db_path)
    monkeypatch.setattr(archon_pr_status, "get_pr_statuses", lambda runs: {
        "run-1": {"pr_number": 7, "checks_state": "passed"},
    })

    get_pr_status = endpoint_fn("/api/archon/pr-status")
    result = asyncio.run(get_pr_status(_AdminRequest()))
    assert result["status"] == "success"
    assert "pr_statuses" in result
    assert result["pr_statuses"]["run-1"]["pr_number"] == 7
