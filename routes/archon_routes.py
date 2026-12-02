"""Archon status routes -- /api/archon/status, /api/archon/pr-status, /api/archon/log/{run_id}, /api/archon/badge, /api/archon/badge/clear."""

import logging
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request

from core.middleware import require_admin
from src import archon_pr_status
from src import archon_status
from src import archon_watcher

logger = logging.getLogger(__name__)


def setup_archon_routes() -> APIRouter:
    router = APIRouter(tags=["archon"])

    @router.get("/api/archon/status")
    async def get_archon_status(request: Request) -> Dict[str, Any]:
        require_admin(request)
        try:
            result = archon_status.get_status()
            return {"status": "success", **result}
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Archon status error: %s", e)
            return {"status": "error", "error": str(e)}

    @router.get("/api/archon/pr-status")
    async def get_archon_pr_status(request: Request) -> Dict[str, Any]:
        require_admin(request)
        try:
            status_data = archon_status.get_status()
            all_runs = status_data.get("active_runs", []) + status_data.get("recent_runs", [])
            pr_statuses = archon_pr_status.get_pr_statuses(all_runs)
            return {"status": "success", "pr_statuses": pr_statuses}
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Archon PR status error: %s", e)
            return {"status": "error", "error": str(e)}

    @router.get("/api/archon/log/{run_id}")
    async def get_archon_log(request: Request, run_id: str, limit: int = 200) -> Dict[str, Any]:
        require_admin(request)
        limit = max(1, min(limit, 1000))
        try:
            events = archon_status.get_run_log(run_id=run_id, limit=limit)
            return {"status": "success", "events": events}
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Archon log error: %s", e)
            return {"status": "error", "error": str(e)}

    @router.get("/api/archon/badge")
    async def get_archon_badge(request: Request) -> Dict[str, Any]:
        require_admin(request)
        try:
            state = archon_watcher.load_state()
            return {"status": "success", "pending_badge": state.get("pending_badge")}
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Archon badge error: %s", e)
            return {"status": "error", "error": str(e)}

    @router.post("/api/archon/badge/clear")
    async def clear_archon_badge(request: Request) -> Dict[str, Any]:
        require_admin(request)
        try:
            archon_watcher.clear_badge()
            return {"status": "success"}
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Archon badge clear error: %s", e)
            return {"status": "error", "error": str(e)}

    return router
