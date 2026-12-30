"""Matrix + Torque's part of the backend: what it starts, the routes it serves, its shutdown.

`main.py` is the shared starter (config, database, Tradier client, CORS). When the role runs
Matrix + Torque (`all` or `core`, app/role.py) it imports this module and calls `start`,
`mount` and `stop`. A Simmer-only process never imports it, and Simmer's image does not
contain it; app/simmer_boot.py is its counterpart. Neither may import the other's code
(tools/image_closure.py checks it).

Everything here was moved out of main.py as it stood; nothing changed in what it does.
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import FastAPI

from . import level_view, market_feed, matrix_signals, supabase_admin, torque_guardian
from . import torque_config as tcfg
from .evaluator import evaluator_loop, rehydrate_regime as evaluator_rehydrate_regime
from .logsetup import txn
from .poller import poll_loop, state as poller_state
from .strike_profiles import SEED_PROFILES
from .routes import (
    accuracy, auth_proxy, broker, contact, diag, internal_feed, levels_proxy, matrix, orders,
    prune, session, snapshot, status, strike_profiles, symbols, torque,
)

log = logging.getLogger("edgelane.market")


async def start(app: FastAPI, *, settings, client, db, runtime_settings) -> list[asyncio.Task]:
    """Start Matrix's and Torque's loops → the tasks to cancel at shutdown (main.py owns that)."""
    tasks: list[asyncio.Task] = []
    db.seed_strike_profiles(SEED_PROFILES)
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
    tasks.append(asyncio.create_task(
        tcfg.ticker_setup_loop(settings.torque_tickers_refresh_sec),
        name="edgelane.torque_ticker_setup",
    ))
    # Stop guardian: stop-loss on every open position in Torque tickers,
    # whoever placed it (see app/torque_guardian.py). One container only.
    if settings.guardian_enabled:
        tasks.append(asyncio.create_task(torque_guardian.guardian_loop(app), name="edgelane.stop_guardian"))
        txn("stop guardian started", interval_sec=settings.guardian_interval_sec,
            takeover_sec=settings.guardian_takeover_sec)

    # Resume any Torque watcher that was still in-flight when this process
    # last stopped (see docs/torque_spec.md "Multi-user order persistence").
    try:
        _resumed = await torque.resume_active_torque_watchers()
        if _resumed:
            log.info("  resumed %d in-flight Torque watcher(s) from Supabase", _resumed)
    except Exception as e:
        log.warning("  torque watcher resume failed: %s", e)

    # Matrix and Torque read prices and chains through one feed, so a ticker both
    # need is pulled once (app/market_feed.py). Orders stay on the raw client.
    market_feed.current = market_feed.MarketFeed(client)
    tasks.append(asyncio.create_task(market_feed.current.run(), name="edgelane.market_feed"))

    poll_task = asyncio.create_task(
        poll_loop(market_feed.current, db, runtime_settings),
        name="edgelane.poll_loop",
    )
    app.state.poll_task = poll_task
    tasks.append(poll_task)

    # Restore per-symbol regime counters (consec loss/win + pause flag) from the
    # outcomes table BEFORE the evaluator loop starts — otherwise a restart wipes
    # an active pause / loss streak and the win-rate gets republished mid-meltdown.
    # Levels mode: the legacy evaluator does not grade, so there is no legacy
    # streak to restore — the regime is replayed from level legs on read
    # (app/level_accuracy.py, docs/matrix_spec.md (Level Engine) §3.4).
    if level_view.levels_mode(settings):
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
    tasks.append(eval_task)
    return tasks


async def stop() -> None:
    """After the loops are cancelled. Matrix chips are published as detached background tasks
    so the poll never waits on a Pub/Sub ack. Give any still in flight a moment to land before
    the loop goes away — bounded, and best-effort: a dropped message is harmless (the
    deterministic event_id means the next transition re-fires cleanly), but losing one on every
    deploy restart is avoidable."""
    market_feed.current = None
    try:
        await matrix_signals.drain(timeout=5.0)
    except Exception:
        pass


def matrix_bias(symbol: str) -> tuple[dict, str | None]:
    """Matrix's bias for a symbol as the poller last computed it, and when — what Simmer
    reads in engine mode when both run in one process (role `all`)."""
    return ((poller_state.latest_by_symbol.get(symbol) or {}).get("bias") or {},
            poller_state.last_poll_at.get(symbol))


def mount(target: FastAPI) -> None:
    """Mount every route except `/simmer/*`."""
    target.include_router(status.router)
    target.include_router(symbols.router)
    target.include_router(snapshot.router)
    target.include_router(accuracy.router)
    target.include_router(diag.router)
    target.include_router(orders.router)
    target.include_router(torque.router)
    target.include_router(matrix.router)
    target.include_router(internal_feed.router)   # level-engine feed; token-gated, not in OpenAPI
    target.include_router(prune.router)           # `make db-prune`; token + loopback only
    target.include_router(levels_proxy.router)    # /levels/* allow-list proxy → level-engine read API
    target.include_router(auth_proxy.router)
    target.include_router(session.router)
    target.include_router(broker.router)
    target.include_router(contact.router)
    # page route first so /strike-profiles/admin matches the HTML page (no JSON gate)
    # before the API router's /strike-profiles/{symbol} parameterized route.
    target.include_router(strike_profiles.page_router)
    target.include_router(strike_profiles.router)
