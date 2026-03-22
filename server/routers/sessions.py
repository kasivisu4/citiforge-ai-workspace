"""
Sessions router  –  /sessions

In-memory session store for development.
Swap ``SESSIONS`` for Redis / a database in production.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from server.logger import get_logger

log = get_logger(__name__)
router = APIRouter()

# ── In-memory store (dev only) ─────────────────────────────────────────────────
SESSIONS: Dict[str, Dict[str, Any]] = {}


# ── Route handlers ────────────────────────────────────────────────────────────


@router.get("/sessions", summary="List all active sessions")
async def list_sessions():
    log.debug("GET /sessions  count=%d", len(SESSIONS))
    return list(SESSIONS.values())


@router.post("/sessions", summary="Create a new session")
async def create_session(payload: Dict[str, Any]):
    sid = str(uuid.uuid4())
    session: Dict[str, Any] = {
        "id": sid,
        "agent": payload.get("agent"),
        "title": payload.get("title") or f"Session {sid[:8]}",
        "createdAt": time.time(),
        "lastUpdated": time.time(),
    }
    SESSIONS[sid] = session
    log.info("Created session  id=%s  title=%r", sid[:8], session["title"])
    return session


@router.put(
    "/sessions/{session_id}",
    summary="Touch (refresh) a session's lastUpdated timestamp",
)
async def touch_session(session_id: str):
    if session_id not in SESSIONS:
        log.warning("Touch failed – session not found  id=%s", session_id[:8])
        return JSONResponse({"ok": False}, status_code=404)
    SESSIONS[session_id]["lastUpdated"] = time.time()
    log.debug("Touched session  id=%s", session_id[:8])
    return JSONResponse({"ok": True})


@router.delete("/sessions", summary="Clear all sessions")
async def clear_sessions():
    count = len(SESSIONS)
    SESSIONS.clear()
    log.warning("Cleared all sessions  count=%d", count)
    return JSONResponse({"ok": True})


@router.post("/createDataModel", summary="Initiate a data-model creation job (stub)")
async def create_data_model(payload: Dict[str, Any]):
    job_id = str(uuid.uuid4())
    log.info("createDataModel  job_id=%s", job_id[:8])
    return {"jobId": job_id, "received": payload}


# ── CORS preflight pass-throughs ───────────────────────────────────────────────
@router.options("/sessions")
async def options_sessions():
    return JSONResponse(status_code=200, content={})


@router.options("/sessions/{session_id}")
async def options_session(session_id: str):
    return JSONResponse(status_code=200, content={})
