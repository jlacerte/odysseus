"""Background watcher for Archon workflow status.

Polls the Archon SQLite DB at ~30s intervals, detects run transitions
(completed / failed / cancelled / silent), and maintains badge state in a
JSON file that the browser reads via API.

Runs in a thread via ``asyncio.to_thread`` so blocking SQLite I/O doesn't
stall the event loop.
"""

import asyncio
import copy
import json
import logging
import logging.handlers
import os
import tempfile
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Set

from src import archon_pr_status
from src import archon_status
from src.constants import ARCHON_WATCHER_STATE_FILE, DATA_DIR

logger = logging.getLogger(__name__)

_POLL_INTERVAL = 30  # seconds
_SILENCE_THRESHOLD_MIN = 30  # minutes before a "silent" badge fires
_MAX_SEEN = 500  # cap seen_* lists to prevent unbounded state file growth

# ---------------------------------------------------------------------------
# Activity logger (ASCII-only, rotating)
# ---------------------------------------------------------------------------

_activity_logger: Optional[logging.Logger] = None


def _get_activity_logger() -> logging.Logger:
    global _activity_logger
    if _activity_logger is not None:
        return _activity_logger

    log_dir = os.path.join(DATA_DIR, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "archon-activity.log")

    al = logging.getLogger("archon.activity")
    al.setLevel(logging.INFO)
    al.propagate = False

    if not al.handlers:
        handler = logging.handlers.RotatingFileHandler(
            log_path, maxBytes=5 * 1024 * 1024, backupCount=5,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s",
                                               datefmt="%Y-%m-%d %H:%M:%S"))
        al.addHandler(handler)

    _activity_logger = al
    return al


def _log_activity(level: int, msg: str, run_id: str = "", project: str = "",
                  title: str = "") -> None:
    prefix = ""
    if run_id:
        short_id = run_id[:8] if len(run_id) > 8 else run_id
        prefix = f"run={short_id}"
    if project:
        prefix += f" {project}"
    if title:
        safe_title = title.encode("ascii", "replace").decode("ascii")
        prefix += f" {safe_title}"
    if prefix:
        msg = f"{prefix} : {msg}"
    _get_activity_logger().log(level, msg)


# ---------------------------------------------------------------------------
# State management
# ---------------------------------------------------------------------------

_DEFAULT_STATE: Dict[str, Any] = {
    "seen_completions": [],
    "seen_failures": [],
    "seen_silent": [],
    "seen_pr_states": {},
    "pending_badge": None,
    "last_poll_at": None,
    "known_running": [],
}


def load_state(state_path: Optional[str] = None) -> Dict[str, Any]:
    path = state_path or ARCHON_WATCHER_STATE_FILE
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return copy.deepcopy(_DEFAULT_STATE)
        for key, default in _DEFAULT_STATE.items():
            if key not in data:
                if isinstance(default, list):
                    data[key] = list(default)
                elif isinstance(default, dict):
                    data[key] = dict(default)
                else:
                    data[key] = default
        return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return copy.deepcopy(_DEFAULT_STATE)


def save_state(state_path: Optional[str] = None, state: Optional[Dict] = None) -> None:
    path = state_path or ARCHON_WATCHER_STATE_FILE
    state = state or _DEFAULT_STATE
    dir_name = os.path.dirname(path)
    if dir_name:
        os.makedirs(dir_name, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def clear_badge(state_path: Optional[str] = None) -> None:
    path = state_path or ARCHON_WATCHER_STATE_FILE
    state = load_state(path)
    state["pending_badge"] = None
    save_state(path, state)


# ---------------------------------------------------------------------------
# Poll logic
# ---------------------------------------------------------------------------

def poll_once(db_path: Optional[str] = None,
              state_path: Optional[str] = None) -> Dict[str, Any]:
    path = state_path or ARCHON_WATCHER_STATE_FILE
    state = load_state(path)
    is_first_start = state["last_poll_at"] is None

    status = archon_status.get_status(db_path)
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    state["last_poll_at"] = now_str

    gs = status.get("global_status", "")
    if gs in ("not_found", "unreadable", "unrecognized_schema"):
        _log_activity(logging.WARNING, f"DB status: {gs} - {status.get('error', '')}")
        save_state(path, state)
        return state

    # Build sets from state lists
    seen_completions: Set[str] = set(state.get("seen_completions", []))
    seen_failures: Set[str] = set(state.get("seen_failures", []))
    seen_silent: Set[str] = set(state.get("seen_silent", []))
    known_running: Set[str] = set(state.get("known_running", []))

    current_running_ids: Set[str] = set()
    for run in status.get("active_runs", []):
        current_running_ids.add(run["id"])

    # On first start: snapshot current state, no badges
    if is_first_start:
        for run in status.get("active_runs", []):
            known_running.add(run["id"])
        for run in status.get("recent_runs", []):
            rid = run["id"]
            if run["status"] == "completed":
                seen_completions.add(rid)
            elif run["status"] in ("failed", "cancelled"):
                seen_failures.add(rid)
        state["known_running"] = list(known_running)
        state["seen_completions"] = list(seen_completions)
        state["seen_failures"] = list(seen_failures)
        state["seen_silent"] = list(seen_silent)
        _log_activity(logging.INFO, f"first start: {len(known_running)} running,"
                      f" {len(seen_completions)} completed, {len(seen_failures)} failed")
        save_state(path, state)
        return state

    new_badge = state.get("pending_badge")

    # Check recent runs for new completions/failures
    for run in status.get("recent_runs", []):
        rid = run["id"]
        if run["status"] == "completed" and rid not in seen_completions:
            seen_completions.add(rid)
            if new_badge is None:
                new_badge = "success"
            _log_activity(logging.INFO, "run completed",
                          run_id=rid, project=run.get("codebase_name", ""),
                          title=run.get("title", ""))
        elif run["status"] == "failed" and rid not in seen_failures:
            seen_failures.add(rid)
            new_badge = "error"
            _log_activity(logging.WARNING, "run failed",
                          run_id=rid, project=run.get("codebase_name", ""),
                          title=run.get("title", ""))
        elif run["status"] == "cancelled" and rid not in seen_failures:
            seen_failures.add(rid)
            new_badge = "error"
            _log_activity(logging.WARNING, "run cancelled",
                          run_id=rid, project=run.get("codebase_name", ""),
                          title=run.get("title", ""))

    # Check active (running) runs for silence
    for run in status.get("active_runs", []):
        rid = run["id"]
        if rid not in known_running:
            known_running.add(rid)
            _log_activity(logging.INFO, "run started",
                          run_id=rid, project=run.get("codebase_name", ""),
                          title=run.get("title", ""))

        if run.get("is_stale") and rid not in seen_silent:
            last_ts = archon_status.parse_ts(run.get("last_activity_at"))
            mins = archon_status.minutes_ago(last_ts)
            if mins is not None and mins > _SILENCE_THRESHOLD_MIN:
                seen_silent.add(rid)
                new_badge = "error"
                _log_activity(logging.WARNING,
                              f"run went silent ({int(mins)} min)",
                              run_id=rid, project=run.get("codebase_name", ""),
                              title=run.get("title", ""))

    # Remove runs that are no longer running from known_running
    finished_ids = known_running - current_running_ids
    known_running -= finished_ids

    # Poll PR/CI status for active and recent runs
    seen_pr_states: Dict[str, str] = state.get("seen_pr_states", {})
    all_runs = status.get("active_runs", []) + status.get("recent_runs", [])
    try:
        pr_statuses = archon_pr_status.get_pr_statuses(all_runs)
        for rid, pr_info in pr_statuses.items():
            checks_state = pr_info.get("checks_state", "unknown")
            pr_state = pr_info.get("pr_state", "open")
            combined = f"{pr_state}:{checks_state}"
            prev = seen_pr_states.get(rid)
            if prev != combined:
                seen_pr_states[rid] = combined
                # Find the run for logging context
                run_ctx = next((r for r in all_runs if r.get("id") == rid), {})
                if checks_state == "passed":
                    _log_activity(logging.INFO, "PR checks passed",
                                  run_id=rid, project=run_ctx.get("codebase_name", ""),
                                  title=run_ctx.get("title", ""))
                    if new_badge is None or new_badge == "success":
                        new_badge = "review_ready"
                elif checks_state == "failed":
                    _log_activity(logging.WARNING, "PR checks failed",
                                  run_id=rid, project=run_ctx.get("codebase_name", ""),
                                  title=run_ctx.get("title", ""))
                    new_badge = "error"
                elif checks_state == "running" and prev is None:
                    _log_activity(logging.INFO, "PR checks started",
                                  run_id=rid, project=run_ctx.get("codebase_name", ""),
                                  title=run_ctx.get("title", ""))
                if pr_state == "merged" and (prev is None or not prev.startswith("merged:")):
                    _log_activity(logging.INFO, "PR merged",
                                  run_id=rid, project=run_ctx.get("codebase_name", ""),
                                  title=run_ctx.get("title", ""))
    except Exception as e:
        logger.warning("PR status poll error: %s", e, exc_info=True)

    state["seen_completions"] = list(seen_completions)[-_MAX_SEEN:]
    state["seen_failures"] = list(seen_failures)[-_MAX_SEEN:]
    state["seen_silent"] = list(seen_silent)[-_MAX_SEEN:]
    active_run_ids = {r.get("id") for r in all_runs if r.get("id")}
    seen_pr_states = {k: v for k, v in seen_pr_states.items() if k in active_run_ids}
    state["seen_pr_states"] = seen_pr_states
    state["known_running"] = list(known_running)
    state["pending_badge"] = new_badge

    save_state(path, state)
    return state


# ---------------------------------------------------------------------------
# Async entry point
# ---------------------------------------------------------------------------

async def start_archon_watcher() -> None:
    logger.info("Archon watcher starting (interval=%ds)", _POLL_INTERVAL)
    while True:
        try:
            await asyncio.to_thread(poll_once)
        except Exception as e:
            logger.warning("Archon watcher poll error: %s", e)
        await asyncio.sleep(_POLL_INTERVAL)
