"""Simmer's part of the backend: what it starts, the routes it serves, its health.

`main.py` is the shared starter (config, database, Tradier client, CORS). It holds no
Simmer code: when the role runs Simmer (`all` or `simmer`, app/role.py) it imports this
module and calls `check` → `start` → `mount`, and `health` from /healthz. A process that
does not run Simmer never imports it — and the Matrix + Torque image does not contain
it (docs/simmer_path_a_spec.md §12.5).

Everything here was moved out of main.py as it stood; nothing changed in what it does.
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import FastAPI

from . import simmer_config as scfg
from .logsetup import txn
from .simmer_watcher import simmer_loop

log = logging.getLogger("edgelane.market")


def check(role: str, settings) -> None:
    """Refuse a start that would silently lose an input. Role `simmer` only: Path B's
    market-direction reading gets Matrix's SPX bias from the Levels Engine (HTTP) in
    levels mode, but from the Matrix poller's memory in engine mode — and a Simmer-only
    process runs no poller."""
    if role != "simmer":
        return
    from . import level_view
    if not level_view.levels_mode(settings):
        raise RuntimeError("EDGELANE_ROLE=simmer needs MATRIX_DECISION_SOURCE=levels "
                           "(engine mode keeps Matrix's bias in the core process)")


async def start(app: FastAPI, *, role: str, settings, client, db,
                runtime_settings, matrix_bias=None) -> list[asyncio.Task]:
    """Start Simmer's loops → the tasks to cancel at shutdown (main.py owns that).
    ``matrix_bias``: symbol → (Matrix's bias, when polled), given by the starter only
    when Matrix runs in this same process (role `all`); None in a Simmer-only one."""
    tasks: list[asyncio.Task] = []
    from . import simmer_market_direction
    simmer_market_direction.engine_bias = matrix_bias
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
    tasks.append(simmer_setup_task)

    # Single runner per environment (app/simmer_runner.py, migration 0054):
    # simmer_loop places real orders, so it runs only while this process
    # holds the Simmer lease; a second process stands by.
    from . import simmer_quotes, simmer_runner
    # Market data for all of Simmer: one watcher, owned by neither path, started before
    # both and kept running whichever of them is switched off.
    quotes = simmer_quotes.QuoteWatcher(
        client, per_min=lambda: scfg.cadence().get("tradier_calls_per_min", simmer_quotes.PER_MIN))
    app.state.simmer_quotes = simmer_quotes.current = quotes
    tasks.append(asyncio.create_task(
        quotes.run(simmer_quotes.simmer_tickers, may_act=simmer_runner.may_act),
        name="edgelane.simmer_quotes"))
    simmer_task = asyncio.create_task(
        simmer_runner.run_with_lease(lambda: simmer_loop(quotes, db, runtime_settings), settings),
        name="edgelane.simmer_runner",
    )
    app.state.simmer_task = simmer_task
    tasks.append(simmer_task)

    # Path A (app/path_a): the simmer container only, and its loop runs only
    # while this process holds the same Simmer lease (stops the moment it doesn't).
    from .path_a import wiring as path_a_wiring
    path_a_task = path_a_wiring.start_task(
        role, app.state, settings, quotes, may_act=simmer_runner.may_act,
        direction_settled=simmer_market_direction.settled)
    if path_a_task:
        tasks.append(path_a_task)
    return tasks


def mount(target: FastAPI, role: str) -> None:
    """Mount the routes Simmer serves: `/simmer/*` (the tunnel sends only that here)."""
    from .routes import simmer
    from .path_a import api as path_a_api
    from .path_a.listen import api as path_a_listen_api
    target.include_router(simmer.router)
    target.include_router(path_a_api.router)       # /simmer/path-a/* (503 until wired)
    target.include_router(path_a_listen_api.router)  # /simmer/path-a/listen/* (admin)
    if role == "simmer":
        # `make db-prune ENGINE=simmer` must run inside the process that owns
        # Simmer's DuckDB file. Same handler, same token + loopback-only rule;
        # the tunnel only sends /simmer/* here, so it is not public.
        from .routes import prune
        target.add_api_route("/internal/prune", prune.internal_prune,
                             methods=["POST"], include_in_schema=False)


def health(app: FastAPI) -> dict:
    """Simmer's part of /healthz: the lease (`missing_table` = migration 0054 not
    applied), the quote watcher, and the listeners at a glance — booleans and labels
    only, no signals or settings values."""
    from . import simmer_runner
    out: dict = {"simmer_lease": simmer_runner.public_status()}
    watcher = getattr(app.state, "simmer_quotes", None)
    out["simmer_quotes"] = watcher.health() if watcher is not None else None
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
