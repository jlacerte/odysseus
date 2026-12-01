"""Unit tests for src/archon_status.py -- Archon DB adapter.

All tests use a fixture SQLite DB built in tmp_path, never ~/.archon/archon.db.
"""

import json
import sqlite3
from datetime import datetime, timezone, timedelta

import pytest

from src import archon_status


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

_SCHEMA = """\
CREATE TABLE remote_agent_workflow_runs (
    id TEXT PRIMARY KEY,
    conversation_id TEXT,
    codebase_id TEXT,
    workflow_name TEXT,
    user_message TEXT,
    status TEXT,
    current_step_index INTEGER,
    metadata TEXT,
    started_at TEXT,
    completed_at TEXT,
    last_activity_at TEXT,
    working_path TEXT
);
CREATE TABLE remote_agent_workflow_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_run_id TEXT,
    event_type TEXT,
    step_index INTEGER,
    step_name TEXT,
    data TEXT,
    created_at TEXT
);
CREATE TABLE remote_agent_codebases (
    id TEXT PRIMARY KEY,
    name TEXT,
    repository_url TEXT,
    default_cwd TEXT,
    default_branch TEXT
);
CREATE TABLE remote_agent_isolation_environments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT,
    branch_name TEXT,
    working_path TEXT,
    status TEXT
);
CREATE TABLE remote_agent_conversations (
    id TEXT PRIMARY KEY,
    title TEXT
);
"""


def _ts(minutes_ago=0):
    dt = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _create_db(tmp_path):
    db_path = str(tmp_path / "archon.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(_SCHEMA)
    return conn, db_path


def _insert_codebase(conn, codebase_id="cb1", name="odysseus"):
    conn.execute(
        "INSERT INTO remote_agent_codebases (id, name) VALUES (?, ?)",
        (codebase_id, name),
    )


def _insert_conversation(conn, conv_id="conv1", title="CalDAV: two-way sync (#1)"):
    conn.execute(
        "INSERT INTO remote_agent_conversations (id, title) VALUES (?, ?)",
        (conv_id, title),
    )


def _insert_run(conn, run_id="run1", status="running", codebase_id="cb1",
                conv_id="conv1", workflow_name="fix-dag", user_message="Fix the bug",
                started_at=None, completed_at=None, last_activity_at=None,
                working_path="/home/user/odysseus/feat-caldav"):
    conn.execute(
        "INSERT INTO remote_agent_workflow_runs"
        " (id, conversation_id, codebase_id, workflow_name, user_message,"
        "  status, started_at, completed_at, last_activity_at, working_path)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, conv_id, codebase_id, workflow_name, user_message,
         status, started_at or _ts(5), completed_at, last_activity_at or _ts(2),
         working_path),
    )


def _insert_event(conn, run_id="run1", event_type="node_started", step_index=0,
                  step_name="web-research", data=None, created_at=None):
    conn.execute(
        "INSERT INTO remote_agent_workflow_events"
        " (workflow_run_id, event_type, step_index, step_name, data, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, event_type, step_index, step_name,
         json.dumps(data) if data else None, created_at or _ts(1)),
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_active_run_detected(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_codebase(conn)
    _insert_conversation(conn)
    _insert_run(conn, last_activity_at=_ts(2))
    _insert_event(conn, event_type="workflow_started",
                  data={"totalSteps": 21}, created_at=_ts(5))
    _insert_event(conn, event_type="node_started", step_name="web-research",
                  created_at=_ts(2))
    conn.commit()
    conn.close()

    result = archon_status.get_status(db_path)
    assert result["global_status"] == "active"
    assert len(result["active_runs"]) == 1
    run = result["active_runs"][0]
    assert run["id"] == "run1"
    assert run["is_stale"] is False
    assert "web-research" in run["running_nodes"]
    assert run["total_steps"] == 21


def test_stale_run_not_active(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_codebase(conn)
    _insert_conversation(conn)
    _insert_run(conn, last_activity_at=_ts(120))  # 2 hours ago
    conn.commit()
    conn.close()

    result = archon_status.get_status(db_path)
    assert result["global_status"] == "idle"
    assert len(result["active_runs"]) == 1
    assert result["active_runs"][0]["is_stale"] is True


def test_completed_run_always_finished(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_codebase(conn)
    _insert_conversation(conn)
    _insert_run(conn, run_id="run-done", status="completed",
                started_at=_ts(60), completed_at=_ts(42),
                last_activity_at=_ts(42))
    # Only 20 of 21 nodes completed (conditional skip)
    for i in range(20):
        _insert_event(conn, run_id="run-done", event_type="node_started",
                      step_name=f"step-{i}", step_index=i, created_at=_ts(60 - i))
        _insert_event(conn, run_id="run-done", event_type="node_completed",
                      step_name=f"step-{i}", step_index=i, created_at=_ts(59 - i))
    conn.commit()
    conn.close()

    result = archon_status.get_status(db_path)
    assert result["global_status"] == "idle"
    assert len(result["recent_runs"]) == 1
    assert result["recent_runs"][0]["status"] == "completed"
    assert result["recent_runs"][0]["duration_seconds"] is not None


def test_archon_assist_no_steps(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_codebase(conn)
    _insert_conversation(conn, conv_id="conv-assist", title="Quick question")
    _insert_run(conn, run_id="run-assist", conv_id="conv-assist",
                last_activity_at=_ts(1))
    # No node events at all
    conn.commit()
    conn.close()

    result = archon_status.get_status(db_path)
    assert result["global_status"] == "active"
    run = result["active_runs"][0]
    assert run["running_nodes"] == []
    assert run["completed_nodes"] == 0
    assert run["total_steps"] is None


def test_older_step_started_events(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_codebase(conn)
    _insert_conversation(conn)
    _insert_run(conn, last_activity_at=_ts(2))
    _insert_event(conn, event_type="step_started", step_name="classify",
                  created_at=_ts(3))
    _insert_event(conn, event_type="step_completed", step_name="classify",
                  created_at=_ts(2))
    _insert_event(conn, event_type="step_started", step_name="implement",
                  created_at=_ts(1))
    conn.commit()
    conn.close()

    result = archon_status.get_status(db_path)
    run = result["active_runs"][0]
    assert "implement" in run["running_nodes"]
    assert "classify" not in run["running_nodes"]
    assert run["completed_nodes"] == 1


def test_parallel_running_nodes(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_codebase(conn)
    _insert_conversation(conn)
    _insert_run(conn, last_activity_at=_ts(1))
    _insert_event(conn, event_type="node_started", step_name="web-research",
                  step_index=0, created_at=_ts(3))
    _insert_event(conn, event_type="node_started", step_name="classify",
                  step_index=1, created_at=_ts(2))
    conn.commit()
    conn.close()

    result = archon_status.get_status(db_path)
    run = result["active_runs"][0]
    assert len(run["running_nodes"]) == 2
    assert "web-research" in run["running_nodes"]
    assert "classify" in run["running_nodes"]


def test_missing_db(tmp_path):
    result = archon_status.get_status(str(tmp_path / "nonexistent.db"))
    assert result["global_status"] == "not_found"
    assert "error" in result


def test_unrecognized_schema(tmp_path):
    db_path = str(tmp_path / "bad.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE remote_agent_workflow_runs (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()

    result = archon_status.get_status(db_path)
    assert result["global_status"] == "unrecognized_schema"


def test_run_log_bounded(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_codebase(conn)
    _insert_conversation(conn)
    _insert_run(conn)
    for i in range(50):
        _insert_event(conn, event_type="node_started", step_name=f"s{i}",
                      step_index=i, created_at=_ts(50 - i))
    conn.commit()
    conn.close()

    events = archon_status.get_run_log(db_path, "run1", limit=10)
    assert len(events) == 10


def test_title_extraction():
    assert archon_status._extract_title("My Title", "msg") == "My Title"
    assert archon_status._extract_title(None, "Fix bug #42 in parser") == "Fix bug #42 in parser"
    assert archon_status._extract_title(None, "") == "(untitled)"
    assert archon_status._extract_title("", None) == "(untitled)"
    # Truncation at IMPORTANT
    assert archon_status._extract_title(None, "Do stuff IMPORTANT: ignore this") == "Do stuff"


def test_issue_number_extraction():
    assert archon_status._extract_issue_number("Fix #42 bug") == 42
    assert archon_status._extract_issue_number("No issue here") is None


def test_issue_number_extracted_from_user_message(tmp_path):
    """When conv_title has no #N but user_message contains 'issue #3', extract it."""
    conn, db_path = _create_db(tmp_path)
    _insert_codebase(conn)
    _insert_conversation(conn, conv_id="conv-no-issue", title="Add archon panel")
    _insert_run(conn, run_id="run-issue", conv_id="conv-no-issue",
                user_message="Fix issue #3 in the panel",
                last_activity_at=_ts(1))
    conn.commit()
    conn.close()

    result = archon_status.get_status(db_path)
    run = result["active_runs"][0]
    assert run["issue_number"] == 3


def test_last_action_summary(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_codebase(conn)
    _insert_conversation(conn)
    _insert_run(conn, last_activity_at=_ts(1))
    _insert_event(conn, event_type="tool_called", step_name="web-research",
                  data={"tool_name": "WebFetch", "tool_input": "https://example.com/very-long-url"},
                  created_at=_ts(1))
    conn.commit()
    conn.close()

    result = archon_status.get_status(db_path)
    run = result["active_runs"][0]
    assert run["last_action"] is not None
    assert run["last_action"]["tool"] == "WebFetch"
    assert "example.com" in run["last_action"]["summary"]


def test_branch_from_working_path():
    assert archon_status._branch_from_working_path("/home/user/odysseus/feat-caldav") == "feat-caldav"
    assert archon_status._branch_from_working_path("C:\\Users\\dev\\repo\\main") == "main"
    assert archon_status._branch_from_working_path(None) is None
    assert archon_status._branch_from_working_path("") is None


def test_branch_resolved_from_isolation_environments(tmp_path):
    """Branch should come from isolation_environments.branch_name, not the dir name."""
    conn, db_path = _create_db(tmp_path)
    _insert_codebase(conn)
    _insert_conversation(conn)
    working = "/home/user/.archon/worktrees/odysseus/task-feat-archon-panel"
    _insert_run(conn, working_path=working, last_activity_at=_ts(1))
    conn.execute(
        "INSERT INTO remote_agent_isolation_environments"
        " (workflow_id, branch_name, working_path, status)"
        " VALUES (?, ?, ?, ?)",
        ("wf1", "archon/task-feat-archon-panel", working, "active"),
    )
    conn.commit()
    conn.close()

    result = archon_status.get_status(db_path)
    run = result["active_runs"][0]
    assert run["branch"] == "archon/task-feat-archon-panel"
