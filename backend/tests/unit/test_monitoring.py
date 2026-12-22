"""Unit tests for :mod:`packages.shared.monitoring` — GlitchTip integration.

GlitchTip is a self-hosted, Sentry-protocol-compatible error tracker.  The
backend reports errors through ``sentry-sdk`` (auto-enabled FastAPI/Starlette
integrations) pointed at the GlitchTip DSN, and cron jobs report completion
through GlitchTip **Heartbeat monitors** (plain unauthenticated POSTs to the
monitor's endpoint URL — GlitchTip ignores Sentry SDK check-ins, so the SDK
cron API is deliberately NOT used here).

Covers:
- :func:`init_glitchtip` no-op when the DSN is unset (dev/local never calls home)
- :func:`init_glitchtip` wires the DSN, environment, integrations and filter
- :func:`before_send_filter` drops noise (rate-limit rejections, health/metrics)
- :func:`send_job_heartbeat` best-effort POST semantics (disabled, success,
  network failure)
- :class:`~packages.shared.config.Settings.heartbeat_url_map` JSON parsing
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from packages.shared.config import Settings
from packages.shared.monitoring import (
    before_send_filter,
    init_glitchtip,
    send_job_heartbeat,
)

# ---------------------------------------------------------------------------
# init_glitchtip
# ---------------------------------------------------------------------------


class TestInitGlitchtip:
    def test_no_dsn_is_a_noop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An empty GLITCHTIP_DSN must leave sentry_sdk completely uninitialised."""
        monkeypatch.setattr("packages.shared.monitoring.settings.glitchtip_dsn", "")

        with patch("packages.shared.monitoring.sentry_sdk") as mock_sdk:
            result = init_glitchtip()

        assert result is False
        mock_sdk.init.assert_not_called()

    def test_dsn_wires_sentry_sdk(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A configured DSN initialises sentry_sdk with GlitchTip-safe options."""
        monkeypatch.setattr(
            "packages.shared.monitoring.settings.glitchtip_dsn",
            "https://abc123@errors.whatismytip.com/1",
        )
        monkeypatch.setattr(
            "packages.shared.monitoring.settings.environment", "production"
        )

        with patch("packages.shared.monitoring.sentry_sdk") as mock_sdk:
            result = init_glitchtip()

        assert result is True
        mock_sdk.init.assert_called_once()
        kwargs: dict[str, Any] = mock_sdk.init.call_args.kwargs
        assert kwargs["dsn"] == "https://abc123@errors.whatismytip.com/1"
        assert kwargs["environment"] == "production"
        # GlitchTip does not support release-health sessions.
        assert kwargs["auto_session_tracking"] is False
        # Errors-only: tracing must stay disabled (no traces_sample_rate).
        assert "traces_sample_rate" not in kwargs
        assert kwargs["before_send"] is before_send_filter
        # The Starlette + FastAPI + Logging integrations must be present.
        integration_names = [
            type(i).__name__ for i in kwargs["integrations"]
        ]
        assert "StarletteIntegration" in integration_names
        assert "FastApiIntegration" in integration_names
        assert "LoggingIntegration" in integration_names


# ---------------------------------------------------------------------------
# before_send_filter
# ---------------------------------------------------------------------------


class TestBeforeSendFilter:
    def _event(
        self,
        *,
        url: str | None = None,
        transaction: str | None = None,
        log_level: str | None = None,
    ) -> dict[str, Any]:
        event: dict[str, Any] = {"event_id": "x"}
        if url is not None:
            event["request"] = {"url": url}
        if transaction is not None:
            event["transaction"] = transaction
        if log_level is not None:
            event["logentry"] = {"level": log_level, "message": "boom"}
        return event

    def test_drops_rate_limit_events(self) -> None:
        """slowapi's RateLimitExceeded (429) is client noise — never report it.

        The stub intentionally mirrors slowapi's class NAME — the filter
        matches on `exc_info[0].__name__`, so the name IS the contract.
        """

        class RateLimitExceeded(Exception):  # noqa: N818 — name mirrors slowapi
            pass

        event = self._event(url="https://whatismytip.com/api/games")
        hint = {"exc_info": (RateLimitExceeded, RateLimitExceeded("ratelimit"), None)}

        assert before_send_filter(event, hint) is None

    def test_drops_health_endpoint(self) -> None:
        """Anything on /health is infrastructure probing, not an application error."""
        event = self._event(
            url="https://whatismytip.com/health", transaction="GET /health"
        )
        assert before_send_filter(event, {}) is None

    def test_drops_metrics_endpoint(self) -> None:
        """/metrics scrapes must not surface as errors either."""
        event = self._event(
            url="https://whatismytip.com/metrics", transaction="GET /metrics"
        )
        assert before_send_filter(event, {}) is None

    def test_keeps_real_api_errors(self) -> None:
        event = self._event(
            url="https://whatismytip.com/api/games?season=2026",
            transaction="GET /api/games",
        )
        assert before_send_filter(event, {}) is event

    def test_keeps_cron_log_events(self) -> None:
        """LoggingIntegration events (no request URL) pass through untouched."""
        event = self._event(log_level="error")
        assert before_send_filter(event, {}) is event

    def test_returns_none_for_missing_event(self) -> None:
        assert before_send_filter(None, {}) is None


# ---------------------------------------------------------------------------
# send_job_heartbeat
# ---------------------------------------------------------------------------


class TestSendJobHeartbeat:
    def test_disabled_when_no_urls_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Empty GLITCHTIP_HEARTBEAT_URLS → no HTTP call, returns False."""
        monkeypatch.setattr(
            "packages.shared.monitoring.settings.heartbeat_url_map", {}
        )

        with patch("packages.shared.monitoring.httpx") as mock_httpx:
            result = pytest.get_result = _run(send_job_heartbeat("daily-sync"))

        assert result is False
        mock_httpx.AsyncClient.assert_not_called()

    def test_posts_to_monitor_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A configured job URL receives an async POST and reports success."""
        monkeypatch.setattr(
            "packages.shared.monitoring.settings.heartbeat_url_map",
            {"daily-sync": "https://errors.whatismytip.com/api/0/organizations/whatismytip/heartbeat_check/abc-uuid/"},
        )

        response = MagicMock(status_code=200)
        client = MagicMock()
        client.post = AsyncMock(return_value=response)
        client.__aenter__ = _async_return(client)
        client.__aexit__ = _async_return(False)

        with patch(
            "packages.shared.monitoring.httpx.AsyncClient", return_value=client
        ):
            result = _run(send_job_heartbeat("daily-sync"))

        assert result is True
        assert client.post.call_count == 1
        assert "heartbeat_check/abc-uuid" in client.post.call_args.args[0]

    def test_http_failure_is_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A network error must never propagate — heartbeats are best-effort."""
        monkeypatch.setattr(
            "packages.shared.monitoring.settings.heartbeat_url_map",
            {"daily-sync": "https://errors.whatismytip.com/heartbeat/abc/"},
        )

        client = MagicMock()

        async def _boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("glitchtip down")

        client.post = _boom
        client.__aenter__ = _async_return(client)
        client.__aexit__ = _async_return(False)

        with patch(
            "packages.shared.monitoring.httpx.AsyncClient", return_value=client
        ):
            result = _run(send_job_heartbeat("daily-sync"))

        assert result is False

    def test_unknown_job_is_a_noop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Jobs without a configured heartbeat URL (e.g. weekly jobs) no-op."""
        monkeypatch.setattr(
            "packages.shared.monitoring.settings.heartbeat_url_map",
            {"daily-sync": "https://errors.whatismytip.com/heartbeat/abc/"},
        )

        with patch("packages.shared.monitoring.httpx") as mock_httpx:
            result = _run(send_job_heartbeat("historic-refresh"))

        assert result is False
        mock_httpx.AsyncClient.assert_not_called()


# ---------------------------------------------------------------------------
# Settings.heartbeat_url_map parsing
# ---------------------------------------------------------------------------


class TestHeartbeatUrlMapParsing:
    def _settings(self, raw: str) -> Settings:
        return Settings(
            environment="test",
            admin_api_key="x" * 40,
            glitchtip_heartbeat_urls=raw,
        )

    def test_valid_json_map(self) -> None:
        urls = {"daily-sync": "https://errors.whatismytip.com/hb/1/"}
        settings = self._settings(json.dumps(urls))
        assert settings.heartbeat_url_map == urls

    def test_empty_string_is_empty_map(self) -> None:
        assert self._settings("").heartbeat_url_map == {}

    def test_invalid_json_is_empty_map(self) -> None:
        """Bad config must not crash boot — it degrades to monitoring-off."""
        assert self._settings("not-json{").heartbeat_url_map == {}

    def test_non_string_values_are_dropped(self) -> None:
        raw = json.dumps({"daily-sync": 42, "tip-generation": "https://hb/2/"})
        settings = self._settings(raw)
        assert settings.heartbeat_url_map == {"tip-generation": "https://hb/2/"}


# ---------------------------------------------------------------------------
# Tiny sync/async helpers (pytest-asyncio auto mode handles awaits in async
# tests; these helpers let sync tests drive the async API deterministically.)
# ---------------------------------------------------------------------------


def _async_return(value: Any):
    async def _inner(*args: Any, **kwargs: Any) -> Any:
        return value

    return _inner


def _run(coro: Any) -> Any:
    import asyncio

    return asyncio.get_event_loop().run_until_complete(coro) if False else asyncio.run(coro)
