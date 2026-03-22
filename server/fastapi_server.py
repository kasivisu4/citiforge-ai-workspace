"""
CitiForge AI – FastAPI server entry point.

Start the server from the repo root:

    uvicorn server.fastapi_server:app --reload --port 4555

The application is organised as a package under server/:

    server/
      fastapi_server.py   ← this file (app factory + startup)
      config.py           ← settings and LLM config
      logger.py           ← Rich-based structured logging
      data/
        sources.py        ← in-memory dashboard datasets
      models/
        hitl.py           ← HITL Pydantic models
        dashboard.py      ← dashboard request/response models
      routers/
        dashboard.py      ← /dashboard/* routes
        sessions.py       ← /sessions routes
        stream.py         ← /stream route
"""

from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from server.config import CORS_ORIGINS
from server.logger import get_logger
from server.routers import dashboard, sessions, stream
from server.routers import data_analysis

log = get_logger("citiforge.server")


# ── App factory ────────────────────────────────────────────────────────────────


def create_app() -> FastAPI:
    _app = FastAPI(
        title="CitiForge AI API",
        description=(
            "Backend for trade-analytics dashboards, "
            "AI-assisted data modelling and workflow automation."
        ),
        version="1.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
    )

    # ── Middleware ─────────────────────────────────────────────────────────────
    _app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ── Routers ────────────────────────────────────────────────────────────────
    _app.include_router(dashboard.router, prefix="/dashboard", tags=["Dashboard"])
    _app.include_router(sessions.router, tags=["Sessions"])
    _app.include_router(stream.router, tags=["Stream"])
    _app.include_router(
        data_analysis.router, prefix="/data-analysis", tags=["Data Analysis"]
    )

    # ── Lifecycle hooks ────────────────────────────────────────────────────────
    @_app.on_event("startup")
    async def _on_startup() -> None:
        log.info("[bold green]CitiForge API is up[/bold green]  CORS=%s", CORS_ORIGINS)

    @_app.on_event("shutdown")
    async def _on_shutdown() -> None:
        log.info("CitiForge API shutting down")

    return _app


app = create_app()


# ── Dev entry point ────────────────────────────────────────────────────────────
# Run directly:  python -m server.fastapi_server
if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run("server.fastapi_server:app", host="0.0.0.0", port=4555, reload=True)
