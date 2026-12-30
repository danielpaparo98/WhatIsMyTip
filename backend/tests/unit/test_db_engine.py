"""Tests for the SQLAlchemy engine pool settings (ME-005)."""

import pytest


def test_db_pool_settings_defaults():
    from packages.shared.config import Settings

    # When no env var is provided, the Settings should default to the
    # low-memory (2, 3, 30) values.  On a 512 MB instance every pooled
    # connection is a server-side process plus an asyncpg buffer, so a
    # tight pool keeps the baseline RSS down while remaining overridable
    # via DB_POOL_SIZE / DB_MAX_OVERFLOW on larger instances.
    s = Settings()
    assert s.db_pool_size == 2
    assert s.db_max_overflow == 3
    assert s.db_pool_timeout == 30


def test_db_pool_settings_read_env(monkeypatch):
    from packages.shared.config import Settings

    monkeypatch.setenv("DB_POOL_SIZE", "12")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "20")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "45")
    s = Settings()
    assert s.db_pool_size == 12
    assert s.db_max_overflow == 20
    assert s.db_pool_timeout == 45


# ---------------------------------------------------------------------------
# asyncpg connect/statement timeouts (GlitchTip issue #444)
# ---------------------------------------------------------------------------


class TestDbTimeoutSettings:
    """Bounds on how long asyncpg may block on connect/execute.

    Without them a network black hole between the app and the managed
    Postgres hangs a connection attempt or a query for minutes (2-minute
    TCP stalls observed in GlitchTip #444), tying up pool connections
    until QueuePool overflow exhausts and unrelated jobs start failing
    with connection timeouts."""

    def test_defaults(self):
        from packages.shared.config import Settings

        s = Settings()
        assert s.db_connect_timeout == 15
        assert s.db_command_timeout == 60

    def test_read_env(self, monkeypatch):
        from packages.shared.config import Settings

        monkeypatch.setenv("DB_CONNECT_TIMEOUT", "10")
        monkeypatch.setenv("DB_COMMAND_TIMEOUT", "45")
        s = Settings()
        assert s.db_connect_timeout == 10
        assert s.db_command_timeout == 45


class TestNormalizeAsyncUrlTimeouts:
    """``_normalize_async_url`` must inject asyncpg timeouts into
    ``connect_args`` for asyncpg URLs only."""

    def test_asyncpg_url_gets_timeouts_and_app_name(self, monkeypatch):
        from packages.shared.config import settings
        from packages.shared.db import _normalize_async_url

        # F10: pin the process-wide settings singleton — leaked env vars
        # (DB_CONNECT_TIMEOUT / DB_COMMAND_TIMEOUT) from another test or
        # the CI runner must not change what this test asserts.
        monkeypatch.setattr(settings, "db_connect_timeout", 15)
        monkeypatch.setattr(settings, "db_command_timeout", 60)
        monkeypatch.delenv("DB_SSL_VERIFY", raising=False)
        url = "postgresql+asyncpg://user:pass@db.example.com:5432/app?sslmode=require"
        _, connect_args = _normalize_async_url(url)

        assert connect_args["timeout"] == 15, (
            "asyncpg connection-establishment timeout must be bounded "
            "(param name is 'timeout' for asyncpg 0.31)"
        )
        assert connect_args["command_timeout"] == 60, (
            "asyncpg per-statement timeout must be bounded"
        )
        assert (
            connect_args["server_settings"]["application_name"]
            == "whatismytip-backend"
        )
        # SSL config must still be applied alongside the timeouts.
        assert "ssl" in connect_args

    def test_asyncpg_url_without_ssl_still_gets_timeouts(self, monkeypatch):
        """Review F11: production URLs do not necessarily carry
        ``sslmode`` — the timeout injection must not be coupled to the
        SSL branch.  A plain asyncpg URL gets the timeouts but no SSL ctx."""
        from packages.shared.config import settings
        from packages.shared.db import _normalize_async_url

        monkeypatch.setattr(settings, "db_connect_timeout", 15)
        monkeypatch.setattr(settings, "db_command_timeout", 60)
        url = "postgresql+asyncpg://user:pass@db.example.com:5432/app"
        _, connect_args = _normalize_async_url(url)

        assert connect_args["timeout"] == 15
        assert connect_args["command_timeout"] == 60
        assert (
            connect_args["server_settings"]["application_name"]
            == "whatismytip-backend"
        )
        assert "ssl" not in connect_args

    def test_non_asyncpg_url_gets_no_driver_specific_args(self):
        from packages.shared.db import _normalize_async_url

        url = "sqlite+aiosqlite:///./test.db"
        _, connect_args = _normalize_async_url(url)

        assert "timeout" not in connect_args
        assert "command_timeout" not in connect_args
        assert "server_settings" not in connect_args
