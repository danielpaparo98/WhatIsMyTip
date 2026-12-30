from datetime import datetime
from typing import Dict, List, Optional, Union

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_season() -> int:
    now = datetime.now()
    # AFL season runs roughly March-September
    # If we're in Oct-Feb, we're in off-season, still reference current year
    return now.year


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://localhost/whatismytip"
    redis_url: str = "redis://localhost:6379/0"
    # ``cors_origins`` — single source of truth.  Pydantic-settings
    # hands the value to the model as either a CSV string (from the
    # ``CORS_ORIGINS`` env var) or a list (from a programmatic
    # construction).  The field validator below normalizes BOTH
    # shapes to a clean ``List[str]`` with whitespace stripped and
    # empty entries dropped.
    # There is intentionally NO ``cors_origins_list`` property —
    # callers should always read ``settings.cors_origins`` directly.
    cors_origins: Union[str, List[str]] = Field(
        default=["http://localhost:3000", "http://127.0.0.1:3000"],
        description="Allowed CORS origins (CSV in env, list in code)",
    )
    rate_limit_per_minute: int = 60
    squiggle_api_base: str = "https://api.squiggle.com.au"
    squiggle_contact_email: str = "contact@whatismytip.com"

    # --- The Odds API (BT-ODDS, 2026-10 review) -----------------------------
    # Bookmaker head-to-head odds for AFL.  The daily odds-sync job takes
    # one snapshot per day (~30 credits/month, well inside the free tier's
    # 500/month).  Backtests settle games that have a snapshot at their
    # real decimal price and everything else at the representative
    # fallback price (see services/settlement.py).
    odds_api_key: str = ""  # Set via ODDS_API_KEY env var
    odds_api_base: str = "https://api.the-odds-api.com/v4"
    odds_api_sport_key: str = "aussie_rules_afl"
    odds_api_regions: str = "au"
    odds_sync_enabled: bool = True
    odds_sync_cron: str = "15 6 * * *"  # daily 06:15 app-tz

    # OpenRouter Configuration
    openrouter_api_key: str = ""
    openrouter_model: str = "deepseek/deepseek-v4-flash"
    # Model for the grand-final match-report research agent
    # (GF-BUDGET, 2026-09-20): the user picked `ling-3.0-flash` — very
    # cheap (~$0.02-0.06/M tokens) with a 262k context, well suited to
    # the token-heavy research loop.  Falls back to ``openrouter_model``
    # semantics only in the sense that it is its own knob; the nightly
    # explanations/talking-points keep using ``openrouter_model``.
    match_report_model: str = "inclusionai/ling-3.0-flash"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    environment: str = "development"
    admin_api_key: str = ""  # Set via ADMIN_API_KEY env var

    # Postgres TLS verification.  When True (production default), the
    # engine built in ``packages.shared.db`` will refuse any connection
    # whose certificate is not signed by a CA in the system trust
    # store AND whose hostname does not match.  Set to False ONLY for
    # local development against a Postgres container with a
    # self-signed cert.  Env var: DB_SSL_VERIFY.
    db_ssl_verify: bool = True

    # Cron Job Configuration
    cron_enabled: bool = True

    # Database connection pool configuration (ME-005).
    # All three values are read from environment variables:
    #   DB_POOL_SIZE       (default 2)
    #   DB_MAX_OVERFLOW    (default 3)
    #   DB_POOL_TIMEOUT    (default 30 seconds)
    # Defaults are tuned for the 512 MB App Platform instance: every
    # pooled connection is a server-side process plus an asyncpg buffer,
    # so a tight (2 + 3 = 5) pool keeps the baseline RSS down. Raise via
    # DB_POOL_SIZE / DB_MAX_OVERFLOW on larger instances.
    db_pool_size: int = 2
    db_max_overflow: int = 3
    db_pool_timeout: int = 30
    # Bound asyncpg connect/statement durations (GlitchTip #444).  Without
    # them a network black hole between the app and the managed Postgres
    # hangs a connection attempt or query for minutes (2-minute TCP stalls
    # were observed), tying up pool connections until QueuePool overflow
    # exhausts and unrelated jobs start failing.  Read from:
    #   DB_CONNECT_TIMEOUT  (default 15 seconds)
    #   DB_COMMAND_TIMEOUT  (default 60 seconds)
    db_connect_timeout: int = 15
    db_command_timeout: int = 60

    # --- Phase 3 in-process APScheduler cron expressions ---
    cron_timezone: str = "Australia/Perth"

    # --- Phase 3 in-process APScheduler cron expressions ---
    # The FastAPI app uses these directly via ``app.core.scheduler``.
    # The values are in AWST (the scheduler's timezone).
    daily_sync_cron: str = "*/15 * * * *"
    match_completion_cron: str = "5,20,35,50 * * * *"
    tip_generation_cron: str = "0 3 * * *"  # 3:00 AM AWST daily
    historic_refresh_cron: str = "0 4 * * 0"  # 4:00 AM AWST Sunday
    model_retrain_cron: str = "0 5 * * 1"  # 5:00 AM AWST Monday (weekly retrain)

    # Daily Sync Configuration
    current_season: int = Field(default_factory=_default_season)
    daily_sync_enabled: bool = True
    daily_sync_timeout_seconds: int = 3600  # 1 hour

    # Off-season daily-sync run window (hours, 24h clock) (LO-008).
    # During the AFL off-season the once-daily sync still runs but
    # only between these two hours so the production noise is
    # bounded.  Defaults to 02:00-04:00 local time.
    daily_sync_off_season_start_hour: int = 2
    daily_sync_off_season_end_hour: int = 4

    # Match Completion Detector
    match_completion_buffer_minutes: int = 60  # 1 hour buffer
    match_completion_check_enabled: bool = True  # Enable/disable the job
    completion_check_timeout_seconds: int = 300  # 5 minutes

    # Round-completion rerun (GF-TRIGGER): when the match-completion
    # detector observes that a round's last game just finished, a
    # one-shot tip-generation rerun is scheduled for that night at
    # this hour (scheduler timezone, 24h clock).  Completions detected
    # after the hour still rerun that night (30 min after detection).
    round_completion_rerun_hour: int = 22

    # DUP-MIG: apply pending Alembic migrations at app startup, before
    # the engine serves traffic.  The Dockerfile CMD also runs
    # `alembic upgrade head`, but the deployed DO runtime historically
    # pinned RUN_MIGRATIONS_ON_START=false, leaving the schema behind
    # the code (match_reports never came into existence).  This
    # in-process upgrade is the repo-controlled guarantee.  Failures
    # are fail-closed: the app refuses to start on a broken migration.
    schema_auto_upgrade: bool = True

    # Tip Generation
    # Phase 4: cron expressions here are interpreted by the in-process
    # APScheduler (see app/core/scheduler.py) in the FastAPI app's
    # configured timezone (default: Australia/Perth, UTC+8).  No more
    # UTC-only DO Functions triggers — the app reads these strings
    # directly so the timezone is whatever the host/container is set to.
    tip_generation_timeout_seconds: int = 1800  # 30 minutes
    tip_generation_enabled: bool = True
    tip_generation_regenerate_existing: bool = False

    # Historical Data Refresh
    # See note above — the expression is in the FastAPI app's local
    # timezone (default Australia/Perth).
    historic_refresh_enabled: bool = True
    # P0-6: derived default ([current-16, current) as a string) so the
    # admin-trigger fallback advances with the year.  An explicit
    # ``HISTORIC_REFRESH_SEASONS`` env var still overrides it.
    historic_refresh_seasons: str = Field(
        default_factory=lambda: f"{datetime.now().year - 16}-{datetime.now().year - 1}",
    )
    historic_refresh_regenerate_tips: bool = False
    # 15 minutes (safety cap for the in-process scheduler).
    historical_refresh_timeout_seconds: int = 900

    # Model Retrain (weekly ``weighted_tip`` scikit-learn refit)
    # The cron expression is interpreted in the app's local timezone
    # (default Australia/Perth).  Toggle ``model_retrain_enabled`` to
    # register/skip the job in the scheduler.
    model_retrain_enabled: bool = True
    # BT-1: boosted companion of the weekly retrain — the SAME
    # ``model_retrain_cron`` slot trains the ``boosted_tip`` XGBoost model
    # right after the linear fit (one job, two models; no separate cron
    # entry).  Flip to False for a linear-only weekly run.
    boosted_retrain_enabled: bool = True

    # Supplementary Data Sync (P3-3): scheduled refresh of the injury
    # (FootyWire) and weather (Open-Meteo) feeds.  These were previously
    # MANUAL-script-only — the injury model's point-in-time guard
    # silently starved as scraped data aged.  ``staleness_days`` trips
    # an alert when the newest scraped injury row is older than this.
    supplementary_sync_enabled: bool = True
    supplementary_sync_cron: str = "45 5 * * *"  # daily 05:45 app-tz
    supplementary_sync_staleness_days: int = 3

    # Sportix platform client credential (wafl.com.au ships this to every
    # browser; kept in env per the no-hardcoded-secrets policy so rotation
    # needs no deploy). See sportix_provider.py.
    sportix_api_key: str = "290|yQfFH5WycjbEb8eUtVtTCXZt2aWOxFpDjUYEdxgQ9326de46"

    # State-League Sync (Phase 5 rollout): scheduled sync of every
    # "live" league in ``STATE_LEAGUES`` (see
    # packages/shared/ingestion/state_leagues.py).  Runs at 04:30
    # app-tz — after the daily AFL sync, before the morning
    # tip-generation pass so local-competition fixtures/results are
    # fresh for the day's predictions.
    league_sync_enabled: bool = True
    league_sync_cron: str = "30 4 * * *"  # daily 04:30 app-tz
    # PlayHQ GraphQL endpoint (NWFL/SFL).  PlayHQ's edge WAF started
    # 403-ing our datacenter egress in 2026-10; the provider now speaks
    # browser headers.  If a block returns, point this at a same-shape
    # reverse proxy (see infra/playhq-proxy/) — an env-only change, no
    # redeploy.  PLAYHQ_PROXY_TOKEN authenticates us to that proxy
    # (sent as X-Proxy-Token); empty when talking to PlayHQ directly.
    playhq_graphql_base: str = "https://api.playhq.com/graphql"
    playhq_proxy_token: str = ""

    # Rugby-League Sync (Phase 5.2 expansion): the daily-sync job also
    # sweeps every "live" league in ``NATIONAL_LEAGUES`` (NRL, NRLW and
    # State of Origin — see
    # packages/shared/ingestion/national_leagues.py).  There is no
    # separate cron entry: the pass rides the existing daily-sync
    # schedule, and the FixtureDownload provider's shared 24h TTL cache
    # keeps it to at most one fetch per slug per day.  The in-season
    # gate (month + hour) is evaluated in the rugby-league
    # SportContext's own cron timezone (Australia/Brisbane) with its
    # own off-season months (Nov-Feb); the reduced-window hours are
    # the shared daily_sync_off_season_* settings below.
    rugby_league_sync_enabled: bool = True

    # Retry Configuration
    job_timeout_seconds: int = 3600
    # Default lock expiry when a caller does not supply one.  Callers
    # that DO supply ``expires_seconds`` (e.g. BaseJob, which passes its
    # own ``timeout_seconds`` + buffer) are honoured — a lock must never
    # expire before the job's own timeout does, or a second instance can
    # start the same job while the first is still running (JOBS-H2).
    job_lock_expire_seconds: int = 300
    # Absolute sanity ceiling for any lock acquisition, regardless of
    # what the caller requests.  Prevents an accidental multi-hour lock
    # from a bad caller value while still allowing legitimate long-job
    # TTLs (tip-generation runs up to 30 minutes).
    job_lock_max_seconds: int = 14_400
    job_max_retries: int = 3
    job_retry_delay_seconds: int = 60

    # Alerting Configuration
    alert_enabled: bool = False
    alert_webhook_url: Optional[str] = None
    # Site rebuild webhook (SSG freshness): when set, TipGenerationJob
    # POSTs to this URL after a successful tip-generation run so the
    # statically-generated frontend rebuilds with fresh tips (e.g. a
    # DigitalOcean App Platform deploy webhook).  Best-effort: failures
    # are logged and never fail the job.
    site_rebuild_webhook_url: Optional[str] = None
    site_rebuild_timeout_seconds: int = 30
    # DO-API rebuild mode (used when no generic webhook URL is set):
    # trigger POST https://api.digitalocean.com/v2/apps/{id}/deployments
    # with this app id + token.  The token is created in the DO console
    # (custom scope, App Platform write) and stored as a SECRET env var.
    site_rebuild_do_app_id: Optional[str] = None
    site_rebuild_do_token: Optional[str] = None
    alert_email_recipients: Union[str, List[str]] = []
    alert_timeout_seconds: int = 10  # webhook timeout

    # --- GlitchTip Monitoring (error tracking + cron heartbeats) -----------
    # Self-hosted GlitchTip (Sentry-protocol compatible) at
    # https://errors.whatismytip.com — see docs/glitchtip-setup.md.
    # GLITCHTIP_DSN: the backend project's DSN; empty = monitoring off
    # (dev/CI default). The SDK is errors-only: no tracing, no sessions.
    glitchtip_dsn: str = ""
    # GLITCHTIP_HEARTBEAT_URLS: JSON object mapping cron job names to their
    # GlitchTip Heartbeat monitor endpoint URLs. Jobs report a beat on
    # SUCCESS only (see app/cron/base.py); a missed beat flags a dead cron.
    # Weekly jobs (historic-refresh, model-retrain) are deliberately absent
    # — GlitchTip caps heartbeat intervals at 86400s (daily), so their
    # failures are covered by error issues + alert rules instead.
    glitchtip_heartbeat_urls: Union[str, Dict[str, str]] = ""
    # Parsed view of ``glitchtip_heartbeat_urls`` (invalid JSON degrades to
    # an empty map — monitoring config must never crash the boot).
    heartbeat_url_map: Dict[str, str] = {}

    @field_validator("alert_email_recipients", mode="before")
    @classmethod
    def _parse_alert_email_recipients(cls, v: Union[str, List[str]]) -> List[str]:
        """Parse alert_email_recipients from environment variable.

        Handles empty strings, invalid JSON, and CSV formats gracefully.
        Returns an empty list for empty/invalid inputs.
        """
        import json

        if isinstance(v, str):
            # Handle empty string or whitespace
            if not v.strip():
                return []
            # Try to parse as JSON array
            try:
                result = json.loads(v)
                if isinstance(result, list):
                    return result
                else:
                    return []
            except json.JSONDecodeError:
                # Fall back to CSV parsing like cors_origins
                return [email.strip() for email in v.split(",") if email.strip()]

        # If it's already a list, ensure all elements are strings
        if isinstance(v, list):
            return [str(item) for item in v]

        return []

    # Monitoring Configuration
    metrics_enabled: bool = True
    metrics_retention_days: int = 30

    # Security Configuration
    rate_limit_max_requests: int = 60
    rate_limit_window_seconds: int = 60
    max_request_body_bytes: int = 5242880  # 5 MB

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        """Normalize ``cors_origins`` to a clean ``List[str]``.

        Pydantic-settings reads ``CORS_ORIGINS`` from the env as a
        raw string.  We split on commas, strip whitespace, and drop
        empty entries — that way ``""`` is ``[]`` (not ``[""]``) and
        ``"  http://a ,  http://b  "`` is ``["http://a", "http://b"]``.

        This is the SINGLE source of truth for the CORS origin list.
        There is intentionally no ``cors_origins_list`` property —
        callers should always read ``settings.cors_origins`` directly.
        """
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return [str(origin).strip() for origin in v if str(origin).strip()]

    @model_validator(mode="after")
    def _parse_heartbeat_urls(self) -> "Settings":
        """Parse ``GLITCHTIP_HEARTBEAT_URLS`` into ``heartbeat_url_map``.

        Accepts a JSON object string (env var) or an already-parsed dict.
        Empty/invalid input degrades to an empty map — monitoring config
        must never crash the boot.
        """
        raw = self.glitchtip_heartbeat_urls
        if isinstance(raw, str):
            raw = raw.strip()
            if not raw:
                self.glitchtip_heartbeat_urls = {}
                self.heartbeat_url_map = {}
                return self
            import json

            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                self.glitchtip_heartbeat_urls = {}
                self.heartbeat_url_map = {}
                return self
        else:
            parsed = raw

        if not isinstance(parsed, dict):
            parsed = {}

        map_ = {str(k): v for k, v in parsed.items() if isinstance(v, str)}
        self.glitchtip_heartbeat_urls = map_
        self.heartbeat_url_map = map_
        return self

    @model_validator(mode="after")
    def _validate_production_config(self) -> "Settings":
        """Fail fast on production-incompatible configuration.

        In production we refuse to start if any of these critical
        settings are missing or hold a development default:

        - ``database_url`` must not be the ``localhost`` default and
          must include the ``+asyncpg`` driver suffix.
        - ``admin_api_key`` must be set and at least 32 characters.

        In non-production environments (development, test, staging) the
        check is skipped so local workflows remain friction-free.

        This runs at ``Settings()`` construction time, so the app never
        even gets to the lifespan hook with a broken config.
        """
        if self.environment != "production":
            return self

        localhost_defaults = (
            "postgresql+asyncpg://localhost/whatismytip",
            "postgresql://localhost/whatismytip",
        )

        errors: list[str] = []

        # DATABASE_URL — the single most common deployment blocker.
        if not self.database_url or self.database_url in localhost_defaults:
            errors.append(
                "DATABASE_URL is unset or still pointing at localhost in "
                "production. Set DATABASE_URL to the managed Postgres DSN "
                "(e.g. postgresql+asyncpg://user:pass@host:25060/dbname)."
            )
        elif "+asyncpg" not in self.database_url:
            got_driver = (
                self.database_url.split("+")[0]
                if "+" in self.database_url
                else self.database_url
            )
            errors.append(
                "DATABASE_URL must use the +asyncpg driver "
                f"(got: {got_driver})."
            )

        # ADMIN_API_KEY — must be high-entropy in production.
        if not self.admin_api_key:
            errors.append(
                "ADMIN_API_KEY is empty in production. Generate one with "
                "`python -c \"import secrets; print(secrets.token_urlsafe(48))\"`."
            )
        elif len(self.admin_api_key) < 32:
            errors.append(
                f"ADMIN_API_KEY is only {len(self.admin_api_key)} characters "
                "(minimum 32 required for production)."
            )

        if errors:
            raise ValueError("; ".join(errors))

        return self


settings = Settings()
