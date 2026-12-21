#!/usr/bin/env bash
# `make deploy-simmer-engine` — move Simmer into its own container
# (facades-simmer-engine, EDGELANE_ROLE=simmer; docs/simmer_path_a_spec.md §12.5).
#
# Order matters, and every step is safe to repeat:
#   1. refuse unless deploy/.env has EDGELANE_BACKEND_ROLE=core — otherwise the
#      backend would keep running Simmer's loops next to the new container
#   2. refuse during the trading day (07:00–16:30 ET, Mon–Fri) unless FORCE=1
#   3. build the shared image
#   4. refuse if the engine already runs (already split — use simmer-engine-restart)
#   5. stop the backend, copy its DuckDB file to Simmer's own file (the backend's
#      file is the live one here; a leftover Simmer file is stale and is retired)
#   6. start the backend (core) + the engine, wait for healthy, add the tunnel rule
#   Any failure after the stop: backend back as role all, seeded file retired,
#   tunnel rule removed.
# Never prints a secret value.
set -euo pipefail
. "$(dirname "$0")/simmer_lib.sh"
BUILDER=${1:-}
ENV_FILE=deploy/.env
COMPOSE="docker compose -f deploy/docker-compose.yml --env-file $ENV_FILE --profile simmer"
die() { echo "simmer engine cutover: $*" >&2; exit 1; }

[ -f "$ENV_FILE" ] || die "missing $ENV_FILE"
role=$(backend_role "$ENV_FILE")
[ "$role" = "core" ] || die "set EDGELANE_BACKEND_ROLE=core in $ENV_FILE first (now: '${role:-unset}') — without it Simmer would run in BOTH containers"

if [ "${FORCE:-}" != "1" ]; then
  dow=$(TZ=America/New_York date +%u); hm=$(TZ=America/New_York date +%H%M)
  if [ "$dow" -le 5 ] && [ "$((10#$hm))" -ge 700 ] && [ "$((10#$hm))" -lt 1630 ]; then
    die "it is $(TZ=America/New_York date '+%a %H:%M') ET — Path B is working (07:00–16:30 ET). Run after the close, or FORCE=1"
  fi
fi

engine_running \
  && die "facades-simmer-engine is already running — Simmer is split. For new code: make simmer-engine-restart (engine) / make deploy-be (both)"

echo "simmer engine cutover: building the image"
BUILDX_BUILDER=$BUILDER $COMPOSE build edgelane-backend

# Split but the engine down (deploy-down, crash, reboot): Simmer's file is live.
# Checked on the new image (it carries the tool) BEFORE anything is stopped, so
# no failure path below can touch that file.
$COMPOSE run --rm --no-deps -T edgelane-backend python tools/simmer_engine_db.py check \
  || die "already split — see the line above"
$COMPOSE run --rm --no-deps -T edgelane-backend python tools/simmer_engine_db.py lease-check \
  || die "Simmer's lease table is missing — make db-push, then re-run"

echo "simmer engine cutover: stopping the backend and any running engine"
# From here on, a failure must never leave Matrix, Torque and the stop guardian
# down: bring the backend back running EVERYTHING (shell env beats deploy/.env
# in compose interpolation) and say so.
restore() {
  echo "simmer engine cutover: FAILED — restarting edgelane-backend as role all (Simmer included)" >&2
  EDGELANE_BACKEND_ROLE=all $COMPOSE stop facades-simmer-engine >/dev/null 2>&1 || true
  EDGELANE_BACKEND_ROLE=all $COMPOSE stop edgelane-backend >/dev/null 2>&1 || true
  # The backend runs Simmer again on its own file. If the engine already ran, it
  # may have written rows: copy them back. Otherwise retire the seeded copy.
  # Either way the split marker goes, so a later cutover copies afresh.
  if [ "$engine_started" = 1 ]; then
    EDGELANE_BACKEND_ROLE=all $COMPOSE run --rm --no-deps -T edgelane-backend python tools/simmer_engine_db.py copy-back || true
  else
    EDGELANE_BACKEND_ROLE=all $COMPOSE run --rm --no-deps -T edgelane-backend python tools/simmer_engine_db.py retire || true
  fi
  EDGELANE_BACKEND_ROLE=all $COMPOSE rm -sf facades-simmer-engine >/dev/null 2>&1 || true
  EDGELANE_BACKEND_ROLE=all $COMPOSE up -d --no-build edgelane-backend
  python3 tools/simmer_tunnel_route.py remove --apply || echo "simmer engine cutover: could not check the tunnel rule — run: python3 tools/simmer_tunnel_route.py remove --apply" >&2
  echo "simmer engine cutover: backend is up as role all; remove EDGELANE_BACKEND_ROLE from $ENV_FILE before the next \`make deploy-be\`" >&2
}
engine_started=0
trap restore ERR
$COMPOSE stop edgelane-backend facades-simmer-engine

echo "simmer engine cutover: seeding Simmer's DuckDB file"
$COMPOSE run --rm --no-deps -T edgelane-backend python tools/simmer_engine_db.py seed

echo "simmer engine cutover: starting backend (core) + facades-simmer-engine"
# Simmer users see 404s on /simmer/* from here until the tunnel rule below is in
# place (≤ ~2 min while the engine starts) — one reason this runs after the close.
engine_started=1
$COMPOSE up -d --no-build edgelane-backend facades-simmer-engine

echo "simmer engine cutover: waiting for facades-simmer-engine to be healthy"
for _ in $(seq 1 40); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' facades-simmer-engine 2>/dev/null)" = healthy ] && break
  sleep 3
done
[ "$(docker inspect -f '{{.State.Health.Status}}' facades-simmer-engine 2>/dev/null)" = healthy ] \
  || { echo "simmer engine cutover: facades-simmer-engine not healthy after 2 min" >&2; false; }

echo "simmer engine cutover: routing edge.facades.trade/simmer/* to facades-simmer-engine"
python3 tools/simmer_tunnel_route.py add --apply
trap - ERR
echo "simmer engine cutover: done — check \`make simmer-engine-status\` and open Simmer"
