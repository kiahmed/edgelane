#!/usr/bin/env bash
# `make simmer-engine-rollback` — undo the Simmer container split
# (docs/simmer_path_a_spec.md §12.5). The backend runs everything again, with
# every Simmer row the engine wrote since the cutover.
#   1. refuse while deploy/.env still says EDGELANE_BACKEND_ROLE=core
#   2. refuse during the trading day (07:00–16:30 ET, Mon–Fri) unless FORCE=1
#   3. stop both containers, copy Simmer's tables back into the backend's file,
#      retire Simmer's file (a later cutover then copies afresh)
#   4. remove the Cloudflare rule (/simmer/* goes back to the backend)
#   5. remove the engine container, start the backend (role all)
set -euo pipefail
. "$(dirname "$0")/simmer_lib.sh"
ENV_FILE=deploy/.env
COMPOSE="docker compose -f deploy/docker-compose.yml --env-file $ENV_FILE --profile simmer"
die() { echo "simmer engine rollback: $*" >&2; exit 1; }

role=$(backend_role "$ENV_FILE")
[ -z "$role" ] || [ "$role" = "all" ] || die "remove EDGELANE_BACKEND_ROLE (now '$role') from $ENV_FILE first — the backend must come back as role all"
if [ "${FORCE:-}" != "1" ]; then
  dow=$(TZ=America/New_York date +%u); hm=$(TZ=America/New_York date +%H%M)
  if [ "$dow" -le 5 ] && [ "$((10#$hm))" -ge 700 ] && [ "$((10#$hm))" -lt 1630 ]; then
    die "it is $(TZ=America/New_York date '+%a %H:%M') ET — Path B is working (07:00–16:30 ET). Run after the close, or FORCE=1"
  fi
fi

# Failure handling: until Simmer's rows are safely back in the backend's file,
# a failure restores the SPLIT as it was (backend core + engine; the tunnel rule
# is still in place) — never `all` on stale tables. After the copy, the backend's
# file is the live one, so it comes up as `all`.
copied=0
on_fail() {
  trap - ERR INT TERM HUP
  if [ "$copied" = 1 ]; then
    echo "simmer engine rollback: FAILED after the copy — starting the backend as role all" >&2
    $COMPOSE rm -sf facades-simmer-engine >/dev/null 2>&1 || true
    $COMPOSE up -d --no-build edgelane-backend
    echo "simmer engine rollback: check the tunnel rule: python3 tools/simmer_tunnel_route.py remove --apply" >&2
  else
    echo "simmer engine rollback: FAILED before the copy — restoring the split (backend core + engine)" >&2
    EDGELANE_BACKEND_ROLE=core $COMPOSE up -d --no-build edgelane-backend facades-simmer-engine
    echo "simmer engine rollback: still split; put EDGELANE_BACKEND_ROLE=core back in $ENV_FILE until it is fixed" >&2
  fi
  exit 1
}
# ERR does not fire on Ctrl-C or a dropped SSH session: those are handled too.
trap on_fail ERR INT TERM HUP

echo "simmer engine rollback: stopping the engine and the backend"
$COMPOSE stop facades-simmer-engine edgelane-backend

echo "simmer engine rollback: copying Simmer's tables back"
$COMPOSE run --rm --no-deps -T edgelane-backend python tools/simmer_engine_db.py copy-back
copied=1

echo "simmer engine rollback: routing edge.facades.trade/simmer/* back to the backend"
python3 tools/simmer_tunnel_route.py remove --apply

$COMPOSE rm -sf facades-simmer-engine
$COMPOSE up -d --no-build edgelane-backend
trap - ERR INT TERM HUP
echo "simmer engine rollback: done — the backend runs everything again"
