"""Archon DB adapter -- read-only access to Archon's SQLite database.

All SQL queries and schema knowledge live here. The database is ALWAYS
opened in read-only mode (URI ``?mode=ro``). Connections are short-lived:
open, query, close within each public function call.
"""

import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Minutes before a "running" run is considered stale (no longer "active").
_ACTIVE_THRESHOLD_MIN = int(os.getenv("ARCHON_ACTIVE_THRESHOLD_MIN", "15"))


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def get_archon_db_path() -> str:
    return os.getenv(
        "ODYSSEUS_ARCHON_DB",
        os.path.join(os.path.expanduser("~"), ".archon", "archon.db"),
    )


def open_readonly(db_path: str) -> sqlite3.Connection:
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# Title / branch helpers
# ---------------------------------------------------------------------------

_ISSUE_RE = re.compile(r"#(\d+)")
_TRUNCATE_RE = re.compile(r"(?:IMPORTANT|(?<=[.!?])\s)", re.IGNORECASE)


def _extract_title(conv_title: Optional[str], user_message: Optional[str]) -> str:
    if conv_title and conv_title.strip():
        return conv_title.strip()
    text = (user_message or "").strip()
    if not text:
        return "(untitled)"
    m = _TRUNCATE_RE.search(text)
    if m and m.start() > 0:
        text = text[: m.start()].strip()
    if len(text) > 120:
        text = text[:117] + "..."
    return text


def _extract_issue_number(
    text: str, fallback: Optional[str] = None
) -> Optional[int]:
    m = _ISSUE_RE.search(text)
    if m:
        return int(m.group(1))
    if fallback:
        m2 = _ISSUE_RE.search(fallback)
        if m2:
            return int(m2.group(1))
    return None


def _branch_from_working_path(working_path: Optional[str]) -> Optional[str]:
    if not working_path:
        return None
    parts = working_path.replace("\\", "/").rstrip("/").split("/")
    return parts[-1] if parts else None


def _resolve_branch(
    conn: sqlite3.Connection, working_path: Optional[str]
) -> Optional[str]:
    """Prefer the real branch from isolation_environments; fall back to path."""
    if working_path:
        try:
            row = conn.execute(
                "SELECT branch_name FROM remote_agent_isolation_environments"
                " WHERE working_path = ? LIMIT 1",
                (working_path,),
            ).fetchone()
            if row and row["branch_name"]:
                return row["branch_name"]
        except sqlite3.OperationalError:
            pass
    return _branch_from_working_path(working_path)


# ---------------------------------------------------------------------------
# Last-action summary
# ---------------------------------------------------------------------------

def _last_action_summary(events: List[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    for ev in reversed(events):
        if ev["event_type"] == "tool_called":
            data = _safe_json(ev["data"])
            tool_name = data.get("tool_name", data.get("name", "unknown"))
            tool_input = data.get("tool_input", data.get("input", ""))
            if isinstance(tool_input, dict):
                tool_input = json.dumps(tool_input, ensure_ascii=False)
            summary = str(tool_input)[:100]
            return {
                "tool": tool_name,
                "summary": summary,
                "at": ev["created_at"],
            }
    return None


def _safe_json(raw: Optional[str]) -> dict:
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


# ---------------------------------------------------------------------------
# Running-node detection
# ---------------------------------------------------------------------------

_NODE_START_TYPES = {"node_started", "step_started"}
_NODE_END_TYPES = {"node_completed", "step_completed"}


def _running_nodes(events: List[sqlite3.Row]) -> List[str]:
    started: Dict[str, str] = {}  # step_name -> event_type
    for ev in events:
        name = ev["step_name"] or f"step-{ev['step_index']}"
        if ev["event_type"] in _NODE_START_TYPES:
            started[name] = ev["event_type"]
        elif ev["event_type"] in _NODE_END_TYPES:
            started.pop(name, None)
    return list(started.keys())


def _completed_nodes(events: List[sqlite3.Row]) -> int:
    completed = set()
    for ev in events:
        if ev["event_type"] in _NODE_END_TYPES:
            name = ev["step_name"] or f"step-{ev['step_index']}"
            completed.add(name)
    return len(completed)


def _total_steps_from_events(events: List[sqlite3.Row]) -> Optional[int]:
    for ev in events:
        if ev["event_type"] == "workflow_started":
            data = _safe_json(ev["data"])
            ts = data.get("totalSteps") or data.get("total_steps")
            if ts is not None:
                try:
                    return int(ts)
                except (ValueError, TypeError):
                    pass
    return None


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def parse_ts(ts_str: Optional[str]) -> Optional[datetime]:
    if not ts_str:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
                "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(ts_str, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def minutes_ago(ts: Optional[datetime]) -> Optional[float]:
    if not ts:
        return None
    now = datetime.now(timezone.utc)
    return (now - ts).total_seconds() / 60.0


# ---------------------------------------------------------------------------
# Main query: get_status
# ---------------------------------------------------------------------------

def get_status(db_path: Optional[str] = None) -> Dict[str, Any]:
    path = db_path or get_archon_db_path()
    if not os.path.exists(path):
        return {"global_status": "not_found", "active_runs": [], "recent_runs": [],
                "error": f"Archon DB not found at {path}"}
    try:
        conn = open_readonly(path)
    except sqlite3.OperationalError as e:
        return {"global_status": "unreadable", "active_runs": [], "recent_runs": [],
                "error": str(e)}

    try:
        return _query_status(conn)
    except sqlite3.OperationalError as e:
        err_msg = str(e)
        if "no such column" in err_msg or "no such table" in err_msg:
            return {"global_status": "unrecognized_schema", "active_runs": [],
                    "recent_runs": [], "error": err_msg}
        return {"global_status": "unreadable", "active_runs": [], "recent_runs": [],
                "error": err_msg}
    finally:
        conn.close()


def _query_status(conn: sqlite3.Connection) -> Dict[str, Any]:
    # Fetch running runs
    rows = conn.execute(
        "SELECT r.id, r.conversation_id, r.codebase_id, r.workflow_name,"
        " r.user_message, r.status, r.started_at, r.completed_at,"
        " r.last_activity_at, r.working_path,"
        " c.name AS codebase_name,"
        " c.repository_url AS repository_url,"
        " conv.title AS conv_title"
        " FROM remote_agent_workflow_runs r"
        " LEFT JOIN remote_agent_codebases c ON r.codebase_id = c.id"
        " LEFT JOIN remote_agent_conversations conv ON r.conversation_id = conv.id"
        " WHERE r.status = 'running'"
        " ORDER BY r.started_at DESC"
    ).fetchall()

    active_runs = []
    has_active = False
    for row in rows:
        run_id = row["id"]
        events = conn.execute(
            "SELECT event_type, step_index, step_name, data, created_at"
            " FROM remote_agent_workflow_events"
            " WHERE workflow_run_id = ?"
            " ORDER BY created_at ASC"
            " LIMIT 2000",
            (run_id,),
        ).fetchall()

        title_text = _extract_title(row["conv_title"], row["user_message"])
        issue_num = _extract_issue_number(title_text, row["user_message"])
        rn = _running_nodes(events)
        cn = _completed_nodes(events)
        ts = _total_steps_from_events(events)
        last_act = _last_action_summary(events)
        branch = _resolve_branch(conn, row["working_path"])

        last_activity_ts = parse_ts(row["last_activity_at"])
        mins_ago = minutes_ago(last_activity_ts)
        is_stale = mins_ago is not None and mins_ago > _ACTIVE_THRESHOLD_MIN

        if not is_stale:
            has_active = True

        run_dict = {
            "id": run_id,
            "title": title_text,
            "issue_number": issue_num,
            "codebase_name": row["codebase_name"],
            "branch": branch,
            "workflow_name": row["workflow_name"],
            "running_nodes": rn,
            "completed_nodes": cn,
            "total_steps": ts,
            "started_at": row["started_at"],
            "last_activity_at": row["last_activity_at"],
            "last_action": last_act,
            "is_stale": is_stale,
            "repository_url": row["repository_url"],
        }
        active_runs.append(run_dict)

    # Fetch recent completed/failed/cancelled runs (last 20)
    recent_rows = conn.execute(
        "SELECT r.id, r.conversation_id, r.codebase_id, r.workflow_name,"
        " r.user_message, r.status, r.started_at, r.completed_at,"
        " r.last_activity_at, r.working_path,"
        " c.name AS codebase_name,"
        " c.repository_url AS repository_url,"
        " conv.title AS conv_title"
        " FROM remote_agent_workflow_runs r"
        " LEFT JOIN remote_agent_codebases c ON r.codebase_id = c.id"
        " LEFT JOIN remote_agent_conversations conv ON r.conversation_id = conv.id"
        " WHERE r.status IN ('completed', 'failed', 'cancelled')"
        " ORDER BY r.completed_at DESC"
        " LIMIT 20"
    ).fetchall()

    recent_runs = []
    for row in recent_rows:
        title_text = _extract_title(row["conv_title"], row["user_message"])
        issue_num = _extract_issue_number(title_text, row["user_message"])
        started = parse_ts(row["started_at"])
        completed = parse_ts(row["completed_at"])
        duration_sec = None
        if started and completed:
            duration_sec = int((completed - started).total_seconds())

        recent_runs.append({
            "id": row["id"],
            "title": title_text,
            "issue_number": issue_num,
            "status": row["status"],
            "codebase_name": row["codebase_name"],
            "branch": _resolve_branch(conn, row["working_path"]),
            "completed_at": row["completed_at"],
            "duration_seconds": duration_sec,
            "repository_url": row["repository_url"],
        })

    global_status = "active" if has_active else "idle"
    return {
        "global_status": global_status,
        "active_runs": active_runs,
        "recent_runs": recent_runs,
    }


# ---------------------------------------------------------------------------
# Run log
# ---------------------------------------------------------------------------

def get_run_log(db_path: Optional[str] = None, run_id: str = "",
                limit: int = 200) -> List[Dict[str, Any]]:
    path = db_path or get_archon_db_path()
    if not os.path.exists(path):
        return []
    limit = max(1, min(limit, 1000))
    try:
        conn = open_readonly(path)
    except sqlite3.OperationalError as e:
        logger.warning("Archon log DB open error: %s", e)
        return []
    try:
        rows = conn.execute(
            "SELECT event_type, step_index, step_name, data, created_at"
            " FROM remote_agent_workflow_events"
            " WHERE workflow_run_id = ?"
            " ORDER BY created_at DESC"
            " LIMIT ?",
            (run_id, limit),
        ).fetchall()
        result = []
        for r in rows:
            result.append({
                "event_type": r["event_type"],
                "step_index": r["step_index"],
                "step_name": r["step_name"],
                "data": _safe_json(r["data"]),
                "created_at": r["created_at"],
            })
        return list(reversed(result))
    except sqlite3.OperationalError as e:
        logger.warning("Archon log query error: %s", e)
        return []
    finally:
        conn.close()
