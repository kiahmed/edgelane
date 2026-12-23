#!/usr/bin/env bash
#
# deploy.sh — deploy EdgeLane to production.
#
#   Frontend (market UI)        -> Vercel              -> https://<project>.vercel.app
#   Backend  (FastAPI + Torque) -> local Docker host   -> Cloudflare tunnel (HTTPS)
#
# The Torque order-builder ships WITH the backend (served at /torque); only the
# market dashboard (market/ui/index.html) goes to Vercel. The legacy single-file
#
# Run `./deploy.sh --help` for usage. Normally invoked via the Makefile:
#   make deploy-be      backend only   (DEPLOY=local_container)
#   make deploy-market_matrix      frontend only  (Vercel)
#   make deploy-prod    both

set -euo pipefail

# ----------------------------------------------------------------------------
# Paths + config
# ----------------------------------------------------------------------------
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$ROOT_DIR/deploy"
TOOLS_DIR="$ROOT_DIR/tools"
DEPLOY_ENV="$DEPLOY_DIR/.env"
COMPOSE_FILE="$DEPLOY_DIR/docker-compose.yml"
BACKEND_CONFIG="$ROOT_DIR/edgelane_market.config"
UI_SRC="$ROOT_DIR/market/ui"
DIST_DIR="$ROOT_DIR/dist"
SIMMER_UI_SRC="$ROOT_DIR/simmer/ui"

# Load deploy/.env if present (tunnel token, image, Vercel project, API base).
if [ -f "$DEPLOY_ENV" ]; then
  set -a; . "$DEPLOY_ENV"; set +a
fi

# Where the backend lands. 'local_container' = docker compose on this host
# behind a Cloudflare tunnel. 'cloud' is reserved for a future hosted target.
DEPLOY_TARGET="${DEPLOY_TARGET:-local_container}"
VERCEL_PROJECT="${VERCEL_PROJECT:-edgelane-matrix}"
# ⚠ Both Vercel hostnames are listed EXACTLY in the backend CORS regex
# (config.py cors_allow_origin_regex) — renaming a project means updating it.
SIMMER_VERCEL_PROJECT="${SIMMER_VERCEL_PROJECT:-edgelane-simmer}"
# Parent portal domain. Matrix and Simmer are also served from
# matrix./simmer.<FACADES_DOMAIN>, so those origins must be in the Supabase Auth
# redirect allow-list or magic-link and confirmation emails bounce to a host the
# project does not trust. Torque is deliberately absent — it has no public
# subdomain yet. Source of truth for which products are live: the facades-portal
# repo, scripts/products.json. Set FACADES_DOMAIN= (empty) to opt out entirely.
FACADES_DOMAIN="${FACADES_DOMAIN:-facades.trade}"
EDGELANE_API_BASE="${EDGELANE_API_BASE:-}"
COMPOSE="docker compose -f $COMPOSE_FILE --env-file $DEPLOY_ENV"

# ----------------------------------------------------------------------------
# Flags
# ----------------------------------------------------------------------------
DO_FRONTEND=false
DO_FRONTEND_SETUP=false
DO_BACKEND=false
DO_SIMMER=false
DO_SIMMER_BUILD=false
VERCEL_CLEAN_PROJECT=""
DO_CLEAN=false
DRY_RUN=false
ASSUME_YES=false
SKIP_DB=false

# ----------------------------------------------------------------------------
# Pretty output
# ----------------------------------------------------------------------------
if [ -t 1 ]; then
  BOLD='\033[1m'; DIM='\033[2m'; RED='\033[0;31m'; GREEN='\033[0;32m'
  YELLOW='\033[0;33m'; BLUE='\033[0;34m'; NC='\033[0m'
else
  BOLD=''; DIM=''; RED=''; GREEN=''; YELLOW=''; BLUE=''; NC=''
fi
info()  { printf "${BLUE}==>${NC} %s\n" "$*"; }
ok()    { printf "${GREEN}✓${NC} %s\n" "$*"; }
warn()  { printf "${YELLOW}!${NC} %s\n" "$*"; }
die()   { printf "${RED}✗ %s${NC}\n" "$*" >&2; exit 1; }

# Run a command, or just print it in dry-run mode.
run() {
  if $DRY_RUN; then
    printf "${DIM}[dry-run]${NC} %s\n" "$*"
  else
    printf "${DIM}\$ %s${NC}\n" "$*"
    "$@"
  fi
}

usage() {
  cat <<EOF
${BOLD}deploy.sh${NC} — deploy EdgeLane (frontend → Vercel, backend → Docker + Cloudflare tunnel)

${BOLD}USAGE${NC}
  ./deploy.sh [targets] [options]

${BOLD}TARGETS${NC} (default: frontend + backend)
  -f, --frontend          Deploy only the market UI (Vercel)
  -b, --backend           Deploy only the backend (Docker + tunnel)
  -S, --frontend-setup    One-time: create/link the Vercel projects + Edge Config
  -s, --simmer            Deploy only the Simmer UI (Vercel, simmer/ui)
      --simmer-build      Build + bake Simmer's config from deploy/.env, no deploy
      --vercel-clean <p>  Delete a Vercel project's old deployments, keeping the live one
      (no target)         Deploy frontend + backend (Simmer only with -s)

${BOLD}OPTIONS${NC}
  -t, --target <name>     Backend target: local_container (default) | cloud
      --clean             Wipe local build artifacts before staging (see CLEAN=1)
  -n, --dry-run           Print every command without running it
  -y, --yes               Don't prompt for confirmation
      --skip-db           Skip the Supabase migration push (full deploy only)
  -h, --help              Show this help

${BOLD}CONFIG${NC} (deploy/.env or env overrides)
  DEPLOY_TARGET=$DEPLOY_TARGET
  VERCEL_PROJECT=$VERCEL_PROJECT
  EDGELANE_API_BASE=${EDGELANE_API_BASE:-<unset>}

${BOLD}EXAMPLES${NC}
  ./deploy.sh -n                 # dry-run the full deploy
  ./deploy.sh -b                 # backend only (local container + tunnel)
  ./deploy.sh -f                 # frontend only (Vercel)
  ./deploy.sh -b -t cloud        # (reserved) hosted backend target

${BOLD}PREREQS${NC}
  backend:   docker + docker compose; deploy/.env with SUPABASE_URL +
             SUPABASE_SERVICE_KEY (quick tunnel publishes its URL there);
             edgelane_market.config with production Tradier token (DEVMODE=false)
  frontend:  vercel CLI (npm i -g vercel) + VERCEL_TOKEN in deploy/.env
             (or 'vercel login'). EDGELANE_API_BASE is REQUIRED — the
             named tunnel hostname baked into both SPAs; there is no runtime
             discovery fallback, so a blank value ships an unreachable UI.
EOF
}

# ----------------------------------------------------------------------------
# Parse args
# ----------------------------------------------------------------------------
while [ $# -gt 0 ]; do
  case "$1" in
    -f|--frontend) DO_FRONTEND=true ;;
    -S|--frontend-setup) DO_FRONTEND_SETUP=true ;;
    -b|--backend)  DO_BACKEND=true ;;
    -s|--simmer)   DO_SIMMER=true ;;
    --simmer-build) DO_SIMMER_BUILD=true ;;
    --vercel-clean) shift; VERCEL_CLEAN_PROJECT="${1:-}"
                    [ -n "$VERCEL_CLEAN_PROJECT" ] || die "--vercel-clean needs a project name (e.g. $VERCEL_PROJECT or $SIMMER_VERCEL_PROJECT)" ;;
    -t|--target)   shift; DEPLOY_TARGET="${1:-}"; [ -n "$DEPLOY_TARGET" ] || die "--target needs a value" ;;
    --clean)       DO_CLEAN=true ;;
    -n|--dry-run)  DRY_RUN=true ;;
    -y|--yes)      ASSUME_YES=true ;;
    --skip-db)     SKIP_DB=true ;;
    -h|--help)     usage; exit 0 ;;
    *) die "unknown option: $1  (try --help)" ;;
  esac
  shift
done

# No explicit target => do both classic targets (Simmer stays opt-in via -s).
if ! $DO_FRONTEND && ! $DO_BACKEND && ! $DO_SIMMER && ! $DO_SIMMER_BUILD && ! $DO_FRONTEND_SETUP \
   && [ -z "$VERCEL_CLEAN_PROJECT" ]; then DO_FRONTEND=true; DO_BACKEND=true; fi

# Idempotently set KEY=VALUE in deploy/.env (append or replace in place).
_env_upsert() {
  local key="$1" val="$2" f="$DEPLOY_ENV"
  touch "$f"
  if grep -q "^${key}=" "$f" 2>/dev/null; then
    # portable in-place edit (BSD/GNU): rewrite via a temp file
    grep -v "^${key}=" "$f" > "${f}.tmp" && printf '%s=%s\n' "$key" "$val" >> "${f}.tmp" && mv "${f}.tmp" "$f"
  else
    printf '%s=%s\n' "$key" "$val" >> "$f"
  fi
}

# Extract a top-level JSON string field with python3 (jq is not assumed present).
_json_get() { python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get(sys.argv[1],"") or "")' "$1" 2>/dev/null; }

# Resolve a Vercel REST API bearer token WITHOUT asking the user to manage one:
#   1. $VERCEL_TOKEN      — explicit manual override, if exported
#   2. the Vercel CLI login (~/.local/share/com.vercel.cli/auth.json) — the SAME
#      credential `vercel deploy` uses, auto-refreshed by `vercel login`. A token
#      past its expiresAt is treated as absent so the caller re-prompts login.
#   3. $VERCEL_API_TOKEN  — a permanent token in deploy/.env, so a headless host
#      can deploy without ever running `vercel login`
# Prints the token (empty string if none resolvable).
_VERCEL_AUTH_JSON="${VERCEL_AUTH_JSON:-$HOME/.local/share/com.vercel.cli/auth.json}"
_vercel_token() {
  if [ -n "${VERCEL_TOKEN:-}" ]; then printf '%s' "$VERCEL_TOKEN"; return 0; fi
  if [ -f "$_VERCEL_AUTH_JSON" ]; then
    local t
    t=$(python3 -c '
import json,sys,time
try:
    d=json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
tok=d.get("token") or ""
exp=d.get("expiresAt")   # epoch — seconds or millis depending on CLI version
if exp and exp > 1e12:   # 13-digit value ⇒ milliseconds; normalize to seconds
    exp=exp/1000
if tok and (not exp or exp > time.time()):   # a past token is treated as absent
    sys.stdout.write(tok)
' "$_VERCEL_AUTH_JSON" 2>/dev/null || true)
    if [ -n "$t" ]; then printf '%s' "$t"; return 0; fi
  fi
  printf '%s' "${VERCEL_API_TOKEN:-}"
}

# Run the Vercel CLI with explicit auth. `--token` is passed rather than relying
# on $VERCEL_TOKEN being picked up from the environment: which env names the CLI
# honors varies by version, while `--token` has always worked. The token is NEVER
# echoed — `run()` prints its arguments, so these calls bypass it.
_vc() {
  local tok; tok="$(_vercel_token)"
  if $DRY_RUN; then
    printf "${DIM}[dry-run]${NC} vercel %s%s\n" "$*" "${tok:+ --token ***}"
    return 0
  fi
  printf "${DIM}\$ vercel %s%s${NC}\n" "$*" "${tok:+ --token ***}"
  if [ -n "$tok" ]; then vercel "$@" --token "$tok"; else vercel "$@"; fi
}

# Same, but quiet — for probes whose output we inspect ourselves.
_vc_q() {
  local tok; tok="$(_vercel_token)"
  if [ -n "$tok" ]; then vercel "$@" --token "$tok" 2>/dev/null
  else vercel "$@" 2>/dev/null; fi
}

# Fail early with a message that names every way to authenticate.
_require_vercel_auth() {
  if $DRY_RUN; then warn "skipping Vercel auth check (dry-run)"; return 0; fi
  local who; who="$(_vc_q whoami)"
  [ -n "$who" ] && { ok "Vercel auth OK ($who)"; return 0; }
  die "Vercel auth failed — set VERCEL_TOKEN (or VERCEL_API_TOKEN) in deploy/.env, or run 'vercel login'"
}

confirm() {
  $ASSUME_YES && return 0
  $DRY_RUN && return 0
  printf "${YELLOW}%s${NC} [y/N] " "$1"
  read -r ans
  case "$ans" in [yY]|[yY][eE][sS]) return 0 ;; *) return 1 ;; esac
}

need() {
  command -v "$1" >/dev/null 2>&1 && return 0
  $DRY_RUN && { warn "$1 not found (ignored in dry-run) — $2"; return 0; }
  die "$1 not found — $2"
}

# ----------------------------------------------------------------------------
# Backend: local Docker container behind a Cloudflare tunnel
# ----------------------------------------------------------------------------
deploy_backend_local_container() {
  need docker "install Docker + docker compose"

  [ -f "$COMPOSE_FILE" ] || die "missing $COMPOSE_FILE"
  if [ ! -f "$BACKEND_CONFIG" ]; then
    $DRY_RUN && warn "missing $BACKEND_CONFIG (ignored in dry-run)" \
             || die "missing $BACKEND_CONFIG — copy edgelane_market.config.example and fill in Tradier token"
  fi
  if [ ! -f "$DEPLOY_ENV" ]; then
    $DRY_RUN && warn "missing $DEPLOY_ENV (ignored in dry-run)" \
             || die "missing $DEPLOY_ENV — copy deploy/.env.example and fill in CF_TUNNEL_TOKEN"
  fi

  # Guardrails: production backend should run live Tradier, market-hours gated.
  if [ -f "$BACKEND_CONFIG" ] && grep -q '^DEVMODE=true' "$BACKEND_CONFIG"; then
    warn "edgelane_market.config has DEVMODE=true (sandbox Tradier). Production usually wants DEVMODE=false."
    confirm "Deploy backend with DEVMODE=true anyway?" || die "aborted — set DEVMODE=false in edgelane_market.config"
  fi
  # The named tunnel needs its connector token — without it the cloudflared
  # container can't attach to the tunnel and the backend has no public URL.
  # (compose also refuses to start on a blank CF_TUNNEL_TOKEN.)
  if [ -f "$DEPLOY_ENV" ] && ! grep -qE '^CF_TUNNEL_TOKEN=.+' "$DEPLOY_ENV"; then
    $DRY_RUN && warn "CF_TUNNEL_TOKEN missing in deploy/.env (ignored in dry-run)" \
             || die "CF_TUNNEL_TOKEN must be set in deploy/.env — create the named tunnel and route ${EDGELANE_API_BASE:-https://edge.facades.trade} to http://edgelane-backend:8789 (see deploy/.env.example)"
  fi

  # Simmer split: never (re)start the backend as `all` next to facades-simmer-engine.
  bash "$ROOT_DIR/ops/simmer_role_guard.sh" "$DEPLOY_ENV" || die "aborted — see the line above"

  info "Deploying backend -> local Docker container + Cloudflare tunnel"
  confirm "Build and (re)start the EdgeLane backend stack on this host?" || die "aborted"
  # After the Simmer split the engine runs the same image: rebuild + recreate it
  # too, so the two containers never run different code.
  local _compose=$COMPOSE
  docker ps -q -f name='^facades-simmer-engine$' 2>/dev/null | grep -q . && _compose="$COMPOSE --profile simmer"
  run $_compose build
  # Simmer runs only while it holds its Supabase lease (migration 0054): without
  # it, this image would leave Simmer — live exits included — stopped.
  run $COMPOSE run --rm --no-deps -T edgelane-backend python tools/simmer_engine_db.py lease-check \
    || die "a Simmer migration (0054 or 0062, named above) is not in Supabase — run the DB push first (make db-push), then redeploy"
  run $_compose up -d
  ok "backend stack up — API on http://127.0.0.1:${EDGELANE_PORT:-8789}, public via the Cloudflare tunnel"
}

deploy_backend() {
  case "$DEPLOY_TARGET" in
    local_container) deploy_backend_local_container ;;
    cloud) die "DEPLOY_TARGET=cloud is reserved and not implemented yet — use local_container" ;;
    *) die "unknown DEPLOY_TARGET '$DEPLOY_TARGET' (expected local_container | cloud)" ;;
  esac
}

# ----------------------------------------------------------------------------
# Frontend: stage market/ui -> dist/, bake the backend URL, deploy to Vercel
# ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------
# CENTRALIZED FRONTEND SETUP — provisions everything the Vercel-hosted frontends
# (Matrix + Simmer) need, ONCE, idempotently. Torque is backend-served and
# intentionally not on Vercel, so it is untouched here.
#   1. link/create both Vercel projects
#   2. sync the Supabase Auth redirect allow-list to the live origins
# Re-running is safe: each step no-ops when already done.
#
# There is no Edge Config / URL-pointer step any more: the backend sits behind a
# NAMED Cloudflare tunnel on a permanent hostname (edge.facades.trade), which
# both SPAs bake at deploy time from EDGELANE_API_BASE.
# ----------------------------------------------------------------------------
_link_project() {  # dir  project-name
  local dir="$1" name="$2"
  if [ -f "$dir/.vercel/project.json" ]; then
    ok "  $name already linked ($dir/.vercel/project.json)"
  else
    info "  linking/creating Vercel project '$name' ($dir)"
    ( cd "$dir" && _vc link --yes --project "$name" )
  fi
}

frontend_setup() {
  export VERCEL_TELEMETRY_DISABLED=1
  # Project linking needs auth; see _vercel_token for where it comes from.
  local tok; tok="$(_vercel_token)"
  if [ -z "$tok" ]; then
    if $DRY_RUN; then
      warn "dry-run: no Vercel token resolvable now"
    else
      die "Vercel auth needed — set VERCEL_TOKEN (or VERCEL_API_TOKEN) in deploy/.env, or run 'vercel login', then re-run frontend-setup"
    fi
  else
    ok "Vercel token resolved (deploy/.env or CLI login)"
  fi

  info "1/2  Vercel projects"
  _link_project "$ROOT_DIR"      "$VERCEL_PROJECT"          # Matrix (repo root)
  _link_project "$SIMMER_UI_SRC" "$SIMMER_VERCEL_PROJECT"   # Simmer (simmer/ui)

  info "2/2  Supabase Auth redirect allow-list (Matrix + Simmer origins)"
  _sync_auth_allow_list

  ok "frontend setup complete. Now: make deploy-market_matrix  and  make deploy-simmer"
}

# Redirect patterns for the facades.trade product subdomains, as a comma-prefixed
# fragment ready to append to an allow-list (empty when FACADES_DOMAIN is unset).
# Reflex (facades-news-reactor) shares this Supabase project: without its origin
# here GoTrue drops its emailRedirectTo and the confirm link falls back to the
# Site URL (Matrix) → "Matrix isn't enabled for this account".
_facades_allow_fragment() {
  [ -n "$FACADES_DOMAIN" ] || return 0
  printf ',https://matrix.%s/**,https://simmer.%s/**,https://reflex.%s/**' "$FACADES_DOMAIN" "$FACADES_DOMAIN" "$FACADES_DOMAIN"
}

# Supabase Auth redirect allow-list: EXACT production origins only. No `-*`
# preview wildcards (vercel.app names are first-come — a wildcard lets anyone
# register a matching project and receive confirm-link tokens) and no localhost
# in the shared production project; set AUTH_ALLOW_LOCALHOST=1 for a temporary
# local-dev deploy. $1 = the live Matrix production origin.
_auth_allow_list() {
  local list="$1/**,https://$VERCEL_PROJECT.vercel.app/**,https://$SIMMER_VERCEL_PROJECT.vercel.app/**$(_facades_allow_fragment)"
  [ "${AUTH_ALLOW_LOCALHOST:-0}" = "1" ] && list="$list,http://localhost:8080/**,http://localhost:8789/**,http://localhost:5173/**"
  printf '%s' "$list"
}

# PATCH the Supabase Auth uri_allow_list so confirmation / reset emails may
# redirect back to BOTH Vercel projects. Only the allow-list is touched (never
# site_url — a live Matrix deploy owns that from its PROD_URL). Belongs in setup
# because it changes only when a project is added/renamed, not per deploy.
_sync_auth_allow_list() {
  if [ -z "${SUPABASE_ACCESS_TOKEN:-}" ] || [ -z "${SUPABASE_PROJECT_REF:-}" ]; then
    warn "  SUPABASE_ACCESS_TOKEN/PROJECT_REF unset — skipping Auth allow-list sync"
    return 0
  fi
  local allow; allow=$(_auth_allow_list "https://${VERCEL_PROJECT}.vercel.app")
  if $DRY_RUN; then
    info "  [dry-run] PATCH Supabase Auth uri_allow_list (adds ${SIMMER_VERCEL_PROJECT} origins)"
    return 0
  fi
  local code
  code=$(curl -s -o /dev/null -w '%{http_code}' -X PATCH     "https://api.supabase.com/v1/projects/${SUPABASE_PROJECT_REF}/config/auth"     -H "Authorization: Bearer ${SUPABASE_ACCESS_TOKEN}"     -H "Content-Type: application/json"     -d "{\"uri_allow_list\":\"${allow}\"}")
  [ "$code" = "200" ] && ok "  allow-list synced (Matrix + Simmer origins)"     || warn "  Auth allow-list sync got HTTP $code — PATCH manually if Simmer email redirects fail"
}

stage_frontend() {
  # --clean: drop what a previous deploy left behind so nothing stale can survive
  # into the upload. $DIST_DIR is rebuilt from scratch every run regardless (just
  # below), so the only thing this adds is the Vercel build output — and
  # .vercel/OUTPUT specifically, never .vercel/, which also holds project.json
  # (the project link; deleting it unlinks the project). Mirrors stage_simmer.
  if $DO_CLEAN; then
    info "Clean build: removing previous build artifacts"
    run rm -rf "$DIST_DIR" "$ROOT_DIR/.vercel/output"
  fi

  info "Staging market UI -> $DIST_DIR"
  run rm -rf "$DIST_DIR"
  run mkdir -p "$DIST_DIR"
  run cp -r "$UI_SRC/." "$DIST_DIR/"

  # Bake the backend URL the deployed UI should call — the named tunnel's
  # permanent hostname (edge.facades.trade), from EDGELANE_API_BASE in
  # deploy/.env. This is REQUIRED: runtime URL discovery is gone, so a blank
  # value ships a UI that falls back to its own Vercel origin and 404s every
  # API call. Fail here rather than deploying something that cannot work.
  if [ -z "$EDGELANE_API_BASE" ]; then
    die "EDGELANE_API_BASE is unset — set it to the tunnel hostname (e.g. https://edge.facades.trade) in deploy/.env"
  fi
  # Public auth keys baked alongside the API base. These are browser-safe by
  # design (Supabase anon key is RLS-gated; Turnstile site key is public). The
  # secrets (SERVICE_KEY, TURNSTILE_SECRET, JWT_SECRET) stay server-side only.
  # If unset, the UI runs in dev-bypass (gates open, no login).
  # Fall back to the unprefixed backend names already in deploy/.env so we don't
  # duplicate the same Supabase URL/anon key under two variable names.
  EDGELANE_SUPABASE_URL="${EDGELANE_SUPABASE_URL:-${SUPABASE_URL:-}}"
  EDGELANE_SUPABASE_ANON_KEY="${EDGELANE_SUPABASE_ANON_KEY:-${SUPABASE_ANON_KEY:-}}"
  if [ -z "$EDGELANE_SUPABASE_URL" ] || [ -z "$EDGELANE_SUPABASE_ANON_KEY" ]; then
    warn "Supabase URL/anon key unset — deployed UI will run in dev-bypass (no login gate)"
  fi
  if [ -z "$EDGELANE_TURNSTILE_SITE_KEY" ]; then
    warn "EDGELANE_TURNSTILE_SITE_KEY unset — anonymous teaser session disabled (signed-in users unaffected)"
  fi
  _js() { [ -n "$1" ] && printf '"%s"' "$1" || printf 'null'; }
  if $DRY_RUN; then
    printf "${DIM}[dry-run]${NC} write %s (API base=%s, supabase=%s, turnstile=%s)\n" \
      "$DIST_DIR/edgelane.config.js" "${EDGELANE_API_BASE:-<unset>}" \
      "${EDGELANE_SUPABASE_URL:-<unset>}" "${EDGELANE_TURNSTILE_SITE_KEY:-<unset>}"
  else
    {
      printf 'window.__EDGELANE_API_BASE__ = %s;\n'           "$(_js "$EDGELANE_API_BASE")"
      printf 'window.__EDGELANE_SUPABASE_URL__ = %s;\n'       "$(_js "$EDGELANE_SUPABASE_URL")"
      printf 'window.__EDGELANE_SUPABASE_ANON_KEY__ = %s;\n'  "$(_js "$EDGELANE_SUPABASE_ANON_KEY")"
      printf 'window.__EDGELANE_TURNSTILE_SITE_KEY__ = %s;\n' "$(_js "$EDGELANE_TURNSTILE_SITE_KEY")"
    } > "$DIST_DIR/edgelane.config.js"
    ok "wrote dist/edgelane.config.js (API base: ${EDGELANE_API_BASE:-null}, auth: $([ -n "$EDGELANE_SUPABASE_URL" ] && echo configured || echo dev-bypass))"
  fi
}

_require_link() {  # dir  project-name  (die → point at frontend-setup)
  [ -f "$1/.vercel/project.json" ] && return 0
  $DRY_RUN && { warn "$2 not linked (ignored in dry-run) — run: make frontend-setup"; return 0; }
  die "$2 is not set up yet. Run:  make frontend-setup   (creates/links the Vercel project + Edge Config), then re-run this deploy."
}

deploy_frontend() {
  need vercel "npm i -g vercel (auth via VERCEL_TOKEN in deploy/.env, or 'vercel login')"
  # Telemetry adds end-of-run network calls that can stall the CLI on exit.
  export VERCEL_TELEMETRY_DISABLED=1
  if ! $DRY_RUN; then
    _require_vercel_auth
  else
    warn "skipping Vercel auth check (dry-run)"
  fi

  _require_link "$ROOT_DIR" "$VERCEL_PROJECT"

  stage_frontend

  # Ensure this dir is linked to a Vercel project named '$VERCEL_PROJECT',
  # creating it if it doesn't exist yet. `vercel link --yes --project NAME`
  # links to the existing project under the current scope, or creates a new one
  # with that name when none exists — so the public URL is always pinned to
  # https://$VERCEL_PROJECT.vercel.app. No-op once .vercel/project.json exists.

  info "Deploying market UI -> Vercel project '$VERCEL_PROJECT'"
  # --no-wait: the static build is ~2s and reliably reaches READY; without it the
  # CLI keeps the build log-stream open and never exits (worse when stdout isn't a
  # TTY, e.g. under `make`), forcing a manual Ctrl+C even though the deploy already
  # succeeded. The final production URL is resolved via `vercel project ls` below.
  _vc deploy --prod --yes --no-wait
  # NB: the bare $VERCEL_PROJECT.vercel.app domain may be taken by another
  # account (global namespace) — Vercel then assigns a suffixed alias
  # (e.g. edgelane-hazel.vercel.app for the old 'edgelane' name). Print the real
  # production URL instead of guessing the bare one.
  if ! $DRY_RUN; then
    # Strip ANSI colour codes from `vercel project ls` before matching the row.
    PROD_URL=$(vercel project ls 2>/dev/null \
      | sed -E 's/\x1b\[[0-9;]*m//g' \
      | awk -v p="$VERCEL_PROJECT" '$1==p {print $2}')
    PROD_URL="${PROD_URL:-https://$VERCEL_PROJECT.vercel.app}"
    ok "frontend deployed -> $PROD_URL"
    sync_supabase_site_url "$PROD_URL"
  else
    ok "frontend deployed (dry-run)"
    sync_supabase_site_url "https://$VERCEL_PROJECT.vercel.app"
  fi
}

# ----------------------------------------------------------------------------
# Simmer UI: npm build in simmer/ui, bake runtime config, deploy to Vercel
# ----------------------------------------------------------------------------
# Where the baked runtime config must land. `vercel build` emits the Build
# Output API layout, and its static assets directory is what --prebuilt uploads
# verbatim; a plain `npm run build` leaves them in build/ instead.
SIMMER_PREBUILT_STATIC="$SIMMER_UI_SRC/.vercel/output/static"

stage_simmer() {
  need npm "install Node 22 + npm"
  [ -d "$SIMMER_UI_SRC" ] || die "missing $SIMMER_UI_SRC"

  # A gitignored static/edgelane.config.js is POISON here: SvelteKit copies
  # static/ into the build output, so a developer's local dev config (API base
  # null) silently becomes the deployed config and the app then dials its own
  # Vercel origin instead of the backend — every /auth/* POST 405s. The baked
  # file below is the only one that may ship, so drop any local shadow first.
  if [ -f "$SIMMER_UI_SRC/static/edgelane.config.js" ]; then
    warn "removing local static/edgelane.config.js — it would shadow the baked deploy config"
    run rm -f "$SIMMER_UI_SRC/static/edgelane.config.js"
  fi

  # --clean: drop everything a previous build left behind, so nothing stale can
  # survive into the upload. Each path is spelled out under $SIMMER_UI_SRC rather
  # than globbed — and .vercel/OUTPUT specifically, never .vercel/, which also
  # holds project.json (the Vercel project link; deleting it unlinks the project).
  if $DO_CLEAN; then
    info "Clean build: removing previous build artifacts"
    run rm -rf "$SIMMER_UI_SRC/build" \
               "$SIMMER_UI_SRC/.vercel/output" \
               "$SIMMER_UI_SRC/.svelte-kit" \
               "$SIMMER_UI_SRC/node_modules/.vite"
  fi

  info "Building Simmer UI -> $SIMMER_UI_SRC/build"
  run bash -c "cd '$SIMMER_UI_SRC' && npm ci && npm run build"

  # Runtime config is written AFTER the npm build (never VITE_* env vars — they
  # inline at build time and would freeze a rotating tunnel URL). Same globals
  # as Matrix; EDGELANE_SIMMER_* variables override, falling back to the shared
  # ones so a single deploy/.env keeps working.
  EDGELANE_SIMMER_API_BASE="${EDGELANE_SIMMER_API_BASE:-$EDGELANE_API_BASE}"
  # Same reasoning as Matrix: no runtime pointer any more, so a blank base ships
  # a Simmer build that can't reach the backend.
  if [ -z "$EDGELANE_SIMMER_API_BASE" ]; then
    die "EDGELANE_API_BASE (or EDGELANE_SIMMER_API_BASE) is unset — set it to the tunnel hostname (e.g. https://edge.facades.trade) in deploy/.env"
  fi
  EDGELANE_SIMMER_SUPABASE_URL="${EDGELANE_SIMMER_SUPABASE_URL:-${EDGELANE_SUPABASE_URL:-${SUPABASE_URL:-}}}"
  EDGELANE_SIMMER_SUPABASE_ANON_KEY="${EDGELANE_SIMMER_SUPABASE_ANON_KEY:-${EDGELANE_SUPABASE_ANON_KEY:-${SUPABASE_ANON_KEY:-}}}"
  EDGELANE_SIMMER_TURNSTILE_SITE_KEY="${EDGELANE_SIMMER_TURNSTILE_SITE_KEY:-${EDGELANE_TURNSTILE_SITE_KEY:-}}"
  if [ -z "$EDGELANE_SIMMER_SUPABASE_URL" ] || [ -z "$EDGELANE_SIMMER_SUPABASE_ANON_KEY" ]; then
    warn "Supabase URL/anon key unset — deployed Simmer UI will run in dev-bypass (no login gate)"
  fi
  write_simmer_config "$SIMMER_UI_SRC/build"
}

# Emit edgelane.config.js into $1. Regenerated from the resolved values every
# time rather than copied from a previous output dir — `vercel build` re-runs
# the framework build and wipes build/, so there is no earlier file to trust.
# Callers must have run the resolution half of stage_simmer first.
write_simmer_config() {  # dest-dir
  local dest="$1/edgelane.config.js"
  if $DRY_RUN; then
    printf "${DIM}[dry-run]${NC} write %s (API base=%s, supabase=%s)\n" \
      "$dest" "${EDGELANE_SIMMER_API_BASE:-<unset>}" "${EDGELANE_SIMMER_SUPABASE_URL:-<unset>}"
    return 0
  fi
  [ -d "$1" ] || die "cannot write runtime config: $1 does not exist"
  local _js; _js() { [ -n "$1" ] && printf '"%s"' "$1" || printf 'null'; }
  {
    printf 'window.__EDGELANE_API_BASE__ = %s;\n'           "$(_js "$EDGELANE_SIMMER_API_BASE")"
    printf 'window.__EDGELANE_SUPABASE_URL__ = %s;\n'       "$(_js "$EDGELANE_SIMMER_SUPABASE_URL")"
    printf 'window.__EDGELANE_SUPABASE_ANON_KEY__ = %s;\n'  "$(_js "$EDGELANE_SIMMER_SUPABASE_ANON_KEY")"
    printf 'window.__EDGELANE_TURNSTILE_SITE_KEY__ = %s;\n' "$(_js "$EDGELANE_SIMMER_TURNSTILE_SITE_KEY")"
  } > "$dest"
  ok "wrote ${dest#$ROOT_DIR/} (API base: ${EDGELANE_SIMMER_API_BASE:-null}, auth: $([ -n "$EDGELANE_SIMMER_SUPABASE_URL" ] && echo configured || echo dev-bypass))"
}

# Bake the config into the prebuilt output that --prebuilt uploads verbatim.
# `vercel build` re-runs the framework build, regenerating the file from static/,
# so this has to happen AFTER that build — not before.
bake_simmer_prebuilt() {
  if ! $DRY_RUN; then
    [ -d "$SIMMER_PREBUILT_STATIC" ] \
      || die "vercel build produced no $SIMMER_PREBUILT_STATIC — cannot deploy --prebuilt"
  fi
  write_simmer_config "$SIMMER_PREBUILT_STATIC"
}

# Fail loudly if the deployed config is not the one we just baked. This is the
# check that would have caught the 405-at-signin incident immediately: the app
# had shipped with a null API base and silently fell back to its own origin.
verify_simmer_config() {  # origin
  local url="$1/edgelane.config.js" got
  $DRY_RUN && { info "  [dry-run] verify $url"; return 0; }
  got="$(curl -fsS --max-time 15 "$url" 2>/dev/null || true)"
  case "$got" in
    *"\"$EDGELANE_SIMMER_API_BASE\""*)
      ok "verified live config -> $EDGELANE_SIMMER_API_BASE" ;;
    "")
      warn "could not fetch $url — verify by hand before trusting this deploy" ;;
    *)
      warn "DEPLOYED CONFIG IS WRONG at $url"
      warn "  expected API base: $EDGELANE_SIMMER_API_BASE"
      warn "  got: $(printf '%s' "$got" | grep -m1 API_BASE || echo '<no API_BASE line>')"
      warn "  the app will fall back to its own origin and every /auth/* POST will 405" ;;
  esac
}

deploy_simmer() {
  need vercel "npm i -g vercel (auth via VERCEL_TOKEN in deploy/.env, or 'vercel login')"
  export VERCEL_TELEMETRY_DISABLED=1
  if ! $DRY_RUN; then
    _require_vercel_auth
  else
    warn "skipping Vercel auth check (dry-run)"
  fi

  # Refuse before the (slow) build if the project isn't set up. Simmer keeps its
  # OWN link under simmer/ui/.vercel; the repo-root one stays pinned to Matrix.
  _require_link "$SIMMER_UI_SRC" "$SIMMER_VERCEL_PROJECT"

  stage_simmer

  # --prebuilt, NOT a plain `vercel deploy`. A plain deploy uploads SOURCE and
  # rebuilds on Vercel's side (simmer/ui/vercel.json sets framework=sveltekit),
  # which regenerates the output from static/ and throws away the runtime config
  # stage_simmer just baked — shipping a UI with a null API base that dials its
  # own Vercel origin. Matrix never hit this only because it declares no
  # framework, so Vercel has nothing to build and ships dist/ verbatim.
  info "Building Simmer UI for --prebuilt upload"
  # --yes is REQUIRED, not politeness: `vercel build` needs the project's
  # settings pulled locally and a linked .vercel/project.json alone does not
  # satisfy it — it fails with project_settings_required. --yes runs the pull
  # automatically (equivalent to `vercel pull --yes --environment production`
  # first). The pull writes .vercel/.env.production.local, which is covered by
  # the .vercel ignore rules in both .gitignore files.
  ( cd "$SIMMER_UI_SRC" && _vc build --prod --yes )
  bake_simmer_prebuilt

  info "Deploying Simmer UI -> Vercel project '$SIMMER_VERCEL_PROJECT'"
  # --archive=tgz: the SvelteKit output is thousands of small files; archiving
  # keeps the upload under Vercel's per-deploy file limit.
  ( cd "$SIMMER_UI_SRC" && _vc deploy --prebuilt --archive=tgz --prod --yes )
  ok "Simmer UI deployed -> https://$SIMMER_VERCEL_PROJECT.vercel.app"
  verify_simmer_config "https://$SIMMER_VERCEL_PROJECT.vercel.app"
  warn "reminders: Supabase uri_allow_list picks up the Simmer origin on the next Matrix deploy (or PATCH manually); Turnstile allowed-domains is a manual dashboard step if the teaser is ever enabled"
}

# Keep the Supabase Auth redirect allow-list current with the live Matrix
# production URL, and set the Site URL (GoTrue's FALLBACK when a signup's own
# redirect is missing or not allow-listed) to the neutral portal
# https://<FACADES_DOMAIN> — never a product. This project is shared by Matrix,
# Simmer and Reflex logins; a Matrix fallback sent other products' confirm
# links to Matrix ("not enabled for this account"). Each product passes its own
# redirect; the portal is only the safety net. With FACADES_DOMAIN empty the
# Matrix URL is the fallback, as before. site_url + uri_allow_list are editable on the free tier (unlike
# the email *templates*, which need custom SMTP). Uses curl — Supabase's WAF
# 403s the Python-urllib user-agent (error 1010).
sync_supabase_site_url() {
  local origin="$1"
  # Normalize to a bare https origin (strip any trailing path).
  origin="https://$(printf '%s' "$origin" | sed -E 's#^https?://##; s#/.*$##')"
  if [ -z "${SUPABASE_ACCESS_TOKEN:-}" ] || [ -z "${SUPABASE_PROJECT_REF:-}" ]; then
    warn "SUPABASE_ACCESS_TOKEN/SUPABASE_PROJECT_REF unset — skipping Auth site_url sync (set Site URL to $origin manually)"
    return 0
  fi
  # Simmer origins ride along so magic-link/confirmation emails can redirect to
  # either app (docs/simmer_path_a_spec.md "Deployment" item 2).
  local allow; allow=$(_auth_allow_list "$origin")
  local site="$origin"
  [ -n "$FACADES_DOMAIN" ] && site="https://$FACADES_DOMAIN"
  if $DRY_RUN; then
    info "would PATCH Supabase Auth site_url=$site (dry-run)"
    return 0
  fi
  info "Syncing Supabase Auth site_url -> $site"
  local body code
  body=$(printf '{"site_url":"%s","uri_allow_list":"%s"}' "$site" "$allow")
  code=$(curl -s -o /dev/null -w '%{http_code}' -X PATCH \
    -H "Authorization: Bearer $SUPABASE_ACCESS_TOKEN" \
    -H "Content-Type: application/json" -d "$body" \
    "https://api.supabase.com/v1/projects/$SUPABASE_PROJECT_REF/config/auth")
  [ "$code" = "200" ] \
    && ok "Supabase Auth site_url + redirect allow-list synced" \
    || warn "Supabase Auth sync got HTTP $code — set Site URL to $site manually in the dashboard"
}

# ----------------------------------------------------------------------------
# DB migrations (Supabase) — idempotent push via tools/db_push.py
# ----------------------------------------------------------------------------
deploy_db() {
  need python3 "python3 is required to push migrations"
  info "DB migrations (Supabase) — idempotent push"
  if $DRY_RUN; then
    # db_push --dry-run is read-only (just lists files), safe in a dry run.
    python3 "$TOOLS_DIR/db_push.py" --dry-run || true
    return 0
  fi
  confirm "Apply Supabase migrations to the project?" || die "aborted"
  python3 "$TOOLS_DIR/db_push.py"
}

# ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------
# Delete a Vercel project's OLD deployments, keeping whatever is currently live.
# ----------------------------------------------------------------------------
# `--safe` is hard-coded and deliberately NOT exposed as a flag. Per Vercel's
# docs, `vercel remove <project-name>` without it removes "the entire Vercel
# Project ... from the current scope" — domains, env vars and all — rather than
# just its deployments. With --safe it skips "deployments with an active preview
# URL or production domain", which is exactly "keep the live one, bin the rest".
#
# Cost of running this: old production deployments are what Vercel rolls BACK to.
# Once they're gone, recovery is a fresh deploy, not a one-click promote.
vercel_clean() {
  local project="$1"
  need vercel "npm i -g vercel (auth via VERCEL_TOKEN in deploy/.env, or 'vercel login')"
  export VERCEL_TELEMETRY_DISABLED=1
  $DRY_RUN || _require_vercel_auth

  info "Deployments currently in '$project':"
  _vc list "$project" || warn "could not list deployments (continuing)"

  confirm "Delete OLD deployments of '$project', keeping the live one? (rollback targets are lost)" \
    || die "aborted"
  _vc remove "$project" --safe --yes
  ok "old deployments removed from '$project' (live deployment kept)"
}

# Main
# ----------------------------------------------------------------------------
$DRY_RUN && warn "DRY RUN — no commands will execute"

# Full deploy (both FE + BE) migrates the shared DB first — schema before the
# code that depends on it. Single-service deploys (-b / -f) stay DB-free; push
if $DO_FRONTEND_SETUP; then frontend_setup; ok "all done"; exit 0; fi

# the DB explicitly with `make db-push`. Opt out of the auto-push with --skip-db.
if $DO_BACKEND && $DO_FRONTEND && ! $SKIP_DB; then
  deploy_db
fi

if [ -n "$VERCEL_CLEAN_PROJECT" ]; then vercel_clean "$VERCEL_CLEAN_PROJECT"; ok "all done"; exit 0; fi

$DO_BACKEND  && deploy_backend
$DO_FRONTEND && deploy_frontend
$DO_SIMMER   && deploy_simmer
$DO_SIMMER_BUILD && stage_simmer

ok "all done"
