#!/usr/bin/env bash
set -euo pipefail

PORT="${PORT:-8080}"
# Default to one Gunicorn worker process with HTTP threads reserved above
# Cloud Run's concurrency cap (32 + 8 = 40) so /liveness_check and
# /readiness_check stay responsive even when every client slot is occupied by
# a long Modal or fallback request, and circuit/rate-limit/health state stays
# unified in one process. When WEB_CONCURRENCY > 1 is explicitly configured,
# HOUSEHOLD_FAILOVER_HEALTH_STATE_DIR aggregates wedge state across siblings.
WEB_CONCURRENCY="${WEB_CONCURRENCY:-1}"
THREADS="${WEB_THREADS:-40}"

if [ -z "${HOUSEHOLD_FAILOVER_HEALTH_STATE_DIR:-}" ]; then
  HOUSEHOLD_FAILOVER_HEALTH_STATE_DIR="$(
    mktemp -d "${TMPDIR:-/tmp}/pe-gateway-health.XXXXXX"
  )"
  export HOUSEHOLD_FAILOVER_HEALTH_STATE_DIR
fi

exec gunicorn \
  --bind ":${PORT}" \
  --timeout 300 \
  --workers "${WEB_CONCURRENCY}" \
  --worker-class gthread \
  --threads "${THREADS}" \
  policyengine_household_failover.cloud_run_gateway_wsgi:app
