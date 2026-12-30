"""FastAPI application entry point.

Phase 1 scaffolding: lifespan, middleware, security, exception handlers,
and the ``/health`` route.  Phase 2 will add routers for games, tips,
backtest, and admin.

Run locally with::

    cd backend
    uv run uvicorn main:app --reload

Production (gunicorn)::

    uv run gunicorn main:app -k uvicorn.workers.UvicornWorker
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.middleware.cors import CORSMiddleware

from app.api.events import router as events_router
from app.api.health import router as health_router
from app.core.exceptions import BackendServiceError
from app.core.lifespan import lifespan
from app.core.middleware import (
    RequestIDMiddleware,
    RequestSizeLimitMiddleware,
    SecurityHeadersMiddleware,
)
from app.core.rate_limit import get_limiter
from packages.shared.config import settings
from packages.shared.monitoring import init_glitchtip

# Module-level logger reused by exception handlers
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# GlitchTip error monitoring — initialise BEFORE the app is constructed so
# instrumentation covers every route from the first request.  No-ops (logs
# info, returns False) when GLITCHTIP_DSN is unset (dev/CI default).
# ---------------------------------------------------------------------------

init_glitchtip()


# ---------------------------------------------------------------------------
# App construction
# ---------------------------------------------------------------------------

app = FastAPI(
    title="WhatIsMyTip API",
    version="0.1.0",
    description="AFL tipping + analytics API",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)

# ---------------------------------------------------------------------------
# CORS â€” must be added FIRST so it handles preflight before our
# custom middleware short-circuits on size limits, etc.
#
# The dev origins (localhost:3000, 127.0.0.1:3000) come from settings
# and are kept in sync via env vars.  Credentials are disabled because
# the API uses ``X-API-Key`` headers, not cookies.
# ---------------------------------------------------------------------------

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    max_age=600,  # 10 min preflight cache (BACKEND-FAAS-CODE-REVIEW Â§3.4)
)

# ---------------------------------------------------------------------------
# Custom middleware
# ---------------------------------------------------------------------------
#
# Starlette's ``add_middleware`` wraps the current app, so the LAST
# call is the OUTERMOST layer.  We add the request-ID middleware last
# so every response (including CORS preflight) carries an ID.

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RequestSizeLimitMiddleware)
app.add_middleware(RequestIDMiddleware)  # outermost

# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

app.state.limiter = get_limiter()
# H2: slowapi enforces default_limits ONLY via this middleware — without
# it every GET endpoint (incl. new events/sports routes) was unthrottled.
from slowapi.middleware import SlowAPIMiddleware  # noqa: E402 - after middleware setup

app.add_middleware(SlowAPIMiddleware)
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# ---------------------------------------------------------------------------
# Global exception handlers
# ---------------------------------------------------------------------------


def _request_id(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


@app.exception_handler(BackendServiceError)
async def backend_error_handler(
    request: Request, exc: BackendServiceError
) -> JSONResponse:
    """Map a :class:`BackendServiceError` to its declared HTTP status."""
    headers = None
    if exc.status_code == 429:
        headers = {"Retry-After": "60"}
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "code": exc.code,
            "message": exc.message,
            "details": exc.details,
            "request_id": _request_id(request),
        },
        headers=headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Return a structured 422 for Pydantic validation errors."""
    return JSONResponse(
        status_code=422,
        content={
            "code": "validation_error",
            "message": "Invalid request",
            "errors": exc.errors(),
            "request_id": _request_id(request),
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    """Last-resort handler: log the traceback, return a sanitized 500."""
    logger.exception("Unhandled exception: %s", exc)
    return JSONResponse(
        status_code=500,
        content={
            "code": "internal_error",
            "message": "An internal error occurred",
            "request_id": _request_id(request),
        },
    )


# ---------------------------------------------------------------------------
# Routers
# ---------------------------------------------------------------------------

# Phase 1
app.include_router(health_router, tags=["health"])

# Phase 2 â€” ported from the FaaS handlers; URL paths and response
# field names are preserved 1:1 so the frontend and existing clients
# don't change.
from app.api.admin import router as admin_router  # noqa: E402 - after middleware setup
from app.api.backtest import router as backtest_router  # noqa: E402 - after middleware setup
from app.api.games import router as games_router  # noqa: E402 - after middleware setup
from app.api.sports import router as sports_router  # noqa: E402 - after middleware setup
from app.api.teams import router as teams_router  # noqa: E402 - after middleware setup
from app.api.tips import router as tips_router  # noqa: E402 - after middleware setup

# NOTE â€” DigitalOcean App Platform ingress path-prefix routing trims the
# matched prefix before the request reaches this service: a public
# ``GET /api/games`` is forwarded here as ``GET /games`` (the platform
# exposes no ``preserve_path_prefix``/``rewrite`` for this app, so the
# frontend's ``/api/*`` contract is preserved at the edge and the prefix
# is stripped on the way in).  To honour the public ``/api/*`` surface
# while also serving local ``uvicorn main:app`` (no trimming ingress)
# and the test harness unchanged, every router is mounted TWICE:
#
#   * ``/api/<name>`` â€” the documented, public path (kept in OpenAPI).
#   * ``/<name>``     â€” the trimmed path the production ingress forwards,
#                       mounted with ``include_in_schema=False`` so it is
#                       functional but hidden from the docs (avoids
#                       duplicate operationIds).  See ``.do/app.yaml``.
app.include_router(games_router, prefix="/api/games", tags=["games"])
app.include_router(games_router, prefix="/games", tags=["games"], include_in_schema=False)
app.include_router(tips_router, prefix="/api/tips", tags=["tips"])
app.include_router(tips_router, prefix="/tips", tags=["tips"], include_in_schema=False)
app.include_router(backtest_router, prefix="/api/backtest", tags=["backtest"])
app.include_router(backtest_router, prefix="/backtest", tags=["backtest"], include_in_schema=False)
app.include_router(admin_router, prefix="/api/admin", tags=["admin"])
app.include_router(admin_router, prefix="/admin", tags=["admin"], include_in_schema=False)

# P4-1 â€” multi-sport discovery surface (ADR 0001)
app.include_router(sports_router, prefix="/api/sports", tags=["sports"])
app.include_router(sports_router, prefix="/sports", tags=["sports"], include_in_schema=False)

# Read-side cutover increment (ADR 0001) â€” event-scoped public reads off
# the 0010 events tables.  ADDITIVE: legacy /api/games routes stay
# untouched during the deprecation window.
app.include_router(events_router, prefix="/api/events", tags=["events"])
app.include_router(events_router, prefix="/events", tags=["events"], include_in_schema=False)

# TEAM-IDENTITY (2026-09-30, user request): expose the club crests the
# ingestion already captured on the teams extension rows (migration 0011)
# so state-league clubs render real badges instead of initials.
app.include_router(teams_router, prefix="/api/teams", tags=["teams"])
app.include_router(teams_router, prefix="/teams", tags=["teams"], include_in_schema=False)
