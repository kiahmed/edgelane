#!/usr/bin/env bash
# Refuse a backend (re)start that would run Simmer twice — or not at all
# (docs/simmer_path_a_spec.md §12.5):
#   engine running  → the backend must be EDGELANE_BACKEND_ROLE=core
#   engine stopped  → the backend must NOT be core (Simmer would run nowhere)
#   usage: bash ops/simmer_role_guard.sh [deploy/.env]
. "$(dirname "$0")/simmer_lib.sh"
ENV_FILE=${1:-deploy/.env}
role=$(backend_role "$ENV_FILE")
if engine_running; then
  [ "$role" = "core" ] && exit 0
  echo "facades-simmer-engine is running but EDGELANE_BACKEND_ROLE='${role:-unset}' in $ENV_FILE — Simmer would run twice. Set it to core, or roll back (make simmer-engine-rollback)" >&2
  exit 1
fi
[ "$role" = "core" ] || exit 0
echo "EDGELANE_BACKEND_ROLE=core in $ENV_FILE but facades-simmer-engine is not running — Simmer would run nowhere. Start it again: make simmer-engine-start (its data is in its own file — do NOT just remove the line). To undo the split: remove the line, then make simmer-engine-rollback" >&2
exit 1
