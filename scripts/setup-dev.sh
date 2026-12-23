#!/usr/bin/env bash
# AEGIS AI — one-time dev setup: backend (Poetry) + frontend (npm ci).
# Requires: Python >=3.11,<3.12, Poetry, Node 20 + npm. See README.md.
set -euo pipefail
cd "$(dirname "$0")/.."
command -v poetry >/dev/null || { echo "poetry not found — install Poetry first (https://python-poetry.org)"; exit 1; }
command -v npm >/dev/null || { echo "npm not found — install Node 20 first"; exit 1; }
if [ ! -f backend/.env.development ]; then
  cp backend/.env.example backend/.env.development
  echo "Created backend/.env.development from the example — fill in real values before 'make up'."
fi
make setup
echo "Setup done. Start the stack with: make up   (or scripts/start-dev.sh)"
