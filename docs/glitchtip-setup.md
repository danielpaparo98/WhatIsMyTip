# GlitchTip monitoring - setup and operations

WhatIsMyTip error monitoring runs on the operator's **self-hosted GlitchTip
7.0.2** instance, reached as **https://errors.whatismytip.com** (dedicated
`glitchtip-monitoring` droplet, syd1). GlitchTip is Sentry-protocol
compatible, so the app speaks to it with the standard Sentry SDKs - no
Sentry SaaS involved. This document is the operator runbook: the droplet
layout, the app-side wiring, the cron-heartbeat model, alerting, and
troubleshooting.

Recorded: 2026-12-22 - Owner: engineering - See also: `docs/operations.md`,
`docs/umami-setup.md` (sibling analytics runbook).

## Service endpoints

| Env | URL | Notes |
|---|---|---|
| Dev / CI / branch previews | (none) | `GLITCHTIP_DSN` / `NUXT_PUBLIC_SENTRY_DSN` unset -> both SDKs stay inert. Dev never calls home. |
| Prod (backend) | https://errors.whatismytip.com | Project `whatismytip-backend` DSN, `GLITCHTIP_DSN` RUN_AND_BUILD_TIME secret |
| Prod (frontend) | https://errors.whatismytip.com | Project `whatismytip-frontend` DSN, `NUXT_PUBLIC_SENTRY_DSN` BUILD_TIME on the static_site component |

Instance: GlitchTip 7.0.2 (web + celery worker) + Postgres 16 + Redis 7 +
Caddy 2 (auto Let's Encrypt TLS), all containerised on one droplet. DSNs
are public values by design (they ship in the browser bundle); treat the
backend DSN as a SECRET in the App Platform spec anyway.

## Droplet - glitchtip-monitoring

| Item | Value |
|---|---|
| Droplet | `glitchtip-monitoring`, syd1, s-1vcpu-2gb + 2G swapfile |
| Public IP | 170.64.128.106 |
| DNS | `errors` A record in the `whatismytip.com` DO zone (TTL 1800) |
| SSH | key `opencode-glitchtip-provisioning` (DO key 61783843, private key `~/.ssh/umami_analytics`) + fleet key `umami-vm-key` (60769287) |
| Stack | `/opt/glitchtip/` - `docker-compose.yml`, `.env` (SECRET_KEY, POSTGRES_PASSWORD), `Caddyfile` |
| Admin user | `paparodaniel98@gmail.com` (superuser; password delivered out-of-band - stored by the operator, not in the repo) |

First provision (2026-12-22) was done by hand over SSH (the original
cloud-init user-data was rejected by cloud-config over a Windows cp1252
encoding artefact - if you ever rebuild, keep the YAML pure ASCII). The
compose file equivalents:

```yaml
services:
  postgres:   # postgres:16-alpine, healthcheck pg_isready, volume pg-data
  redis:      # redis:7-alpine, healthcheck ping, volume redis-data
  web:        # glitchtip/glitchtip:7.0.2, envs below
  worker:     # same image, command: ./manage.py runworker
  caddy:      # caddy:2-alpine, ports 80/443, ./Caddyfile -> errors host
```

Web/worker env: `DATABASE_URL` (postgres://glitchtip:...@postgres:5432/glitchtip),
`REDIS_URL` (redis://redis:6379/0), `SECRET_KEY`,
`GLITCHTIP_DOMAIN=https://errors.whatismytip.com`, `EMAIL_URL=consolemail://`
(NOT `console://` - django-environ rejects that schema), `DEFAULT_FROM_EMAIL`,
`ENABLE_EMAIL_VERIFICATION=False`, `ALLOWED_HOSTS=errors.whatismytip.com,localhost`.

Caddyfile:

```
errors.whatismytip.com {
    encode zstd gzip
    reverse_proxy web:8000
}
```

## App-side wiring

### Backend (FastAPI) - errors-only

- Dependency: `sentry-sdk>=3.1.0` (SDK 3.x has **no** `[fastapi]` extra;
  `FastApiIntegration` auto-enables when FastAPI is importable).
- Init: `packages/shared/monitoring.py::init_glitchtip()` called at import
  time in `main.py` before the app is constructed. No-ops when
  `GLITCHTIP_DSN` is empty.
- Config: `packages/shared/config.py` - `glitchtip_dsn`,
  `glitchtip_heartbeat_urls` (JSON string), parsed `heartbeat_url_map`.
- Scope: **errors only**. No `traces_sample_rate` (omitting it fully
  disables tracing), no sessions (`auto_session_tracking=False` - GlitchTip
  ignores release-health sessions), no profiling.
- Integrations: Starlette + FastAPI (capture unhandled exceptions and 5xx;
  4xx stays quiet), LoggingIntegration (ERROR-level log records -> issues,
  which is how cron job failures surface).
- Noise filter: `before_send_filter` drops rate-limit rejections
  (`RateLimitExceeded`) and everything on `/health` or `/metrics`.

### Cron heartbeats - the GlitchTip-native way

GlitchTip **ignores** the Sentry SDK check-in protocol (accepted and
dropped at ingest), so `sentry_sdk.capture_check_in` is deliberately NOT
used. Instead, six **Heartbeat** uptime monitors pre-created in the
instance each expose an unauthenticated endpoint; a job POSTs it after a
SUCCESSFUL run, and a missed beat within the monitor interval flags the
cron as Down.

- URLs live in `GLITCHTIP_HEARTBEAT_URLS` (JSON: job name -> endpoint URL).
- `app/cron/base.py::BaseJob.execute` sends the beat via
  `packages/shared/monitoring.py::send_job_heartbeat` - success only,
  never on failure or lock-skip (a skip must not mask a dead scheduler).
- Best-effort: transport errors are logged and swallowed.

| Monitor | Interval | Job schedule |
|---|---|---|
| cron-daily-sync | 900s | `*/15 * * * *` |
| cron-match-completion | 900s | `5,20,35,50 * * * *` |
| cron-tip-generation | 86400s | `0 3 * * *` |
| cron-supplementary-sync | 86400s | `45 5 * * *` |
| cron-league-sync | 86400s | `30 4 * * *` |
| cron-odds-sync | 86400s | `15 6 * * *` |

The two weekly jobs (`historic-refresh` Sun 04:00, `model-retrain` Mon
05:00) have **no monitor**: GlitchTip caps heartbeat intervals at 86400s,
so a weekly cadence cannot be expressed - they would flap Down every day.
Their failures reach GlitchTip as error issues via the logging integration
(`BaseJob` logs `logger.exception` on failure) and page through the alert
rules below.

### Frontend (Nuxt 4 static)

- Dependency: `@sentry/nuxt@11.x` (module `@sentry/nuxt/module`).
- Init: `frontend/sentry.client.config.ts` (auto-bundled by the module;
  no plugin registration). Reads `runtimeConfig.public.sentry.dsn`
  (`NUXT_PUBLIC_SENTRY_DSN`, BUILD_TIME on the static_site component).
- `enabled: !!dsn` - dev/branch previews with no DSN construct no
  transport. Under `nitro.preset: 'static'` the SDK never initialises
  during prerender; only real browser sessions report.
- Scope: errors only - no `tracesSampleRate`, no replay (GlitchTip cannot
  ingest replay envelopes), no feedback widget.
- Source maps are NOT uploaded (would need `sentry.authToken` + org/project
  in the `sentry:` nuxt-config block). Stack traces from the browser are
  minified; accept this for now - revisit if frontend issues become hard
  to triage.

## Alerting

Two project alert rules exist (created 2026-12-22 via
`POST /api/0/projects/{org}/{project}/alerts/`):

| Project | Rule | Trigger |
|---|---|---|
| whatismytip-backend | 1 event / 15 min + uptime | new error issue OR any linked heartbeat monitor Down |
| whatismytip-frontend | 1 event / 15 min + uptime | new error issue |

Recipients default to email to organisation members - but the instance's
email is `EMAIL_URL=consolemail://` (logs to console, no SMTP yet). Until
SMTP is configured, email alerts will NOT deliver. Wire notifications by
either:

1. **SMTP** - set `EMAIL_URL=smtp://user:pass@host:587` (or smtps) in
   `/opt/glitchtip/docker-compose.yml`, `docker compose up -d`, then add
   email recipients to the alert rules in the UI, or
2. **Webhook recipient** - add a webhook recipient to the alert rule
   (GlitchTip supports generic webhook notifications), e.g. a Discord/
   Slack relay.

Heartbeat monitors notify only when linked to a project with an alert rule
that has `uptime: true` - both conditions hold (all six monitors link to
`whatismytip-backend`).

## API bootstrap (for scripting)

Auth is `Authorization: Bearer <token>`; tokens are created under user
settings in the UI (`/settings/token`) or via the API. Provisioned
2026-12-22 with the label `opencode-bootstrap` (full-scope bitmask 65535).
Useful endpoints (all under `/api/0/`):

- `POST /api/0/organizations/` - create org (`whatismytip`)
- `POST /api/0/organizations/{org}/teams/` - teams require BOTH `name`
  and `slug` (422 otherwise)
- `POST /api/0/teams/{org}/{team}/projects/` - create projects
- `GET /api/0/projects/{org}/{project}/keys/` - project DSN
- `POST /api/0/organizations/{org}/monitors/` - create monitors
  (`monitorType: "Heartbeat"`, `interval` seconds 1-86400,
  `project` = project id string). Note: the create response does not echo
  the `project` field even though it persists; PUT is broken for partial
  updates (500) - pass the full body.
- `POST /api/0/projects/{org}/{project}/alerts/` -
  `{timespanMinutes, quantity, uptime}`
- `POST /api/0/organizations/{org}/heartbeat_check/{endpoint_id}/` -
  unauthenticated beat ingest (the endpoint UUID is the credential)

Current resource IDs: projects `whatismytip-backend` = 1,
`whatismytip-frontend` = 2; heartbeat monitors = ids 7-12 (see table above
for names).

## Post-deploy verification

1. Open https://errors.whatismytip.com - dashboard loads, org
   `whatismytip` visible with both projects.
2. Trigger a test error (local machine):

   ```sh
   cd backend && uv run python -c "import sentry_sdk; \
     sentry_sdk.init(dsn='<backend DSN>'); \
     sentry_sdk.capture_message('smoke test'); sentry_sdk.flush()"
   ```

   The issue should appear in the dashboard within seconds.
3. Heartbeats: each monitor's "checks" list should show POSTs after the
   next successful job run in prod (e.g. `cron-daily-sync` within 15
   minutes of a deploy with `GLITCHTIP_HEARTBEAT_URLS` set).

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| No events arrive; SDK logs envelope POST 200 but no issue | celery worker down | `docker compose ps` on the droplet; `docker compose logs worker` |
| Ingest 403/400 from the SDK | wrong DSN or project key | re-copy from project keys (`GET /api/0/projects/{org}/{slug}/keys/`) |
| `Invalid email schema console` at boot | `EMAIL_URL=console://` | use `EMAIL_URL=consolemail://` |
| Worker crashes: `Unknown command: 'celery_worker'` | GlitchTip 7.x renamed it | `command: ./manage.py runworker` |
| DisallowedHost / 400 on internal checks | `ALLOWED_HOSTS` too strict | include `localhost` (internal) alongside the public host |
| Monitor shows Down but jobs run | beats not configured (`GLITCHTIP_HEARTBEAT_URLS` missing/unset on the service) | set the var on the App Platform service, redeploy |
| Weekly jobs "missing" monitors | by design - interval cap | covered by error issues + alert rules; see heartbeats section |
| Email alerts never arrive | no SMTP (`EMAIL_URL=consolemail://`) | configure SMTP or webhook recipients (see Alerting) |
