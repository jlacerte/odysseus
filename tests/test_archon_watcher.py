"""Unit tests for src/archon_watcher.py -- background watcher.

All tests use tmp_path for both fixture DB and state file.
"""

import json
import logging
import sqlite3
from datetime import datetime, timezone, timedelta

import pytest

from src import archon_watcher, archon_status


# ---------------------------------------------------------------------------
# Fixture helpers (same schema as test_archon_status)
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


def _ts(minutes_ago=0):
    dt = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _create_db(tmp_path):
    db_path = str(tmp_path / "archon.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(_SCHEMA)
    conn.execute("INSERT INTO remote_agent_codebases (id, name) VALUES ('cb1', 'odysseus')")
    conn.execute("INSERT INTO remote_agent_conversations (id, title) VALUES ('conv1', 'Test run #1')")
    return conn, db_path


def _insert_run(conn, run_id="run1", status="running", started_at=None,
                completed_at=None, last_activity_at=None):
    conn.execute(
        "INSERT INTO remote_agent_workflow_runs"
        " (id, conversation_id, codebase_id, workflow_name, user_message,"
        "  status, started_at, completed_at, last_activity_at, working_path)"
        " VALUES (?, 'conv1', 'cb1', 'fix', 'Fix bug', ?, ?, ?, ?, '/repo/main')",
        (run_id, status, started_at or _ts(10), completed_at,
         last_activity_at or _ts(2)),
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_first_start_no_badge(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_run(conn, run_id="existing-run", status="completed",
                completed_at=_ts(60), last_activity_at=_ts(60))
    conn.commit()
    conn.close()

    state_path = str(tmp_path / "state.json")
    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] is None
    assert "existing-run" in state["seen_completions"]


def test_completion_triggers_success_badge(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_run(conn, run_id="run-a", status="running", last_activity_at=_ts(2))
    conn.commit()
    conn.close()

    state_path = str(tmp_path / "state.json")
    # First poll: snapshot
    archon_watcher.poll_once(db_path, state_path)

    # Transition to completed
    conn2 = sqlite3.connect(db_path)
    conn2.execute("UPDATE remote_agent_workflow_runs SET status='completed',"
                  " completed_at=? WHERE id='run-a'", (_ts(0),))
    conn2.commit()
    conn2.close()

    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] == "success"


def test_failure_triggers_error_badge(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_run(conn, run_id="run-b", status="running", last_activity_at=_ts(2))
    conn.commit()
    conn.close()

    state_path = str(tmp_path / "state.json")
    archon_watcher.poll_once(db_path, state_path)

    conn2 = sqlite3.connect(db_path)
    conn2.execute("UPDATE remote_agent_workflow_runs SET status='failed',"
                  " completed_at=? WHERE id='run-b'", (_ts(0),))
    conn2.commit()
    conn2.close()

    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] == "error"


def test_cancel_triggers_error_badge(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_run(conn, run_id="run-c", status="running", last_activity_at=_ts(2))
    conn.commit()
    conn.close()

    state_path = str(tmp_path / "state.json")
    archon_watcher.poll_once(db_path, state_path)

    conn2 = sqlite3.connect(db_path)
    conn2.execute("UPDATE remote_agent_workflow_runs SET status='cancelled',"
                  " completed_at=? WHERE id='run-c'", (_ts(0),))
    conn2.commit()
    conn2.close()

    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] == "error"


def test_silence_triggers_error_badge_once(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_run(conn, run_id="run-silent", status="running",
                last_activity_at=_ts(45))  # 45 min ago > 30 min threshold
    conn.commit()
    conn.close()

    state_path = str(tmp_path / "state.json")
    archon_watcher.poll_once(db_path, state_path)  # first start

    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] == "error"
    assert "run-silent" in state["seen_silent"]

    # Second poll: should not re-trigger
    archon_watcher.clear_badge(state_path)
    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] is None  # already seen


def test_error_overrides_success(tmp_path):
    conn, db_path = _create_db(tmp_path)
    _insert_run(conn, run_id="run-ok", status="running", last_activity_at=_ts(2))
    _insert_run(conn, run_id="run-bad", status="running", last_activity_at=_ts(2))
    conn.commit()
    conn.close()

    state_path = str(tmp_path / "state.json")
    archon_watcher.poll_once(db_path, state_path)

    # Both complete: one success, one failure
    conn2 = sqlite3.connect(db_path)
    conn2.execute("UPDATE remote_agent_workflow_runs SET status='completed',"
                  " completed_at=? WHERE id='run-ok'", (_ts(0),))
    conn2.execute("UPDATE remote_agent_workflow_runs SET status='failed',"
                  " completed_at=? WHERE id='run-bad'", (_ts(0),))
    conn2.commit()
    conn2.close()

    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] == "error"


def test_clear_badge(tmp_path):
    state_path = str(tmp_path / "state.json")
    archon_watcher.save_state(state_path, {
        **archon_watcher._DEFAULT_STATE,
        "pending_badge": "success",
    })

    archon_watcher.clear_badge(state_path)
    state = archon_watcher.load_state(state_path)
    assert state["pending_badge"] is None


def test_missing_db_no_crash(tmp_path):
    state_path = str(tmp_path / "state.json")
    db_path = str(tmp_path / "nonexistent.db")
    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] is None


def test_unrecognized_schema_no_crash(tmp_path):
    db_path = str(tmp_path / "bad.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE remote_agent_workflow_runs (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()

    state_path = str(tmp_path / "state.json")
    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] is None


def test_activity_log_written(tmp_path, monkeypatch):
    import os
    log_dir = str(tmp_path / "logs")
    monkeypatch.setattr(archon_watcher, "DATA_DIR", str(tmp_path))
    # Reset cached logger AND clear handlers so a fresh file handler is created
    al = logging.getLogger("archon.activity")
    for h in al.handlers[:]:
        h.close()
        al.removeHandler(h)
    archon_watcher._activity_logger = None

    conn, db_path = _create_db(tmp_path)
    _insert_run(conn, run_id="run-log", status="running", last_activity_at=_ts(2))
    conn.commit()
    conn.close()

    state_path = str(tmp_path / "state.json")
    archon_watcher.poll_once(db_path, state_path)

    log_file = os.path.join(log_dir, "archon-activity.log")
    assert os.path.exists(log_file)
    with open(log_file, "r", encoding="utf-8") as f:
        content = f.read()
    assert "first start" in content

    # Cleanup: close handlers and reset logger for other tests
    for h in al.handlers[:]:
        h.close()
        al.removeHandler(h)
    archon_watcher._activity_logger = None


def test_pr_checks_passed_triggers_review_ready_badge(tmp_path, monkeypatch):
    from src import archon_pr_status

    conn, db_path = _create_db(tmp_path)
    _insert_run(conn, run_id="run-pr", status="completed",
                completed_at=_ts(5), last_activity_at=_ts(5))
    conn.commit()
    conn.close()

    monkeypatch.setattr(archon_pr_status, "get_pr_statuses", lambda runs: {
        "run-pr": {"checks_state": "passed", "pr_state": "open", "pr_number": 42},
    })

    state_path = str(tmp_path / "state.json")
    archon_watcher.poll_once(db_path, state_path)  # first start
    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] == "review_ready"
    assert state["seen_pr_states"]["run-pr"] == "open:passed"


def test_pr_checks_failed_overrides_review_ready(tmp_path, monkeypatch):
    from src import archon_pr_status

    conn, db_path = _create_db(tmp_path)
    _insert_run(conn, run_id="run-ok", status="completed",
                completed_at=_ts(5), last_activity_at=_ts(5))
    _insert_run(conn, run_id="run-bad", status="completed",
                completed_at=_ts(3), last_activity_at=_ts(3))
    conn.commit()
    conn.close()

    monkeypatch.setattr(archon_pr_status, "get_pr_statuses", lambda runs: {
        "run-ok": {"checks_state": "passed", "pr_state": "open", "pr_number": 1},
        "run-bad": {"checks_state": "failed", "pr_state": "open", "pr_number": 2},
    })

    state_path = str(tmp_path / "state.json")
    archon_watcher.poll_once(db_path, state_path)
    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] == "error"


def test_pr_state_dedup_no_re_trigger(tmp_path, monkeypatch):
    from src import archon_pr_status

    conn, db_path = _create_db(tmp_path)
    _insert_run(conn, run_id="run-dup", status="completed",
                completed_at=_ts(5), last_activity_at=_ts(5))
    conn.commit()
    conn.close()

    monkeypatch.setattr(archon_pr_status, "get_pr_statuses", lambda runs: {
        "run-dup": {"checks_state": "passed", "pr_state": "open", "pr_number": 10},
    })

    state_path = str(tmp_path / "state.json")
    archon_watcher.poll_once(db_path, state_path)
    archon_watcher.poll_once(db_path, state_path)
    archon_watcher.clear_badge(state_path)

    # Third poll: same state, should NOT re-trigger badge
    state = archon_watcher.poll_once(db_path, state_path)
    assert state["pending_badge"] is None


def test_state_persistence(tmp_path):
    state_path = str(tmp_path / "state.json")
    state = {
        "seen_completions": ["r1", "r2"],
        "seen_failures": ["r3"],
        "seen_silent": [],
        "pending_badge": "success",
        "last_poll_at": "2026-11-30 12:00:00",
        "known_running": ["r4"],
    }
    archon_watcher.save_state(state_path, state)
    loaded = archon_watcher.load_state(state_path)
    assert loaded["seen_completions"] == ["r1", "r2"]
    assert loaded["pending_badge"] == "success"
    assert loaded["known_running"] == ["r4"]

    # Verify seen_pr_states round-trips correctly
    state["seen_pr_states"] = {"run-1": "open:passed"}
    archon_watcher.save_state(state_path, state)
    loaded2 = archon_watcher.load_state(state_path)
    assert loaded2["seen_pr_states"] == {"run-1": "open:passed"}
