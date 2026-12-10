#!/bin/sh
# Production entrypoint: apply migrations, load the reference catalog, then serve.
# A single process is required: rate limits and the monitoring worker run in-process
# (the worker is safe with more replicas, but limits are per process; see DEPLOYMENT.md).
set -eu

if [ "${GOVINENA_SKIP_MIGRATIONS:-false}" != "true" ]; then
  alembic upgrade head
fi
if [ "${GOVINENA_SEED_CATALOG:-true}" = "true" ]; then
  # Idempotent upsert of the sourced crop/market reference catalog (not price data).
  python -m app.db.seed_catalog
fi

exec uvicorn app.main:app \
  --host 0.0.0.0 --port "${PORT:-8000}" \
  --proxy-headers --forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-127.0.0.1}" \
  --no-access-log --timeout-graceful-shutdown 15
