#!/usr/bin/env bash
# AEGIS AI — restore a pg_dump SQL file into the compose Postgres.
# Usage: CONFIRM_RESTORE=1 scripts/restore-database.sh <dump.sql> [compose_file]
# Relative paths are relative to the caller's cwd.
# DESTRUCTIVE: the dump's statements run against the live database.
# The explicit CONFIRM_RESTORE=1 gate is deliberate — no accidental restores.
set -euo pipefail
DUMP="${1:-}"
COMPOSE_FILE="${2:-infrastructure/docker/docker-compose.dev.yml}"
if [ -n "$DUMP" ]; then case "$DUMP" in /*) ;; *) DUMP="$PWD/$DUMP" ;; esac; fi
if [ -n "${2:-}" ]; then case "$COMPOSE_FILE" in /*) ;; *) COMPOSE_FILE="$PWD/$COMPOSE_FILE" ;; esac; fi
cd "$(dirname "$0")/.."
[ -n "$DUMP" ] && [ -f "$DUMP" ] || { echo "usage: CONFIRM_RESTORE=1 $0 <dump.sql> [compose_file]"; exit 1; }
[ "${CONFIRM_RESTORE:-}" = "1" ] || { echo "Refusing: set CONFIRM_RESTORE=1 to restore $DUMP into the compose database."; exit 1; }
command -v docker >/dev/null || { echo "docker not found"; exit 1; }
docker compose -f "$COMPOSE_FILE" exec -T postgres psql -U aegis -d aegis -v ON_ERROR_STOP=1 < "$DUMP"
echo "Restore complete from $DUMP"
