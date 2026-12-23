#!/usr/bin/env bash
# AEGIS AI — health check: backend status endpoint + frontend root.
# Usage: scripts/health-check.sh [backend_url] [frontend_url]
# Exit 0 only if both answer; prints what failed otherwise.
set -uo pipefail
BACKEND="${1:-${AEGIS_BACKEND_URL:-http://localhost:8000}}"
FRONTEND="${2:-http://localhost:3000}"
fail=0
if curl -fsS --max-time 5 "$BACKEND/api/v1/system/status" >/dev/null; then
  echo "backend  OK  $BACKEND/api/v1/system/status"
else
  echo "backend  FAIL $BACKEND/api/v1/system/status"; fail=1
fi
if curl -fsS --max-time 5 -o /dev/null "$FRONTEND/"; then
  echo "frontend OK  $FRONTEND/"
else
  echo "frontend FAIL $FRONTEND/"; fail=1
fi
exit "$fail"
