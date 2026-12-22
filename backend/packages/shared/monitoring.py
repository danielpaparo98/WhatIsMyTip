"""GlitchTip monitoring for the FastAPI backend.

GlitchTip (self-hosted at ``errors.whatismytip.com``) is Sentry-protocol
compatible, so the standard ``sentry-sdk`` reports errors to it unmodified.
Two channels are wired here:

1. **Error tracking** — :func:`init_glitchtip` initialises ``sentry-sdk``
   with the ``GLITCHTIP_DSN`` env var.  The FastAPI/Starlette integrations
   auto-capture unhandled exceptions and 5xx responses; the logging
   integration turns ``logger.exception(...)`` calls (e.g. cron job
   failures) into GlitchTip issues.  A ``before_send`` filter drops noise
   (rate-limit rejections, health/metrics probes).  Tracing stays OFF —
   GlitchTip is used errors-only.

2. **Cron heartbeats** — GlitchTip IGNORES the Sentry SDK check-in
   protocol, so job liveness uses GlitchTip's own Heartbeat monitors
   instead: each monitored job POSTs its pre-created monitor endpoint
   after a successful run (URLs configured via the JSON env var
   ``GLITCHTIP_HEARTBEAT_URLS``).  A missed beat within the monitor's
   interval is how GlitchTip flags a dead cron.  Beats are sent by
   :class:`app.cron.base.BaseJob` on success only — never on failure or
   lock-skip (a skipped run must not mask a dead scheduler).

Both channels are best-effort and fail-open: an unset DSN or a network
error degrades to plain logging, never to an application failure.
"""

from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import urlsplit

import httpx
import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration

from packages.shared.config import settings

logger = logging.getLogger(__name__)

#: Request paths whose events are infrastructure noise, never reportable.
_NOISE_PATHS = ("/health", "/metrics")

#: Transaction names (method + route) matching the noise paths above.
_NOISE_TRANSACTIONS = ("GET /health", "GET /metrics")


def before_send_filter(event: Optional[dict], hint: dict) -> Optional[dict]:
    """Drop known-noise events before they are sent to GlitchTip.

    * ``slowapi``'s ``RateLimitExceeded`` (429) — client misbehaviour, not
      an application error.
    * Anything on ``/health`` or ``/metrics`` — platform probes and scraper
      traffic must not page anyone.

    Returns the event unchanged otherwise, or ``None`` to drop it.
    """
    if event is None:
        return None

    exc_info = (hint or {}).get("exc_info")
    if exc_info is not None and exc_info[0] is not None:
        if exc_info[0].__name__ == "RateLimitExceeded":
            return None

    url = (event.get("request") or {}).get("url") or ""
    path = urlsplit(url).path if url else ""
    transaction = event.get("transaction") or ""
    if path in _NOISE_PATHS or transaction in _NOISE_TRANSACTIONS:
        return None

    return event


def init_glitchtip() -> bool:
    """Initialise Sentry-protocol error reporting against GlitchTip.

    Call once at module import in ``main.py`` — before the FastAPI app is
    constructed — so instrumentation covers every route from the start.

    Returns:
        ``True`` when the SDK was initialised, ``False`` when monitoring
        is disabled (``GLITCHTIP_DSN`` unset — dev/CI default).
    """
    dsn = settings.glitchtip_dsn
    if not dsn:
        logger.info("GlitchTip monitoring disabled (GLITCHTIP_DSN unset)")
        return False

    sentry_sdk.init(
        dsn=dsn,
        environment=settings.environment,
        # GlitchTip does not support release-health sessions — don't send them.
        auto_session_tracking=False,
        integrations=[
            # Defaults capture unhandled exceptions + 5xx; 4xx stays quiet.
            StarletteIntegration(),
            FastApiIntegration(),
            # ERROR-level log records (cron job failures, scraper blow-ups)
            # become GlitchTip issues. INFO breadcrumbs only.
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
        before_send=before_send_filter,
    )
    logger.info("GlitchTip monitoring initialised (env=%s)", settings.environment)
    return True


async def send_job_heartbeat(job_name: str) -> bool:
    """Report a successful cron run to the job's GlitchTip Heartbeat monitor.

    The URL comes from ``GLITCHTIP_HEARTBEAT_URLS`` (JSON: job name → full
    monitor endpoint URL).  Jobs without an entry (or with the variable
    unset entirely) silently no-op.  Errors are swallowed — heartbeats are
    diagnostics and must never fail the job.

    Returns:
        ``True`` when the beat was delivered, ``False`` otherwise.
    """
    url = settings.heartbeat_url_map.get(job_name)
    if not url:
        return False

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(url, content=b"")
        if response.status_code >= 400:
            logger.warning(
                "GlitchTip heartbeat for %s returned HTTP %s",
                job_name,
                response.status_code,
            )
            return False
        return True
    except Exception:  # noqa: BLE001 — diagnostics must never raise
        logger.warning(
            "GlitchTip heartbeat for %s failed", job_name, exc_info=True
        )
        return False
