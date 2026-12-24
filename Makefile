# EdgeLane — top-level convenience targets.
#
# Run `make` (or `make help`) for the categorised target list. Section headers
# below (`# ---- Name ----`) are what the help target groups on, so keep new
# targets under a heading and give each one a `## description`.
.DEFAULT_GOAL := help

# Defaults
BACKEND      = market/backend
PY           = python3
PORT         ?= 8789
HOST         ?= 127.0.0.1
DEPLOY_SH    = ./deploy.sh
# backend deploy target: local_container | cloud
DEPLOY       ?= local_container
# extra flags passed through to the underlying script, e.g. make deploy-prod ARGS=-n
ARGS         ?=
# CLEAN=1 wipes local build artifacts before staging (build/, .vercel/output,
# .svelte-kit, Vite's cache). The build runs HERE, not on Vercel, so this — not
# Vercel's --force — is what guarantees a from-scratch frontend build.
CLEAN        ?=
CLEAN_FLAG    = $(if $(CLEAN),--clean,)
# GCP identity for Facades Pub/Sub work — SOURCED FROM edgelane_market.config
# (single source of truth), with an env override taking precedence. The ops
# scripts read the same config, so setting them here is only for `make` echo.
MARKET_CONFIG ?= edgelane_market.config
GCP_PROJECT  ?= $(shell grep -E '^GCP_PROJECT=' $(MARKET_CONFIG) 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '[:space:]')
GCP_SA_EMAIL ?= $(shell grep -E '^GCP_SA_EMAIL=' $(MARKET_CONFIG) 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '[:space:]')
export GCP_PROJECT GCP_SA_EMAIL MARKET_CONFIG
COMPOSE      = docker compose -f deploy/docker-compose.yml --env-file deploy/.env
# Dedicated buildx builder for THIS repo. The docker-container driver gives it a
# private cache pool, so `make deploy-prune` reclaims only EdgeLane's build cache
# and never touches other projects' layers on the shared `default` builder.
BUILDER      = edgelane-builder
# DuckDB store (compose-prefixed volume name) + gitignored migration tarball
DATA_VOLUME  = edgelane_edgelane-data
DATA_DUMP    = deploy/edgelane-data.tar.gz

.PHONY: help \
        setup db-setup torque-ticker torque-account invite reset-password grant-product run run-dev run-prod run-bg stop logs clean \
        diag status snapshot accuracy \
        test test-e2e test-all \
        webhook-debug webhook-post ext-version ext-policy \
        ui \
        frontend-setup deploy-be deploy-market_matrix deploy-prod deploy-dry \
        deploy-down deploy-be-down deploy-be-restart deploy-prune deploy-builder \
        db-push db-push-dry torque-test-signal torque-test-cancel \
        deploy-data-dump deploy-data-restore \
        doctor vercel-setup check-tunnel vercel-clean \
        simmer-ui-install simmer-ui-dev simmer-ui-build simmer-ui-check \
        simmer-ui-test deploy-simmer simmer-postiz-integrate simmer-fire-event gcloud-setup \
        bump-version \
        levels-show levels-import levels-replay levels-scorecard \
        deploy-levels levels-restart levels-down levels-logs levels-status levels-run-local \
        deploy-simmer-engine simmer-engine-restart simmer-engine-start simmer-engine-rollback simmer-engine-logs simmer-engine-status

help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "} \
	     /^# ----/ {sec = substr($$0, 8); sub(/ -+$$/, "", sec); pending = 1} \
	     /^[a-zA-Z0-9_-]+:.*## / {if (pending) {printf "\n\033[1m%s\033[0m\n", sec; pending = 0} \
	       desc = $$2; gsub(/[A-Za-z][A-Za-z0-9_]*=("[^"]*"|[^ ,)]+)/, "\033[38;5;208m&\033[0m", desc); \
	       printf "  \033[94m%-22s\033[0m %s\n", $$1, desc}' $(MAKEFILE_LIST)
	@printf "\n\033[1mOverrides\033[0m\n"
	@printf "  \033[38;5;208m%-14s\033[0m %s\n" "PORT=8788"    "backend port (default $(PORT))"
	@printf "  \033[38;5;208m%-14s\033[0m %s\n" "HOST=0.0.0.0" "backend bind address (default $(HOST))"
	@printf "  \033[38;5;208m%-14s\033[0m %s\n" "DEPLOY=cloud" "backend deploy target (default $(DEPLOY))"
	@printf "  \033[38;5;208m%-14s\033[0m %s\n" "ARGS=-n"      "extra flags passed through to the underlying script"
	@printf "  \033[38;5;208m%-14s\033[0m %s\n" "CLEAN=1"      "wipe local build artifacts before staging the frontend"
	@printf "\n  e.g. \033[94mmake run\033[0m \033[38;5;208mPORT=8788\033[0m   |   \033[94mmake deploy-prod\033[0m \033[38;5;208mARGS=-n\033[0m\n\n"

# ---- Backend — setup ----

setup: ## Idempotent: venv + pip (only if missing) + gcloud/GCP readiness check
	@$(MAKE) -C $(BACKEND) setup
	@bash ops/gcloud_bootstrap.sh || echo "!! gcloud/GCP not ready — Simmer↔postiz stays dark until fixed (non-fatal for local dev)"

gcloud-setup: ## Just the gcloud/GCP readiness check (install + auth account + project + roles)
	@bash ops/gcloud_bootstrap.sh

# All database setup and updates in one step: applies every
# supabase/migrations/*.sql in order (schemas, plus seeds such as Torque's
# torque_tickers_setup). Idempotent — safe to re-run any time; seeds never
# overwrite rows already edited in the table. ARGS=--dry-run lists only.
db-setup: ## All DB setup + updates: apply every Supabase migration, incl. seeds (idempotent; ARGS=--dry-run)
	@$(PY) tools/db_push.py $(ARGS)

clean: ## Clear __pycache__ under the backend
	@$(MAKE) -C $(BACKEND) clean

# ---- Backend — run ----

run: ## Boot uvicorn on PORT=8789 using whatever DEVMODE is currently set
	@$(MAKE) -C $(BACKEND) run PORT=$(PORT) HOST=$(HOST)

run-dev: ## Flip DEVMODE true, then boot (sandbox Tradier, polls anytime)
	@$(MAKE) -C $(BACKEND) run-dev PORT=$(PORT) HOST=$(HOST)

run-prod: ## Flip DEVMODE false, then boot (production Tradier, market hours)
	@$(MAKE) -C $(BACKEND) run-prod PORT=$(PORT) HOST=$(HOST)

run-bg: ## Run in the background, logging to /tmp/edgelane-market.log
	@$(MAKE) -C $(BACKEND) run-bg PORT=$(PORT) HOST=$(HOST)

stop: ## Kill any uvicorn listening on PORT=8789
	@$(MAKE) -C $(BACKEND) stop PORT=$(PORT)

logs: ## Tail the background log
	@$(MAKE) -C $(BACKEND) logs

# ---- Backend — inspect (server must be running) ----

diag: ## /diag/tradier — auth + latency check
	@$(MAKE) -C $(BACKEND) diag PORT=$(PORT) HOST=$(HOST)

status: ## /status — service health + poller state
	@$(MAKE) -C $(BACKEND) status PORT=$(PORT) HOST=$(HOST)

snapshot: ## /snapshot/SPX — latest engine output
	@$(MAKE) -C $(BACKEND) snapshot PORT=$(PORT) HOST=$(HOST)

accuracy: ## /accuracy/SPX — rolling win rate
	@$(MAKE) -C $(BACKEND) accuracy PORT=$(PORT) HOST=$(HOST)

# ---- Extension / Webhook (server must be running) ----

webhook-debug: ## /webhook/debug — latest payload + history
	@$(MAKE) -C $(BACKEND) webhook-debug PORT=$(PORT) HOST=$(HOST)

webhook-post: ## POST a synthetic GEX payload to the webhook
	@$(MAKE) -C $(BACKEND) webhook-post PORT=$(PORT) HOST=$(HOST)

ext-version: ## /extension/version — policy version
	@$(MAKE) -C $(BACKEND) ext-version PORT=$(PORT) HOST=$(HOST)

ext-policy: ## /extension/policy.json — hot-reload config
	@$(MAKE) -C $(BACKEND) ext-policy PORT=$(PORT) HOST=$(HOST)

# ---- Tests ----

test: ## Parity tests — Python math layer must match the JSX engine
	@$(MAKE) -C $(BACKEND) test

test-e2e: ## Extension webhook end-to-end tests
	@$(MAKE) -C $(BACKEND) test-e2e

test-all: ## Parity + e2e together
	@$(MAKE) -C $(BACKEND) test-all

# ---- UI ----

ui: ## Open market/ui/index.html in a browser
	@$(MAKE) -C $(BACKEND) ui

# ---- Deploy ----
# Frontend (market UI) → Vercel; backend (FastAPI + Torque) → Docker container
# behind a Cloudflare tunnel. See deploy.sh + deploy/ for config.

frontend-setup: ## One-time: create/link the Matrix + Simmer Vercel projects + Edge Config
	@$(DEPLOY_SH) --frontend-setup $(ARGS)

bump-version: ## Bump the DB-held app version shown in the UI footer (ARGS=minor|major)
	@python3 tools/bump_version.py $(ARGS)

deploy-be: deploy-builder ## Backend → Docker container + tunnel (DEPLOY=local_container)
	@BUILDX_BUILDER=$(BUILDER) $(DEPLOY_SH) -b --target $(DEPLOY) $(ARGS) \
		&& { python3 tools/bump_version.py || echo "version bump skipped"; }

deploy-market_matrix: ## Matrix UI (market/ui, the original EdgeLane "market" frontend) → Vercel (CLEAN=1 to wipe first)
	@$(DEPLOY_SH) -f $(CLEAN_FLAG) $(ARGS)

deploy-prod: deploy-builder ## Backend + frontend together (pushes Supabase migrations first; CLEAN=1 to wipe first)
	@BUILDX_BUILDER=$(BUILDER) $(DEPLOY_SH) --target $(DEPLOY) $(CLEAN_FLAG) $(ARGS) \
		&& { python3 tools/bump_version.py || echo "version bump skipped"; }

deploy-dry: ## Dry-run the full deploy (prints commands, runs nothing)
	@$(DEPLOY_SH) --target $(DEPLOY) -n $(ARGS)

# Bin a Vercel project's old deployments, keeping whatever is live. Always runs
# with --safe (see deploy.sh vercel_clean) so it can never delete the project
# itself. NOTE: this destroys your rollback targets — Vercel's built-in
# Deployment Retention setting does the same job on a schedule with no footgun.
vercel-clean: ## Delete a Vercel project's old deployments (PROJECT=edgelane-simmer)
	@test -n "$(PROJECT)" || { \
		echo "usage: make vercel-clean PROJECT=<name>"; \
		echo "  e.g. make vercel-clean PROJECT=edgelane-matrix"; \
		echo "       make vercel-clean PROJECT=edgelane-simmer"; \
		exit 1; }
	@$(DEPLOY_SH) --vercel-clean $(PROJECT) $(ARGS)

# Teardown the whole stack (backend + cloudflared + level engine + network). The
# named edgelane-data volume (DuckDB) is KEPT; add ARGS=-v to also drop it.
# `--profile levels` is load-bearing: plain `compose down` only removes services
# of ACTIVE profiles, so it would leave facades-levels-engine running (and then
# fail to remove the network it is still attached to).
deploy-down: ## Stop + remove the WHOLE stack incl. the level engine, keeping the DB volume (ARGS=-v drops it)
	@$(COMPOSE) --profile levels --profile simmer down $(ARGS)

# Simmer as its own container (compose service facades-simmer-engine, profile
# `simmer`; docs/simmer_path_a_spec.md §12.5). The cutover is one command:
#   1. set EDGELANE_BACKEND_ROLE=core in deploy/.env   (refused without it)
#   2. make deploy-simmer-engine     build → stop backend → copy the DuckDB file
#                                    once → start backend (core) + the engine
# It also routes edge.facades.trade/simmer/* to the engine (Cloudflare tunnel rule).
# Run it outside market hours. Updates later: `make deploy-be` rebuilds both
# containers; `make deploy-be-restart` / `make simmer-engine-restart` one each.
# Roll back: remove the line from deploy/.env, then `make simmer-engine-rollback`
# (tunnel rule off, Simmer's rows copied back, backend runs everything again).
SMR_COMPOSE = $(COMPOSE) --profile simmer

deploy-simmer-engine: deploy-builder ## Cut Simmer over to its own container (needs EDGELANE_BACKEND_ROLE=core in deploy/.env)
	@bash ops/simmer_engine_cutover.sh "$(BUILDER)"

simmer-engine-restart: deploy-builder ## Rebuild + recreate ONLY the Simmer engine, latest code (backend untouched)
	@docker ps -q -f name=^facades-simmer-engine$$ | grep -q . || { echo "facades-simmer-engine is not running — cut over first: make deploy-simmer-engine"; exit 1; }
	@BUILDX_BUILDER=$(BUILDER) $(SMR_COMPOSE) build facades-simmer-engine
	@$(SMR_COMPOSE) run --rm --no-deps -T facades-simmer-engine python tools/simmer_engine_db.py lease-check \
		|| { echo "aborted: a Simmer migration (0054 or 0062, named above) is not in Supabase — make db-push first"; exit 1; }
	@$(SMR_COMPOSE) up -d --no-deps --no-build --force-recreate facades-simmer-engine \
		&& { python3 tools/bump_version.py || echo "version bump skipped"; }

simmer-engine-start: ## Start the Simmer engine again after it stopped (split already in place; no rebuild, no data copy)
	@. ops/simmer_lib.sh; [ "$$(backend_role deploy/.env)" = core ] || { echo "not split (EDGELANE_BACKEND_ROLE is not core in deploy/.env) — cut over with make deploy-simmer-engine"; exit 1; }
	@$(SMR_COMPOSE) up -d --no-deps --no-build facades-simmer-engine

simmer-engine-rollback: ## Undo the split: tunnel rule off, Simmer data copied back, backend runs everything (remove EDGELANE_BACKEND_ROLE from deploy/.env first)
	@bash ops/simmer_engine_rollback.sh

simmer-engine-logs: ## Follow the Simmer engine logs [N=200]
	@$(SMR_COMPOSE) logs -f --tail $(or $(N),200) facades-simmer-engine

simmer-engine-status: ## Simmer engine container state + /healthz
	@$(SMR_COMPOSE) ps facades-simmer-engine
	@p=$$($(SMR_COMPOSE) port facades-simmer-engine 8789 2>/dev/null); \
	 [ -n "$$p" ] && curl -sf "http://$$p/healthz" && echo || echo "healthz: not reachable"

# Remove ONLY the backend container; leaves cloudflared (and the tunnel) running.
deploy-be-down: ## Remove ONLY the backend (cloudflared keeps running)
	@$(COMPOSE) rm -sf edgelane-backend

# Rebuild + recreate ONLY the backend (latest code), without touching cloudflared.
deploy-be-restart: deploy-builder ## Rebuild + recreate ONLY the backend, latest code
	@bash ops/simmer_role_guard.sh deploy/.env
	@BUILDX_BUILDER=$(BUILDER) $(COMPOSE) build edgelane-backend
	@$(COMPOSE) run --rm --no-deps -T edgelane-backend python tools/simmer_engine_db.py lease-check \
		|| { echo "aborted: a Simmer migration (0054 or 0062, named above) is not in Supabase — make db-push first"; exit 1; }
	@$(COMPOSE) up -d --no-deps --no-build edgelane-backend \
		&& { python3 tools/bump_version.py || echo "version bump skipped"; }

# Ensure the dedicated buildx builder exists AND boots (self-healing). Prereq of
# every backend build target, so you never run it by hand. On Docker Desktop/WSL2
# the builder's backing container gets a stale Docker-Desktop bind-mount across a
# reboot and won't boot (`Exited 127`); a plain `inspect` still succeeds, so we
# must actively `--bootstrap` and, if that fails, rm + recreate a fresh one.
# Removing it entirely (undo isolation): docker buildx rm $(BUILDER)
deploy-builder: ## Create the dedicated buildx builder if missing (auto-run by deploy targets)
	@docker buildx inspect --bootstrap $(BUILDER) >/dev/null 2>&1 || { \
		docker buildx rm $(BUILDER) >/dev/null 2>&1 || true; \
		docker buildx create --name $(BUILDER) --driver docker-container --bootstrap >/dev/null; \
	}

# Reclaim disk. Two pools: (1) dangling (untagged) images left by rebuilds, and
# (2) THIS repo's BuildKit cache — scoped to the $(BUILDER) instance, so other
# projects' cache on the shared `default` builder is untouched. ARGS=-a prunes
# all unused images (more aggressive); it does not affect the builder-cache sweep.
deploy-prune: ## Reclaim dangling images + this repo's build cache (ARGS=-a for all unused)
	@docker image prune -f $(ARGS)
	@if docker buildx inspect $(BUILDER) >/dev/null 2>&1; then \
		docker buildx prune --builder $(BUILDER) -f; \
	else \
		echo "  (skip builder-cache prune — $(BUILDER) not on this Docker)"; \
	fi

# ---- Data & schema ----

# Supabase schema — idempotent push of supabase/migrations/*.sql.
db-push: ## Apply Supabase migrations (idempotent)
	@$(PY) tools/db_push.py $(ARGS)

db-push-dry: ## List the migrations that would be applied
	@$(PY) tools/db_push.py --dry-run

# Bare run = dry run (never deletes). ENGINE=legacy|levels|simmer deletes;
# DAYS=N keeps the last N days, SKIP=t1,t2 leaves tables alone, DRY=1 previews.
# ENGINE=legacy with no DAYS needs ALL=1 (it deletes the whole legacy history).
db-prune: ## Prune DuckDB / Supabase per engine + Supabase usage (bare = dry run; ENGINE= DAYS= SKIP= DRY=1 ALL=1)
	@$(PY) tools/db_prune.py $(if $(ENGINE),--engine $(ENGINE)) $(if $(DAYS),--days $(DAYS)) $(if $(SKIP),--skip "$(SKIP)") $(if $(DRY),--dry) $(if $(ALL),--all)

# Auth emails sent by hand (Matrix / Simmer / Reflex share one Supabase project).
# Always with the product's redirect — without one the email lands on the portal
# (facades.trade), which throws the link away. Invite also grants the product's
# tool (market / simmer; Reflex has no tool gate). ARGS=-n previews only.
invite: ## Invite a user with the product's redirect + grant it: EMAIL=… PRODUCT=matrix|simmer|reflex
	@test -n "$(EMAIL)" -a -n "$(PRODUCT)" || { echo "usage: make invite EMAIL=jane@example.com PRODUCT=matrix|simmer|reflex"; exit 2; }
	@$(PY) tools/auth_email.py invite "$(EMAIL)" "$(PRODUCT)" $(ARGS)

reset-password: ## Send a password reset with the product's redirect: EMAIL=… PRODUCT=matrix|simmer|reflex
	@test -n "$(EMAIL)" -a -n "$(PRODUCT)" || { echo "usage: make reset-password EMAIL=jane@example.com PRODUCT=matrix|simmer|reflex"; exit 2; }
	@$(PY) tools/auth_email.py reset "$(EMAIL)" "$(PRODUCT)" $(ARGS)

grant-product: ## Grant an existing user a product's tool: EMAIL=… PRODUCT=matrix|simmer|reflex
	@test -n "$(EMAIL)" -a -n "$(PRODUCT)" || { echo "usage: make grant-product EMAIL=jane@example.com PRODUCT=matrix|simmer|reflex"; exit 2; }
	@$(PY) tools/auth_email.py grant "$(EMAIL)" "$(PRODUCT)" $(ARGS)

# Torque per-ticker setup (public.torque_tickers_setup): show or edit any column
# of a row — stop/TP overrides, ticks, offsets, enable/disable, add a ticker.
#   make torque-ticker                                   all tickers
#   make torque-ticker T=QQQ                             every column of QQQ
#   make torque-ticker T=QQQ SET="stop_loss_default=50 close_target_default=40"
#   make torque-ticker T=QQQ SET="stop_loss_default=null"        (back to default)
#   make torque-ticker T=XLE SET="reflex=off"           (refuse Reflex entries on XLE)
#   make torque-ticker T=NVDA CREATE=1 SET="tick=0.05 yahoo_symbol=NVDA sort_order=110"
#   ARGS=-n previews the SQL, ARGS=-y skips the confirmation. JSON: no spaces.
# Per-account Torque settings (torque_account_settings) — today the Reflex max $
# per trade. make torque-account (all accounts + effective cap) |
# make torque-account ACCOUNT=live:XXXX SET="reflex_max=400"  (or =null → global)
torque-account: export TORQUE_SET := $(SET)
torque-account: ## Per-account settings: [ACCOUNT=live:…] [SET="reflex_max=400 qty_strong=2 qty_normal=1 strong_min_conf=0.7 reflex_sl=40 reflex_tp=35 (or =null)"] [ARGS=-y|-n]
	@$(PY) tools/torque_ticker.py account $(ACCOUNT) $(ARGS)

torque-ticker: export TORQUE_SET := $(SET)
torque-ticker: ## Show/edit a torque_tickers_setup row: [T=QQQ] [SET="col=val …"] [CREATE=1] [ARGS=-y|-n]
	@if [ -z "$(SET)" ]; then $(PY) tools/torque_ticker.py show $(T); \
	else [ -n "$(T)" ] || { echo "T=<ticker> is required with SET"; exit 2; }; \
	  $(PY) tools/torque_ticker.py set $(T) $(if $(CREATE),--create) $(ARGS); fi

# Fires a genuinely signed POST /webhook/news_signal — real auth, real
# idempotency/rate-cap/market-hours gates, real fan-out to whoever is
# currently entitled to Reflex ("news-reactor") in Supabase, through THAT account's own
# broker connection. BASE_URL is REQUIRED (no default): anything but a local
# dev port can place real orders — edge.facades.trade is production, and
# 127.0.0.1:8789 is the production container's published port on this host.
# Those need CONFIRM_PROD=1. Use a local `make run-dev PORT=8790` for testing.
define _signal_target_guard
	@test -n "$(BASE_URL)" || { echo "BASE_URL is required, e.g. BASE_URL=http://127.0.0.1:8790 (a local make run-dev PORT=8790)"; exit 1; }
	@case "$(BASE_URL)" in \
	  http://127.0.0.1:8789|http://127.0.0.1:8789/*|http://localhost:8789|http://localhost:8789/*) prod=1 ;; \
	  http://127.0.0.1:*|http://localhost:*) prod=0 ;; \
	  *) prod=1 ;; \
	esac; \
	if [ "$$prod" = 1 ] && [ "$(CONFIRM_PROD)" != "1" ]; then \
	  echo "refusing: $(BASE_URL) can place REAL orders on every entitled account."; \
	  echo "re-run with CONFIRM_PROD=1 if that is really intended."; exit 1; \
	fi
endef

torque-test-signal: ## Fire a signed test Reflex event (BASE_URL= required, SYMBOL=NDX, DIRECTION=bullish|bearish; prod needs CONFIRM_PROD=1)
	$(_signal_target_guard)
	@$(PY) tools/send_test_signal.py --base-url "$(BASE_URL)" \
		--symbol "$(or $(SYMBOL),NDX)" --direction "$(or $(DIRECTION),bullish)" $(ARGS)

torque-test-cancel: ## Cancel a prior test signal (CANCEL=<source_event_id>, BASE_URL= required; prod needs CONFIRM_PROD=1)
	@test -n "$(CANCEL)" || { echo "usage: make torque-test-cancel CANCEL=<source_event_id> BASE_URL=..."; exit 1; }
	$(_signal_target_guard)
	@$(PY) tools/send_test_signal.py --base-url "$(BASE_URL)" \
		--cancel "$(CANCEL)" $(ARGS)

# Machine migration — DuckDB volume in/out. Dump tars the volume into
# $(DATA_DUMP) (gitignored); copy that file to the new host and run restore
# there BEFORE `make deploy-be` so the fresh stack picks up the history.
deploy-data-dump: ## Tar the DuckDB volume → deploy/edgelane-data.tar.gz (migration)
	@docker run --rm -v $(DATA_VOLUME):/data:ro -v "$(CURDIR)/deploy":/backup \
		alpine tar czf /backup/$(notdir $(DATA_DUMP)) -C /data .
	@echo ">>> wrote $(DATA_DUMP) ($$(du -h $(DATA_DUMP) | cut -f1))"

deploy-data-restore: ## Restore that tarball into the volume on a new host
	@test -f $(DATA_DUMP) || { echo "missing $(DATA_DUMP) — copy it here first"; exit 1; }
	@docker volume create $(DATA_VOLUME) >/dev/null
	@docker run --rm -v $(DATA_VOLUME):/data -v "$(CURDIR)/deploy":/backup \
		alpine sh -c "rm -rf /data/* && tar xzf /backup/$(notdir $(DATA_DUMP)) -C /data"
	@echo ">>> restored $(DATA_VOLUME) from $(DATA_DUMP)"

# ---- Level Engine ----
# Levels for the level engine (docs/matrix_spec.md (Level Engine) §10) — backup / automation
# path to the admin page. The CLI talks to the admin listener over HTTP
# (127.0.0.1:8790, override with LEVEL_ADMIN_URL), so it needs no DB
# credentials. Uses the backend venv's python when it exists, else $(PY).
#   make levels-show                           today's levels
#   make levels-show DATE=2026-11-20           a past day (read-only)
#   make levels-import FILE=levels.csv         CSV (symbol,price,name,kind,condition_text)
#                                              or bulk text ("SPY 595.20 PM high [support]")
#   make levels-import FILE=levels.txt DRY=1   validate only, insert nothing
#   make levels-import FILE=levels.txt FORCE=1 also import lines > ±TYPO_CHECK_PCT from the last trade
#
# Container (compose service facades-levels-engine, profile `levels`). Every
# call passes --profile levels; the plain deploy targets never start it.
#   make deploy-levels            preflight → build + (re)create ONLY the engine
#   make levels-restart           restart it, no rebuild (e.g. after a config edit)
#   make levels-down              stop + remove ONLY the engine (backend + tunnel stay)
#   make levels-logs [N=500]      follow its logs
#   make levels-status            container state + both /healthz + feed/runner status
#   make levels-run-local         run on the host (CONFIG=…, MEMORY=1 for no DB)
LVL_PY = $(if $(wildcard $(BACKEND)/.venv/bin/python),.venv/bin/python,$(PY))
LVL_COMPOSE = $(COMPOSE) --profile levels
LVL_CONFIG  = $(BACKEND)/level_engine/facades_levels_engine.config
LVL_ADMIN   = http://127.0.0.1:$(or $(LEVEL_ADMIN_PORT),8790)

levels-show: ## Show a day's levels via the admin API: [DATE=YYYY-MM-DD]
	@cd $(BACKEND) && $(LVL_PY) -m level_engine.levels_cli show $(if $(DATE),--date $(DATE))

levels-import: ## Import levels from a CSV / bulk-text file: FILE=levels.csv [DATE=YYYY-MM-DD] [DRY=1] [FORCE=1]
	@test -n "$(FILE)" || { echo "usage: make levels-import FILE=levels.csv [DATE=YYYY-MM-DD] [DRY=1] [FORCE=1]"; exit 2; }
	@cd $(BACKEND) && $(LVL_PY) -m level_engine.levels_cli import "$(abspath $(FILE))" $(if $(DATE),--date $(DATE)) $(if $(DRY),--dry-run) $(if $(FORCE),--force)

levels-scorecard: ## Grade the last N recorded days on today's code (offline; writes nothing): [DAYS=10] [CONFIG=…] [CHECK=1]
	@cd $(BACKEND) && $(LVL_PY) -m level_engine.scorecard --days $(or $(DAYS),10) $(if $(CONFIG),--config "$(abspath $(CONFIG))") $(if $(CHECK),--check)

levels-replay: ## Replay a recorded day through the level engine: DATE=YYYY-MM-DD [CONFIG=…] [CONFIG_B=…]
	@test -n "$(DATE)" || { echo "usage: make levels-replay DATE=YYYY-MM-DD [CONFIG=path] [CONFIG_B=path]"; exit 2; }
	@cd $(BACKEND) && $(LVL_PY) -m level_engine.replay --date $(DATE) $(if $(CONFIG),--config "$(abspath $(CONFIG))") $(if $(CONFIG_B),--config-b "$(abspath $(CONFIG_B))")

# Builds the shared image tag (EDGELANE_IMAGE, default edgelane-backend:latest) from
# current code; the running backend keeps its old container until recreated.
deploy-levels: deploy-builder ## Preflight, then build + (re)create ONLY the level engine container
	@ops/levels_preflight.sh $(LVL_CONFIG) $(MARKET_CONFIG)
	@BUILDX_BUILDER=$(BUILDER) $(LVL_COMPOSE) up -d --no-deps --build facades-levels-engine

levels-restart: ## Restart the level engine container (no rebuild; picks up config edits)
	@$(LVL_COMPOSE) restart facades-levels-engine

levels-down: ## Stop + remove ONLY the level engine (backend + cloudflared keep running)
	@$(LVL_COMPOSE) rm -sf facades-levels-engine

levels-logs: ## Follow the level engine logs: [N=200]
	@$(LVL_COMPOSE) logs -f --tail=$(or $(N),200) facades-levels-engine

levels-status: ## Level engine container state, admin + read /healthz, feed/runner status (read-only)
	@$(LVL_COMPOSE) ps facades-levels-engine
	@echo "admin /healthz ($(LVL_ADMIN)): $$(curl -sf -m 3 $(LVL_ADMIN)/healthz || echo DOWN)"
	@echo "read  /healthz (in-container :8791): $$(docker exec facades-levels-engine curl -sf -m 3 http://localhost:8791/healthz 2>/dev/null || echo DOWN)"
	@docker exec facades-levels-engine curl -sf -m 3 http://localhost:8791/levels/decision/$(or $(SYMBOL),SPX) 2>/dev/null \
		| $(PY) -c 'import json,sys; [print(f"  {k:<16} {v}") for k,v in json.load(sys.stdin)["status"].items()]' 2>/dev/null \
		|| echo "runner status: n/a (engine not running / read API down)"

levels-run-local: ## Run the level engine on the host (dev): [CONFIG=path] [MEMORY=1 = no DB]
	@cd $(BACKEND) && LEVEL_ENGINE_CONFIG="$(if $(CONFIG),$(abspath $(CONFIG)),level_engine/facades_levels_engine.config)" \
		$(if $(MEMORY),LEVEL_ENGINE_MEMORY_STORE=1) $(LVL_PY) -m level_engine.main

# ---- Diagnostics ----

# Preflight: list ONLY the missing build/deploy prerequisites (run on a new machine).
doctor: ## List missing build/deploy prerequisites (run on a new machine)
	@./tools/doctor.sh

# One-shot: install the Vercel CLI on Ubuntu/Debian (+ Node if needed) and log in.
vercel-setup: ## Install the Vercel CLI on Ubuntu (+ Node) and log in
	@./tools/install_vercel.sh

# Health: probe the prod backend the way the deployed frontend does
# (Supabase api_base pointer -> tunnel /status -> CORS -> /session/anon).
check-tunnel: ## Verify the prod backend end-to-end (tunnel + CORS + auth)
	@./tools/check_tunnel.sh $(ARGS)

# ---- Simmer ----
# Simmer UI (simmer/ui — SvelteKit 5 SPA) + its Vercel deploy. Backend routes
# (/simmer/*) ship inside the existing market image. See docs/simmer_path_a_spec.md.
#
# Config, same rule as Matrix: nothing here reads deploy/.env directly. Every
# target that produces a *shippable* build shells out to deploy.sh, which owns
# the one implementation of "bake window.__EDGELANE_*__ from deploy/.env" —
# so a `make simmer-ui-build` artifact points at the same backend
# (EDGELANE_API_BASE → edge.facades.trade) a real deploy would. Only the Vite
# dev server is unbaked, and that is deliberate: no baked base means
# api.ts falls through to http://127.0.0.1:8789, which is what
# `make run-dev` is serving. Point dev at another backend with ?api=… .

SIMMER_UI = simmer/ui

simmer-ui-install: ## Install Simmer UI deps (npm ci, simmer/ui)
	@cd $(SIMMER_UI) && npm ci

simmer-ui-dev: ## Vite dev server on :5173, unbaked → local backend on :8789
	@cd $(SIMMER_UI) && npm run dev

simmer-ui-build: ## Production build + config baked from deploy/.env (CLEAN=1 to wipe first)
	@$(DEPLOY_SH) --simmer-build $(CLEAN_FLAG) $(ARGS)

simmer-ui-check: ## svelte-check — Svelte 5 runes + TS, must be 0 errors
	@cd $(SIMMER_UI) && npm run check

simmer-ui-test: ## Vitest unit tests (api pointer resolution, fmt)
	@cd $(SIMMER_UI) && npm test

deploy-simmer: ## Simmer UI → Vercel project edgelane-simmer (CLEAN=1 to wipe first)
	@$(DEPLOY_SH) -s $(CLEAN_FLAG) $(ARGS) \
		&& { python3 tools/bump_version.py || echo "version bump skipped"; }

simmer-postiz-integrate: ## Provision the Simmer→postiz Pub/Sub topic/IAM/secret (idempotent; DRY=1 to print)
	@bash ops/simmer/edgelane_provision.sh

matrix-postiz-integrate: ## Provision the Matrix→postiz Pub/Sub topic/IAM/secret (idempotent; DRY=1 to print)
	@bash ops/matrix/edgelane_provision.sh

simmer-fire-event: ## Fire a test Simmer alert end-to-end in the running container (STATE=READY|WATCH)
	@docker exec $(shell . ops/simmer_lib.sh; simmer_container deploy/.env) python /srv/tools/simmer_fire_event.py \
		--state $(shell echo "$(or $(STATE),READY)" | tr '[:upper:]' '[:lower:]') $(ARGS)
