# GlitchTip monitoring — setup and operations

WhatIsMyTip error monitoring runs on the operator's **shared self-hosted
GlitchTip instance** — the same droplet that serves `errors.resumeroo.com`
and `errors.howsthespot.com` — reached for this project as
**https://errors.whatismytip.com**. WhatIsMyTip is an **organization**
(`whatismytip`) with two projects in that instance, not a separate
deployment. GlitchTip is Sentry-protocol compatible, so the app speaks to
it with the standard Sentry SDKs. This document is the operator runbook:
access, the app-side wiring, the cron-heartbeat model, alerting, and
troubleshooting.

Recorded: 2026-12-22 · Owner: engineering · See also: `docs/operations.md`,
`docs/umami-setup.md` (sibling analytics runbook, same fleet pattern).

## Service endpoints

| Env | URL | Notes |
|---|---|---|
| Dev / CI / branch previews | (none) | `GLITCHTIP_DSN` / `NUXT_PUBLIC_SENTRY_DSN` unset → both SDKs stay inert. Dev never calls home. |
| Prod (backend) | shared instance | Project `whatismytip-backend` DSN → `GLITCHTIP_DSN` RUN_AND_BUILD_TIME secret |
| Prod (frontend) | shared instance | Project `whatismytip-frontend` DSN → `NUXT_PUBLIC_SENTRY_DSN` BUILD_TIME on the static_site component |

Dashboard (any served host works — same instance):
https://errors.whatismytip.com · https://errors.resumeroo.com ·
https://errors.howsthespot.com

DSN keys carry the host `errors.howsthespot.com` — that is the instance's
`GLITCHTIP_DOMAIN` and the fleet convention (ResumeRoo's DSNs do the same).
All three hosts resolve to the same droplet and serve ingest + dashboard.

## Shared droplet — `glitchtip`

| Item | Value |
|---|---|
| Droplet | `glitchtip` (DO ID 620688403), 209.38.86.201, syd1 |
| Stack | `/opt/glitchtip/` — docker compose: `postgres` (18), `glitchtip` (image `glitchtip/glitchtip:7.0.0`, web + worker), `caddy` (2-alpine) |
| Reverse proxy | Caddyfile site block `errors.howsthespot.com, errors.resumeroo.com, errors.whatismytip.com` → `reverse_proxy glitchtip:8000` (backup: `Caddyfile.bak-20261222-wimt`) |
| DNS | `errors` A record in the `whatismytip.com` DO zone → 209.38.86.201 (added 2026-12-22, mirrors the `analytics.whatismytip.com` pattern on the shared Umami droplet) |
| ALLOWED_HOSTS | `errors.whatismytip.com` added to the `glitchtip` service's `ALLOWED_HOSTS` in `docker-compose.yml` (backup `docker-compose.yml.bak-20261222-wimt`) — a new vhost 400s without it |
| SSH | fleet key `umami-vm-key` (DO key 60769287); private key lives at `ResumeRoo/.secrets/umami_vm_key` in the local repos checkout |
| Health | `curl -fsS https://errors.whatismytip.com/_health/` → `ok` |
| Instance ops | `cd /opt/glitchtip && docker compose ps` / `logs -f glitchtip` — compose service is named **`glitchtip`** (not `web`) |

WhatIsMyTip resources created 2026-12-22 (via the API with a bootstrap
token, see below): organization `whatismytip`, team `default-team`,
projects `whatismytip-backend` (id 7) and `whatismytip-frontend` (id 8),
six Heartbeat monitors, and one alert rule per project.

## App-side wiring

### Backend (FastAPI) — errors-only

- Dependency: `sentry-sdk>=3.1.0` (SDK 3.x has **no** `[fastapi]` extra;
  `FastApiIntegration` auto-enables when FastAPI is importable).
- Init: `packages/shared/monitoring.py::init_glitchtip()` called at import
  time in `main.py` before the app is constructed. No-ops when
  `GLITCHTIP_DSN` is empty.
- Config: `packages/shared/config.py` — `glitchtip_dsn`,
  `glitchtip_heartbeat_urls` (JSON string), parsed `heartbeat_url_map`.
- Scope: **errors only**. No `traces_sample_rate` (omitting it fully
  disables tracing), no sessions, no profiling.
- Integrations: Starlette + FastAPI (capture unhandled exceptions and 5xx;
  4xx stays quiet), LoggingIntegration (ERROR-level log records → issues,
  which is how cron job failures surface).
- Noise filter: `before_send_filter` drops rate-limit rejections
  (`RateLimitExceeded`) and everything on `/health` or `/metrics`.

### Cron heartbeats — the GlitchTip-native way

GlitchTip **ignores** the Sentry SDK check-in protocol (accepted and
dropped at ingest), so `sentry_sdk.capture_check_in` is deliberately NOT
used. Instead, six **Heartbeat** uptime monitors pre-created in the
instance each expose an unauthenticated endpoint; a job POSTs it after a
SUCCESSFUL run, and a missed beat within the monitor interval flags the
cron as Down.

- URLs live in `GLITCHTIP_HEARTBEAT_URLS` (JSON: job name → endpoint URL).
- `app/cron/base.py::BaseJob.execute` sends the beat via
  `packages/shared/monitoring.py::send_job_heartbeat` — success only,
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
so a weekly cadence cannot be expressed — they would flap Down every day.
Their failures reach GlitchTip as error issues via the logging integration
(`BaseJob` logs `logger.exception` on failure) and page through the alert
rules below.

### Frontend (Nuxt 4 static)

- Dependency: `@sentry/nuxt@11.x` (module `@sentry/nuxt/module`).
- Init: `frontend/sentry.client.config.ts` (auto-bundled by the module;
  no plugin registration). Reads `runtimeConfig.public.sentry.dsn`
  (`NUXT_PUBLIC_SENTRY_DSN`, BUILD_TIME on the static_site component).
- `enabled: !!dsn` — dev/branch previews with no DSN construct no
  transport. Under `nitro.preset: 'static'` the SDK never initialises
  during prerender; only real browser sessions report.
- Scope: errors only — no `tracesSampleRate`, no replay (GlitchTip cannot
  ingest replay envelopes), no feedback widget.
- Source maps are NOT uploaded (would need `sentry.authToken` + org/project
  in the `sentry:` nuxt-config block). Stack traces from the browser are
  minified; accept this for now — revisit if frontend issues become hard
  to triage.

## Alerting

One alert rule per project (created 2026-12-22 via
`POST /api/0/projects/{org}/{project}/alerts/`):
`{timespanMinutes: 15, quantity: 1, uptime: true}` — a new error issue or
a linked heartbeat monitor going Down notifies the organisation members
(the shared instance has working email delivery, unlike a bare instance).

Heartbeat monitors notify only when linked to a project with an alert rule
that has `uptime: true` — all six monitors link to `whatismytip-backend`
(verified in the DB; the monitor API response does not echo the `project`
field even though it persists).

## API bootstrap (for scripting)

Auth is `Authorization: Bearer <token>`; tokens are created in the UI
(user settings → Auth Tokens, scopes as a bitmask; full access = 65535).
A bootstrap token with label **`wimt-ops-bootstrap`** was minted on the
droplet via the ORM (idempotent — re-read, don't re-create):

```sh
ssh -i ResumeRoo/.secrets/umami_vm_key root@209.38.86.201
cd /opt/glitchtip && docker compose exec -T glitchtip ./manage.py shell -c "
from apps.api_tokens.models import APIToken
print(APIToken.objects.get(label='wimt-ops-bootstrap').token)"
```

Useful endpoints (all under `/api/0/`, org `whatismytip`):

- `POST /api/0/organizations/` — create org
- `POST /api/0/organizations/{org}/teams/` — teams require BOTH `name`
  and `slug` (422 otherwise)
- `POST /api/0/teams/{org}/{team}/projects/` — create projects
- `GET /api/0/projects/{org}/{project}/keys/` — project DSN
- `POST /api/0/organizations/{org}/monitors/` — create monitors
  (`monitorType: "Heartbeat"`, `interval` seconds 1-86400, `project` =
  project id string). The create response does not echo `project` even
  though it persists; partial PUT updates 500 — pass the full body.
- `POST /api/0/projects/{org}/{project}/alerts/` —
  `{timespanMinutes, quantity, uptime}`
- `POST /api/0/organizations/{org}/heartbeat_check/{endpoint_id}/` —
  unauthenticated beat ingest (the endpoint UUID is the credential)

## Post-deploy verification

1. Open https://errors.whatismytip.com — organisation `whatismytip` with
   both projects, six heartbeat monitors, alert rules.
2. Trigger a test error (local machine):

   ```sh
   cd backend && uv run python -c "import sentry_sdk; \
     sentry_sdk.init(dsn='<backend DSN>'); \
     sentry_sdk.capture_message('smoke test'); sentry_sdk.flush()"
   ```

   The issue appears in `whatismytip-backend` within seconds (verified
   2026-12-22).
3. Heartbeats: after the next successful prod cron run, each monitor's
   Checks tab shows the POST (`cron-daily-sync` within 15 minutes of a
   deploy carrying `GLITCHTIP_HEARTBEAT_URLS`).

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| No events arrive; SDK logs envelope POST 200 but no issue | ingest worker busy | `docker compose ps` + `docker compose logs glitchtip` on the droplet; issues are processed async — re-check after a minute |
| Ingest 403/400 from the SDK | wrong DSN or project key | re-copy from `GET /api/0/projects/whatismytip/{slug}/keys/` |
| Monitor shows Down but jobs run | beats not configured (`GLITCHTIP_HEARTBEAT_URLS` missing/unset on the service) | set the var on the App Platform service, redeploy |
| Monitor shows Down, env var IS set | job failing before the success beat (or droplet egress broken) | check `job_executions` / backend logs — a failed run never beats by design |
| Weekly jobs "missing" monitors | by design — interval cap | covered by error issues + alert rules; see heartbeats section |
| `errors.whatismytip.com` unreachable / TLS handshake fails | DNS record, Caddy site block, or cert missing | A record → 209.38.86.201 in the DO zone; site block in `/opt/glitchtip/Caddyfile`; then `docker compose restart caddy` (a plain `caddy reload` did NOT pick up the new name — the restart forces cert issuance) |
| vhost serves but 400s | Django `ALLOWED_HOSTS` missing the host | add to the `glitchtip` service env in `/opt/glitchtip/docker-compose.yml`, `docker compose up -d` |
| 422 creating a team | `slug` missing | teams require both `name` and `slug` |
| Partial monitor PUT → 500 | API limitation | full-body PUT or delete + recreate with `project` set |
