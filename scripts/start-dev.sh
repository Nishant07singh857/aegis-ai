#!/usr/bin/env bash
# AEGIS AI — start the dev stack (postgres, redis, backend, frontend).
# Thin wrapper over the root Makefile so there is ONE definition of "up".
set -euo pipefail
cd "$(dirname "$0")/.."
exec make up
