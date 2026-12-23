#!/usr/bin/env bash
# AEGIS AI — build + (re)start ONLY the backend service of a compose stack.
# Usage: scripts/deploy-backend.sh [compose_file]   (default: prod)
# Required env for prod/staging (names only checked, values never printed):
# POSTGRES_PASSWORD, SECRET_KEY, FERNET_KEY (+ NEXT_PUBLIC_API_URL for prod,
# because compose validates the whole file even for one service).
# The dev stack needs none of these (it has dev defaults).
set -euo pipefail
COMPOSE_FILE="${1:-infrastructure/docker/docker-compose.prod.yml}"
# A user-supplied relative path is relative to the caller's cwd, not the repo.
if [ -n "${1:-}" ]; then case "$COMPOSE_FILE" in /*) ;; *) COMPOSE_FILE="$PWD/$COMPOSE_FILE" ;; esac; fi
cd "$(dirname "$0")/.."
command -v docker >/dev/null || { echo "docker not found"; exit 1; }
case "$COMPOSE_FILE" in
  *prod*|*staging*)
    for var in POSTGRES_PASSWORD SECRET_KEY FERNET_KEY; do
      [ -n "${!var:-}" ] || { echo "Missing required env var: $var (see $COMPOSE_FILE header)"; exit 1; }
    done
    ;;
esac
case "$COMPOSE_FILE" in
  *prod*)
    [ -n "${NEXT_PUBLIC_API_URL:-}" ] || { echo "Missing NEXT_PUBLIC_API_URL (prod compose requires it even for a backend-only deploy)"; exit 1; }
    ;;
esac
docker compose -f "$COMPOSE_FILE" up -d --build backend
echo "Backend deployed from $COMPOSE_FILE"
