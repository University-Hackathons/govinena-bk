# Deployment and production operations (Feature 15)

This guide covers the backend (FastAPI) and the frontend (Next.js, `govinena-fr`). It ends with
the data-freshness limitations that operators and demo presenters must know.

## Recommended hosting

| Part | Host | Why |
| --- | --- | --- |
| PostgreSQL 16 | Supabase Postgres (same project as auth) or any managed Postgres 16 | Migrations are verified against an empty Postgres 16 database |
| Backend | A container host that runs **one long-lived process**: Render web service, Railway, Fly.io (1 machine) or a VM | The monitoring worker and rate limits run in-process; serverless hosts would stop the worker |
| Frontend | Vercel, or any Node 24 host running `next start` | Uses App Router, Proxy (middleware), and Partial Prerendering |
| Auth | Supabase Auth (existing project) | The backend verifies every token with Supabase; no signing secrets are stored |

Run a single backend replica. A second replica is safe for monitoring (job claims are atomic
and leased), but each replica keeps its own rate-limit counters, so limits would be per replica.

## Backend

### Build and start

```bash
docker build -t govinena-api ./govinena-bk
docker run --env-file production.env -p 8000:8000 govinena-api
```

The image runs `scripts/start.sh`:

1. `alembic upgrade head` (skip with `GOVINENA_SKIP_MIGRATIONS=true` if migrations run as a
   separate release step),
2. `python -m app.db.seed_catalog`, an idempotent upsert of the sourced crop/market catalog (not
   prices; disable with `GOVINENA_SEED_CATALOG=false`),
3. `uvicorn` on `$PORT` (default 8000) with proxy headers trusted only from `FORWARDED_ALLOW_IPS`.

Without Docker, on the host: `uv sync --locked --no-dev`, then `./scripts/start.sh`.

### Environment variables

Required in production (startup fails fast and names the missing variables; values are never
printed):

| Variable | Value |
| --- | --- |
| `GOVINENA_ENVIRONMENT` | `production` (the Docker image sets this) |
| `DATABASE_URL` | `postgresql+psycopg://USER:PASSWORD@HOST:5432/DB`. Production rejects SQLite |
| `GOVINENA_SUPABASE_URL` | `https://<project>.supabase.co`. Must be https |
| `GOVINENA_SUPABASE_PUBLISHABLE_KEY` | Publishable (anon) key. Never the service-role key |
| `GOVINENA_CORS_ORIGINS` | JSON list of public https frontend origins, e.g. `["https://govinena.example.com"]`. localhost is rejected |

Optional:

| Variable | Default | Notes |
| --- | --- | --- |
| `GOVINENA_ADMIN_USER_IDS` | `[]` | Supabase user UUIDs allowed to import prices |
| `GOVINENA_LOG_LEVEL` | `INFO` | `DEBUG` is rejected in production |
| `GOVINENA_REASONING_MODE` | `mock` | `openai` additionally requires `OPENAI_API_KEY` and `OPENAI_MODEL` |
| `MAP_PROVIDER` / `MAPBOX_ACCESS_TOKEN` | `manual` | `mapbox` requires a token |
| `GOVINENA_RATE_LIMIT_PER_MINUTE` | `120` | Per signed-in token (or per IP when anonymous) |
| `GOVINENA_RATE_LIMIT_EXPENSIVE_PER_MINUTE` | `12` | Agent runs, comparisons, logistics, crop risk, imports, monitoring creation |
| `GOVINENA_RATE_LIMIT_ENABLED` | on (off in `test`) | |
| `GOVINENA_EXPOSE_API_DOCS` | off in production | `/docs`, `/redoc`, `/openapi.json` |
| `GOVINENA_MONITORING_*`, `GOVINENA_NOTIFICATION_*`, `GOVINENA_PRICE_STALE_AFTER_HOURS` | see `.env.example` | |
| `PORT`, `FORWARDED_ALLOW_IPS` | `8000`, `127.0.0.1` | Set `FORWARDED_ALLOW_IPS` to the proxy's address range so per-IP limits see real clients |

### Health checks

| Endpoint | Use | Response |
| --- | --- | --- |
| `GET /health` | Liveness (container `HEALTHCHECK`) | `200 {"status":"ok"}`. Never touches the database |
| `GET /ready` | Readiness / load-balancer gate | `200` only when the database is reachable, the schema is at the latest Alembic head, and Supabase is configured; otherwise `503`. The monitoring worker (`ok`/`starting`/`stalled`/`disabled`) is reported but never fails readiness. Results are fixed codes only, with no connection details |

### Logging and correlation IDs

Logs are one JSON object per line, built from an allowlist of fields. Request bodies, headers,
query strings, exception messages and tracebacks are never logged. As a safety net, message
text is also scrubbed of bearer tokens, JWTs, `sk-`/`sb_` keys, credentials in URLs, `token=`
style parameters, email addresses and Sri Lankan mobile numbers.

Each request gets an `X-Request-ID`. A well-formed inbound ID (8–64 characters of
`[A-Za-z0-9._:-]`) is reused, so the frontend's `fe-…` IDs link both sides. The ID is returned
in the response header and attached to every log line written during the request. Monitoring
worker ticks use `worker-…` IDs.

### Security controls

- **CORS:** only the configured origins, with no credentials. Allowed request headers are
  `Authorization`, `Content-Type` and `X-Request-ID`.
- **Authentication:** every workspace endpoint requires a Supabase-verified bearer token, and
  revoked sessions are rejected. Records are always filtered by the token's user.
- **Validation:** Pydantic schemas with `extra="forbid"`. Error responses never echo input.
- **Response headers:** `X-Content-Type-Options`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer` and `Cross-Origin-Resource-Policy` on every response, plus HSTS
  in production.
- **Rate limits:** 429 responses carry `Retry-After`. `/health` and `/ready` are exempt.

### External services: timeouts and fallbacks

| Service | Timeout | On failure |
| --- | --- | --- |
| Supabase token verification | 10 s | `503`. The request is refused, never allowed through |
| OpenAI (only when `openai` mode) | 30 s per call; whole agent run capped by `GOVINENA_AGENT_TIMEOUT_SECONDS` (180 s) | The run is marked failed or retried; mock mode needs no network |
| Mapbox directions (only when `mapbox`) | 8 s (3 s connect) | Falls back to manual distance/quote entry |
| PostgreSQL | pool pre-ping | `503` with a safe message; the worker logs and retries next tick |

### Scheduler reliability

The monitoring worker runs inside the API process (`GOVINENA_MONITORING_WORKER_ENABLED`). All
job state is in the database. On restart, pending jobs are picked up again and running jobs
whose lease expired are reclaimed (see `tests/test_monitoring.py::test_worker_restart_reclaims_expired_lease_but_not_live_one`).
A failed tick (for example, the database restarting) is logged and retried on the next poll
without stopping the loop. `/ready` exposes the last successful tick as
`worker_heartbeat_at`.

## Frontend

```bash
npm ci && npm run build && npm start   # or deploy the repo to Vercel
```

| Variable | Required | Notes |
| --- | --- | --- |
| `SUPABASE_URL` | yes | https in production |
| `SUPABASE_PUBLISHABLE_KEY` | yes | Publishable key; secret or service-role keys are rejected at startup |
| `API_BASE_URL` | yes | Backend origin, used server-side only (for example `https://api.govinena.example.com`) |
| `NEXT_PUBLIC_API_BASE_URL` | optional | Only if browser code calls the backend directly |
| `NEXT_PUBLIC_SITE_URL` | recommended | Public https origin, used for canonical URLs, Open Graph, robots.txt and sitemap.xml |
| `MAP_PROVIDER`, `MAPBOX_ACCESS_TOKEN` | optional | Public `pk.` token only |

`src/instrumentation.ts` checks these when the server starts. A production server with a
missing or unsafe required value refuses to start and reports the variable name.
`SKIP_ENV_VALIDATION=true` turns that into a warning.

In Supabase Auth settings, set **Site URL** and **Redirect URLs** to the frontend origin (the
`/auth/confirm` route handles email confirmation).

## Release checklist

1. Create the PostgreSQL database and set the backend variables.
2. Deploy the backend. Startup migrates and loads the catalog. Check
   `curl https://API/ready` → `"status":"ready"`.
3. Deploy the frontend with `API_BASE_URL` pointing at the backend. Add the frontend origin to
   `GOVINENA_CORS_ORIGINS` and to the Supabase redirect URLs.
4. Sign in once as the admin and as the demo farmer, so their `users` rows exist.
5. For a demo only, load labelled synthetic prices (see [DEMO.md](DEMO.md)).
6. Smoke test: sign in, open the dashboard, add produce, generate a recommendation, accept it
   and start monitoring.

## CI

`.github/workflows/ci.yml` (backend) runs:

- ruff lint and format checks;
- Alembic upgrade on an **empty PostgreSQL 16** service, then `alembic check`, a downgrade to
  empty and another upgrade;
- a catalog load;
- the full pytest suite, including the PostgreSQL integration tests in `tests/test_postgres.py`.

The frontend workflow runs lint, typecheck, unit tests, the production build and Playwright
against `next start`. Credential-gated specs skip in CI unless `E2E_*` secrets are provided.

## Source-data freshness limitations

- **No live price feed.** Prices enter only through the admin-verified CSV import. No official
  live API is integrated, and nothing is scraped.
- **Staleness:** observations older than `GOVINENA_PRICE_STALE_AFTER_HOURS` (72 h) are marked
  stale, and comparisons require fresh observations. A gap in imports therefore makes
  recommendations unavailable rather than wrong.
- **Historical sample:** the bundled sample (`app/data/verified_prices_sample.csv`, CBSL
  29–30 Dec 2025) is a verification fixture. It is not seeded automatically and will always show
  as outdated.
- **Synthetic demo prices:** prices from `app.demo.seed` are labelled SYNTHETIC in the source
  name, document reference and import note. They are not observations and must not be used
  for real selling decisions.
- **Catalog:** markets and crops are a reviewed static list with recorded verification dates.
  Coordinates and market details can go out of date.
- **Travel and costs:** distances, durations and quotes are farmer-entered unless Mapbox is
  configured. Mapbox results are not cached by default, under standard terms.
- **Explanations** are composed from fixed, reviewed sentences. Numbers come only from the
  calculation, never from the language model.
