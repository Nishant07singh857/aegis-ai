#!/usr/bin/env bash
# AEGIS AI — build + (re)start ONLY the frontend service of a compose stack.
# Usage: NEXT_PUBLIC_API_URL=https://api.example.com scripts/deploy-frontend.sh [compose_file]
# NEXT_PUBLIC_API_URL is baked into the client bundle at build time and must
# be an origin the user's BROWSER can reach (never a compose service name).
# POSTGRES_PASSWORD/SECRET_KEY/FERNET_KEY are required only for prod/staging
# (compose validates the whole file); the dev stack needs none of them.
set -euo pipefail
COMPOSE_FILE="${1:-infrastructure/docker/docker-compose.prod.yml}"
if [ -n "${1:-}" ]; then case "$COMPOSE_FILE" in /*) ;; *) COMPOSE_FILE="$PWD/$COMPOSE_FILE" ;; esac; fi
cd "$(dirname "$0")/.."
command -v docker >/dev/null || { echo "docker not found"; exit 1; }
[ -n "${NEXT_PUBLIC_API_URL:-}" ] || { echo "Missing NEXT_PUBLIC_API_URL (browser-reachable API origin, baked at build time)"; exit 1; }
case "$COMPOSE_FILE" in
  *prod*|*staging*)
    for var in POSTGRES_PASSWORD SECRET_KEY FERNET_KEY; do
      [ -n "${!var:-}" ] || { echo "Missing required env var: $var (compose validates the whole file; see $COMPOSE_FILE header)"; exit 1; }
    done
    ;;
esac
docker compose -f "$COMPOSE_FILE" up -d --build frontend
echo "Frontend deployed from $COMPOSE_FILE"
