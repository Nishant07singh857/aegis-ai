#!/usr/bin/env bash
# AEGIS AI — dump the compose Postgres database to a timestamped file.
# Usage: scripts/backup-database.sh [compose_file] [out_dir]
# Default: dev stack, ./backups/ (repo root). User-supplied relative paths
# are relative to the caller's cwd. The dump is taken INSIDE the postgres
# container (pg_dump ships with the image), so no host psql is needed.
# Written to <file>.partial first and renamed only on success, so a failed
# dump never masquerades as a complete backup.
set -euo pipefail
COMPOSE_FILE="${1:-infrastructure/docker/docker-compose.dev.yml}"
OUT_DIR="${2:-backups}"
if [ -n "${1:-}" ]; then case "$COMPOSE_FILE" in /*) ;; *) COMPOSE_FILE="$PWD/$COMPOSE_FILE" ;; esac; fi
if [ -n "${2:-}" ]; then case "$OUT_DIR" in /*) ;; *) OUT_DIR="$PWD/$OUT_DIR" ;; esac; fi
cd "$(dirname "$0")/.."
command -v docker >/dev/null || { echo "docker not found — this script backs up the compose Postgres"; exit 1; }
mkdir -p "$OUT_DIR"
OUT="$OUT_DIR/aegis-$(date +%Y%m%d-%H%M%S).sql"
docker compose -f "$COMPOSE_FILE" exec -T postgres pg_dump -U aegis -d aegis > "$OUT.partial"
mv "$OUT.partial" "$OUT"
echo "Backup written: $OUT ($(wc -c < "$OUT") bytes)"
