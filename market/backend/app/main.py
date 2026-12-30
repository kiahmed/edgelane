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
from .tradier_client import TradierClient
from .mock_tradier import MockTradierClient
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
    # Each product's start-up lives in its own module, imported only where it runs: this
    # file holds no product code, and neither image contains the other product's files.
    core_boot = simmer_boot = None
    if core:
        from . import core_boot
    if simmer_on:
        from . import simmer_boot
        simmer_boot.check(ROLE, settings)       # refuses a start that would lose an input
    core_tasks: list = []
    simmer_tasks: list = []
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
        core_tasks = await core_boot.start(
            app, settings=settings, client=client, db=db, runtime_settings=runtime_settings)

    # ── Simmer (roles: all, simmer) ────────────────────────────────────────
    if simmer_on:
        simmer_tasks = await simmer_boot.start(
            app, role=ROLE, settings=settings, client=client, db=db,
            runtime_settings=runtime_settings,
            matrix_bias=core_boot.matrix_bias if core else None)

    try:
        yield
    finally:
        log.info("EdgeLane MARKET shutting down")
        running = [*core_tasks, *simmer_tasks]
        for t in running:
            t.cancel()
        for t in running:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        if core:
            await core_boot.stop()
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


@app.get("/healthz", include_in_schema=False)
async def healthz():
    """Liveness for any role (the Simmer container has no /status). Shows the
    Simmer lease where Simmer runs: `missing_table` = migration 0054 not applied."""
    out = {"ok": True, "role": ROLE}
    if _role.runs_simmer(ROLE):
        from . import simmer_boot
        out.update(simmer_boot.health(app))
    return out


def mount_routers(target: FastAPI, role: str) -> None:
    """Mount the routes this role serves. `/simmer/*` belongs to the Simmer
    service; everything else to core. Role `all` gets both, as before."""
    if _role.runs_core(role):
        from . import core_boot
        core_boot.mount(target)
    if _role.runs_simmer(role):
        from . import simmer_boot                 # /simmer/* (+ its prune route)
        simmer_boot.mount(target, role)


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
