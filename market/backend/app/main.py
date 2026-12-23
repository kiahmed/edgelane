"""EdgeLane MARKET backend — FastAPI entry point.

Wires together config, database, Tradier client, poller, and HTTP routes.
Designed to run as a single Uvicorn process.

Run locally:
    cd market/backend
    python -m uvicorn app.main:app --host 127.0.0.1 --port 8788 --reload

When TRADIER_TOKEN (and sandbox token) are empty in the config, the service
boots with a MockTradierClient that serves a deterministic synthetic chain,
so the full UI works end-to-end without credentials. In mock mode the poller
also polls when the market is closed (so devs see output any time).
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import get_settings
from .db import Database
from .poller import poll_loop, state as poller_state
from .evaluator import evaluator_loop, rehydrate_regime as evaluator_rehydrate_regime
from .simmer_watcher import simmer_loop
from .tradier_client import TradierClient
from .mock_tradier import MockTradierClient
from . import torque_config as tcfg
from . import simmer_config as scfg
from . import supabase_admin
from . import role as _role

# What this process runs: all (default) | core | simmer — see app/role.py.
ROLE = _role.current()


# Module-level handles exposed for routes (avoid import cycles).
_db: Database | None = None
_tradier_account_id: str = ""
_tradier_client = None

log = logging.getLogger("edgelane.market")
# Verbosity from LOG_LEVEL (default quiet: transactions + warnings/errors only).
from .logsetup import configure_logging, txn  # noqa: E402
_LOG_LEVEL = configure_logging(get_settings().log_level)


def _settings_view(settings, should_poll_when_closed: bool, tradier_mode: str):
    """Duck-typed view of `settings` for the poller (Pydantic Settings is
    frozen, so we copy fields into a SimpleNamespace)."""
    return SimpleNamespace(
        symbols=list(settings.symbols),
        poll_interval_sec=int(settings.poll_interval_sec),
        market_hours_tz=settings.market_hours_tz,
        market_open=settings.market_open,
        market_close=settings.market_close,
        width_preferences=list(settings.width_preferences),
        force_poll_when_closed=bool(should_poll_when_closed),
        should_poll_when_closed=bool(should_poll_when_closed),
        tradier_env=settings.tradier_env,
        tradier_mode=tradier_mode,
        # Level Engine feed (docs/matrix_spec.md (Level Engine) §3.2): poller caches the chain
        # + SPY quote only when on. The token is NOT copied here — the feed route
        # reads it from get_settings() directly.
        level_feed_enabled=bool(settings.level_feed_enabled),
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    log.info("EdgeLane MARKET starting up  role=%s", ROLE)
    txn("backend starting", log_level=_LOG_LEVEL, devmode=settings.devmode, role=ROLE)
    core, simmer_on = _role.runs_core(ROLE), _role.runs_simmer(ROLE)
    if ROLE == "simmer":
        # Path B's market-direction reading gets Matrix's SPX bias from the
        # Levels Engine (HTTP) in levels mode, but from the poller's memory in
        # engine mode — and this container runs no poller. Refuse rather than
        # silently lose that input.
        from . import level_view as _lv
        if not _lv.levels_mode(settings):
            raise RuntimeError("EDGELANE_ROLE=simmer needs MATRIX_DECISION_SOURCE=levels "
                               "(engine mode keeps Matrix's bias in the core process)")
    poll_task = eval_task = simmer_task = path_a_task = None
    ticker_setup_task = simmer_setup_task = guardian_task = quotes_task = feed_task = None
    log.info("  symbols=%s  poll=%ss  env=%s",
             settings.symbols, settings.poll_interval_sec, settings.tradier_env)
    log.info("  db=%s", settings.db_path_expanded)

    db = Database(settings.db_path_expanded)
    db.connect()
    app.state.db = db
    app.state.settings = settings
    global _db
    _db = db

    mode = settings.tradier_mode
    should_poll_closed = settings.should_poll_when_market_closed
    if settings.active_tradier_token:
        log.info("  tradier=%s  base=%s", mode.upper(), settings.tradier_base_url)
        client = TradierClient(settings.tradier_base_url, settings.active_tradier_token)
        app.state.using_mock = False
    else:
        log.warning("  tradier=%s  (no TRADIER_TOKEN — serving synthetic chain)", mode.upper())
        client = MockTradierClient()
        app.state.using_mock = True
    runtime_settings = _settings_view(settings, should_poll_closed, mode)
    app.state.tradier = client
    app.state.runtime_settings = runtime_settings
    global _tradier_client
    _tradier_client = client

    # Resolve Tradier account_id. Priority:
    #   1. config-provided value for the current env
    #   2. else, in live mode, fetch from /v1/user/profile and cache
    #   3. mock mode → leave blank
    global _tradier_account_id
    _tradier_account_id = settings.active_account_id
    if not _tradier_account_id and not app.state.using_mock:
        try:
            resolved = await client.resolve_account_id()
            if resolved:
                _tradier_account_id = resolved
                log.info("  tradier_account_id=%s  (auto-resolved from /v1/user/profile)", resolved)
            else:
                log.warning("  tradier_account_id=<empty>  (auto-resolve found no accounts — orders will require explicit account_id)")
        except Exception as e:
            log.warning("  tradier_account_id=<unresolved>  (auto-resolve failed: %s)", e)
    elif _tradier_account_id:
        log.info("  tradier_account_id=%s  (from config)", _tradier_account_id)
    app.state.tradier_account_id = _tradier_account_id

    # ── Matrix + Torque (roles: all, core) ─────────────────────────────────
    if core:
        # Seed operator entitlements from config (NOT hardcoded in the SQL migration):
        # grant the configured operator uid(s) the full toolset so they can use the
        # market + Torque tools from a normal signed-in session. Idempotent union;
        # no-op when unconfigured or when Supabase isn't wired.
        for _uid in tcfg.operator_uids():
            try:
                if await supabase_admin.grant_user_tools(_uid, ["market", "torque", "simmer"]):
                    log.info("  operator entitlements ensured for uid=%s", _uid)
            except Exception as e:
                log.warning("  operator seed failed for uid=%s: %s", _uid, e)

        # Torque's per-ticker setup (public.torque_tickers_setup) — loaded before
        # anything quotes or trades (Simmer's spot-quote symbols come from it too),
        # then refreshed in the background so every container picks up table edits
        # without a restart. Fails closed: no setup, no Torque tickers.
        if await tcfg.refresh_ticker_setup():
            txn("torque ticker setup loaded", tickers=",".join(tcfg.tickers()))
        else:
            log.warning("  torque ticker setup unavailable — Torque has no tickers until it loads")
        ticker_setup_task = asyncio.create_task(
            tcfg.ticker_setup_loop(settings.torque_tickers_refresh_sec),
            name="edgelane.torque_ticker_setup",
        )
        # Stop guardian: stop-loss on every open position in Torque tickers,
        # whoever placed it (see app/torque_guardian.py). One container only.
        from . import torque_guardian
        guardian_task = (asyncio.create_task(torque_guardian.guardian_loop(app), name="edgelane.stop_guardian")
                         if settings.guardian_enabled else None)
        if guardian_task:
            txn("stop guardian started", interval_sec=settings.guardian_interval_sec,
                takeover_sec=settings.guardian_takeover_sec)

        # Resume any Torque watcher that was still in-flight when this process
        # last stopped (see docs/torque_spec.md "Multi-user order persistence"). Named
        # late-bound reference to routes.torque — that module is imported further
        # down this file, but by the time this coroutine actually runs (well
        # after module load completes) the name is already resolvable.
        try:
            _resumed = await torque.resume_active_torque_watchers()
            if _resumed:
                log.info("  resumed %d in-flight Torque watcher(s) from Supabase", _resumed)
        except Exception as e:
            log.warning("  torque watcher resume failed: %s", e)

        # Matrix and Torque read prices and chains through one feed, so a ticker both
        # need is pulled once (app/market_feed.py). Orders stay on the raw client.
        from . import market_feed
        market_feed.current = market_feed.MarketFeed(client)
        feed_task = asyncio.create_task(market_feed.current.run(), name="edgelane.market_feed")

        poll_task = asyncio.create_task(
            poll_loop(market_feed.current, db, runtime_settings),
            name="edgelane.poll_loop",
        )
        app.state.poll_task = poll_task

        # Restore per-symbol regime counters (consec loss/win + pause flag) from the
        # outcomes table BEFORE the evaluator loop starts — otherwise a restart wipes
        # an active pause / loss streak and the win-rate gets republished mid-meltdown.
        # Levels mode: the legacy evaluator does not grade, so there is no legacy
        # streak to restore — the regime is replayed from level legs on read
        # (app/level_accuracy.py, docs/matrix_spec.md (Level Engine) §3.4).
        from . import level_view as _level_view
        if _level_view.levels_mode(settings):
            log.info("  regime rehydrate skipped: MATRIX_DECISION_SOURCE=levels (level engine grades)")
        else:
            try:
                await asyncio.to_thread(evaluator_rehydrate_regime, db, settings)
            except Exception as e:
                log.warning("  regime rehydrate skipped: %s", e)

        eval_task = asyncio.create_task(
            evaluator_loop(db, poller_state, settings),
            name="edgelane.evaluator_loop",
        )
        app.state.eval_task = eval_task

    # ── Simmer (roles: all, simmer) ────────────────────────────────────────
    if simmer_on:
        # Simmer's ticker + engine setup (public.simmer_tickers_setup +
        # simmer_engine_settings) — same pattern as Torque: load before the sweep,
        # then refresh in the background so every container converges on table edits
        # without a restart. Fails closed: until it loads, the sweep scores nothing
        # (the code defaults differ from production, so a silent fallback would
        # change verdicts).
        if await scfg.refresh_setup():
            txn("simmer setup loaded", tickers=",".join(scfg.tickers()))
        else:
            log.warning("  simmer setup unavailable — Simmer sweeps skip until it loads")
        simmer_setup_task = asyncio.create_task(
            scfg.setup_loop(settings.simmer_setup_refresh_sec),
            name="edgelane.simmer_setup",
        )
        app.state.simmer_setup_task = simmer_setup_task

        # Single runner per environment (app/simmer_runner.py, migration 0054):
        # simmer_loop places real orders, so it runs only while this process
        # holds the Simmer lease; a second process stands by.
        from . import simmer_quotes, simmer_runner
        # Market data for all of Simmer: one watcher, owned by neither path, started before
        # both and kept running whichever of them is switched off.
        quotes = simmer_quotes.QuoteWatcher(
            client, per_min=lambda: scfg.cadence().get("tradier_calls_per_min", simmer_quotes.PER_MIN))
        app.state.simmer_quotes = simmer_quotes.current = quotes
        quotes_task = asyncio.create_task(
            quotes.run(simmer_quotes.simmer_tickers, may_act=simmer_runner.may_act),
            name="edgelane.simmer_quotes")
        simmer_task = asyncio.create_task(
            simmer_runner.run_with_lease(lambda: simmer_loop(quotes, db, runtime_settings), settings),
            name="edgelane.simmer_runner",
        )
        app.state.simmer_task = simmer_task

        # Path A (app/path_a): the simmer container only, and its loop runs only
        # while this process holds the same Simmer lease (stops the moment it doesn't).
        from .path_a import wiring as path_a_wiring
        from . import simmer_market_direction
        path_a_task = path_a_wiring.start_task(
            ROLE, app.state, settings, quotes, may_act=simmer_runner.may_act,
            direction_settled=simmer_market_direction.settled)

    try:
        yield
    finally:
        log.info("EdgeLane MARKET shutting down")
        for t in [x for x in (poll_task, eval_task, simmer_task, ticker_setup_task, simmer_setup_task, guardian_task, path_a_task, quotes_task, feed_task) if x]:
            t.cancel()
        for t in [x for x in (poll_task, eval_task, simmer_task, ticker_setup_task, simmer_setup_task, guardian_task, path_a_task, quotes_task, feed_task) if x]:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        # Matrix chips are published as detached background tasks so the poll
        # never waits on a Pub/Sub ack. Give any still in flight a moment to
        # land before the loop goes away — bounded, and best-effort: a dropped
        # message is harmless (the deterministic event_id means the next
        # transition re-fires cleanly), but losing one on every deploy restart
        # is avoidable.
        if core:
            market_feed.current = None
            try:
                from . import matrix_signals
                await matrix_signals.drain(timeout=5.0)
            except Exception:
                pass
        try:
            await client.close()
        except Exception:
            pass
        db.close()
        globals()['_db'] = None
        globals()['_tradier_client'] = None
        globals()['_tradier_account_id'] = ""


app = FastAPI(
    title="EdgeLane MARKET",
    version="0.1.0",
    description="Continuous 0DTE bias + strategy service for index tickers",
    lifespan=lifespan,
)

_settings = get_settings()

# Per-session rate limiting. Registered BEFORE CORS so CORS stays the outermost
# middleware — that way even a 429 response carries CORS headers and the browser
# can read it. No-op when AUTH_ENABLED=false (dev). Real DDoS shield is the
# Cloudflare edge in front of the tunnel; this is app-level fairness.
from . import ratelimit  # noqa: E402
app.middleware("http")(ratelimit.rate_limit_middleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_settings.cors_allow_origins,
    allow_origin_regex=_settings.cors_allow_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


from .routes import (  # noqa: E402
    status, symbols, snapshot, accuracy, diag, orders, torque, session, broker, contact,
    strike_profiles, simmer, auth_proxy, matrix, internal_feed, levels_proxy,
)
from .path_a import api as path_a_api  # noqa: E402
from .path_a.listen import api as path_a_listen_api  # noqa: E402

@app.get("/healthz", include_in_schema=False)
async def healthz():
    """Liveness for any role (the Simmer container has no /status). Shows the
    Simmer lease where Simmer runs: `missing_table` = migration 0054 not applied."""
    out = {"ok": True, "role": ROLE}
    if _role.runs_simmer(ROLE):
        from . import simmer_runner
        out["simmer_lease"] = simmer_runner.public_status()
        watcher = getattr(app.state, "simmer_quotes", None)
        out["simmer_quotes"] = watcher.health() if watcher is not None else None
        # Path A2 at a glance — booleans/labels only, no signals or settings values.
        pa_loop = getattr(app.state, "path_a_loop", None)
        out["path_a"] = {
            "wired": getattr(app.state, "path_a_intake", None) is not None,
            "running": bool(pa_loop is not None and getattr(pa_loop, "_running", False)),
            "feed": getattr(app.state, "path_a_feed", None),
            "listen": _listen_health(getattr(app.state, "path_a_listen", None)),
        }
    return out


def _listen_health(svc) -> "dict | None":
    """Path A2 listeners: on/off + each listener's state label (spec §18)."""
    if svc is None:
        return None
    try:
        out = {"enabled": bool(svc.settings.enabled), "listeners": svc.listener_states()}
        win = getattr(svc, "window_info", None)
        if win is not None:                   # the listening window: "open" | "closed until …"
            out["window"] = win().get("label")
    except Exception:
        return {"enabled": False, "listeners": {}}
    desk = getattr(svc, "desk_snapshot", None)
    if desk is not None:                      # market desk counts (spec §18.11)
        try:
            d = desk(items=False)
            pub = d.get("publish") or {}
            out["desk"] = {"items_today": d.get("items_today", 0),
                           "triage_calls_today": d.get("triage_calls_today", 0),
                           "on_demand_tickers": d.get("on_demand_tickers", []),
                           "publish": pub.get("state") if isinstance(pub, dict) else None}
        except Exception:
            out["desk"] = None
    return out


def mount_routers(target: FastAPI, role: str) -> None:
    """Mount the routes this role serves. `/simmer/*` belongs to the Simmer
    service; everything else to core. Role `all` gets both, as before."""
    if _role.runs_core(role):
        target.include_router(status.router)
        target.include_router(symbols.router)
        target.include_router(snapshot.router)
        target.include_router(accuracy.router)
        target.include_router(diag.router)
        target.include_router(orders.router)
        target.include_router(torque.router)
    if _role.runs_simmer(role):
        target.include_router(simmer.router)
        target.include_router(path_a_api.router)       # /simmer/path-a/* (503 until wired)
        target.include_router(path_a_listen_api.router)  # /simmer/path-a/listen/* (admin)
    if role == "simmer":
        # `make db-prune ENGINE=simmer` must run inside the process that owns
        # Simmer's DuckDB file. Same handler, same token + loopback-only rule;
        # the tunnel only sends /simmer/* here, so it is not public.
        target.add_api_route("/internal/prune", internal_feed.internal_prune,
                             methods=["POST"], include_in_schema=False)
    if _role.runs_core(role):
        target.include_router(matrix.router)
        target.include_router(internal_feed.router)   # level-engine feed; token-gated, not in OpenAPI
        target.include_router(levels_proxy.router)    # /levels/* allow-list proxy → level-engine read API
        target.include_router(auth_proxy.router)
        target.include_router(session.router)
        target.include_router(broker.router)
        target.include_router(contact.router)
        # page route first so /strike-profiles/admin matches the HTML page (no JSON gate)
        # before the API router's /strike-profiles/{symbol} parameterized route.
        target.include_router(strike_profiles.page_router)
        target.include_router(strike_profiles.router)


mount_routers(app, ROLE)


# --- Broker error → clean HTTP response (so CORS headers are attached) --------
# A raw TradierError/WebullError raised from a route (e.g. a slow/timing-out or
# rejecting broker on /orders/preview or /torque/place) would otherwise escape as
# an UNHANDLED 500. Starlette generates that 500 in ServerErrorMiddleware, which
# sits OUTSIDE CORSMiddleware, so the response ships with no Access-Control-Allow-
# Origin header — the browser then blocks it and the frontend fetch REJECTS,
# leaving the order dialog stuck on "Previewing…" forever. Registering handlers
# routes the response back out through CORSMiddleware, so the browser can read it
# and the UI shows the real broker reason instead of hanging.
from fastapi.responses import JSONResponse  # noqa: E402
from .tradier_client import (  # noqa: E402
    TradierError, TradierAuthError, TradierRateLimitError, TradierTimeoutError,
)
from .webull_client import WebullError  # noqa: E402


@app.exception_handler(TradierError)
async def _tradier_error_handler(request, exc: TradierError):
    # Map to a status that reflects the upstream cause; 401 is deliberately NOT
    # used so a bad *broker* token never trips the frontend's session-expiry path.
    if isinstance(exc, TradierTimeoutError):
        status = 504
    elif isinstance(exc, TradierRateLimitError):
        status = 429
    elif isinstance(exc, TradierAuthError):
        status = 502  # broker token rejected — an upstream problem, not the app session
    else:
        status = 502
    log.warning("broker error on %s: %s", request.url.path, str(exc)[:300])
    return JSONResponse(status_code=status, content={"detail": str(exc)[:600]})


@app.exception_handler(WebullError)
async def _webull_error_handler(request, exc: WebullError):
    log.warning("broker error on %s: %s", request.url.path, str(exc)[:300])
    return JSONResponse(status_code=502, content={"detail": str(exc)[:600]})


@app.get("/")
async def root():
    return {
        "service": "edgelane-market",
        "version": "0.1.0",
        "docs": "/docs",
        "status": "/status",
        "snapshot": "/snapshot",
        "accuracy": "/accuracy/{symbol}",
        "diag": "/diag/tradier",
        "orders": {
            "preview": "POST /orders/preview",
            "submit":  "POST /orders/submit  (body must include confirm=true)",
        },
    }
