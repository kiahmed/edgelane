"""Torque — standalone fast multi-leg order builder.

Serves `torque.html` and the JSON API behind it:
  GET  /torque                 → the page
  GET  /torque/config          → ticker list + strategy registry + defaults
  GET  /torque/analyze/{sym}   → spot + directional lean (poll ~5s)
  POST /torque/build           → auto-filled legs for (ticker, strategy, steps)
  POST /torque/price           → live net bid/mid/ask for a set of legs (poll ~2s)
  POST /torque/place           → place entry, confirm fill, auto-place +30% close
  GET  /torque/order/{id}      → single order status (fill polling)

Auto-close is HYBRID: a single-leg entry with a limit price is sent as a native
Tradier OTO bracket (broker-held). Everything else (spreads, market entries) is
app-managed: place → poll until FILLED → then place the close, so a rejected or
unfilled entry never leaves a naked close order behind.
"""
from __future__ import annotations

import asyncio
import math
import hashlib
import hmac
import logging
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field, PrivateAttr

from .. import auth
from ..auth import get_current_user
from ..config import get_settings
from ..broker_resolver import resolve_broker, resolve_client_for_uid
from ..entitlements import ensure_tool
from .. import market_feed
from .. import supabase_admin
from .. import torque_guardian as guardian
from ..logsetup import TXN, txn
from ..order_builder import build_tradier_order_payload
from .. import torque_config as tcfg
from .. import torque_engine as teng

log = logging.getLogger("edgelane.market.torque")
TORQUE_VERSION = "0.2.0"
router = APIRouter()

# Access gate for Torque's data/action endpoints. get_current_user maps the
# admin token (X-Admin-Token / ?token=) to auth='admin' and returns a synthetic
# dev user when AUTH_ENABLED=false. ensure_tool() then allows ONLY: the admin,
# dev mode, or a signed-in user entitled to the "torque" tool
# (profiles.tools_enabled). A bare Supabase JWT is NOT enough — without this, any
# signed-in user could POST /torque/place, bypassing the page's admin-token gate.
#
# Broker routing is separate (see _resolve_torque_broker): an entitled user
# trades their OWN active broker connection; the admin/dev path uses the house
# account.
async def require_torque_access(request: Request,
                                user: dict = Depends(get_current_user)) -> dict:
    await ensure_tool(user, "torque")
    return user


_GATE = [Depends(require_torque_access)]


async def _resolve_torque_broker(request: Request, user: dict,
                                 req_account: str | None = None):
    """Resolve the broker client + account for a Torque TRADING action.

    Mirrors the market /orders path: an entitled signed-in user trades their own
    active broker connection; the admin/dev (server-owner) path uses the house
    client + configured house account.

    Tradier and Webull are both accepted. Webull is capability-limited (no OTO
    bracket, no order-status/cancel/modify surface on WebullClient), so the
    individual routes gate on `broker` — see _require_tradier().

    Returns (broker, client, account_id, per_user). When per_user is True the
    caller owns the client and MUST close it (or hand it to the watcher).
    """
    broker, client, account_override, per_user = await resolve_broker(request, user)
    if broker not in ("tradier", "webull"):
        if per_user:
            await client.close()
        raise HTTPException(400, f"Torque does not support the {broker!r} broker.")
    if broker == "webull":
        account_id = (account_override or "").strip() or (req_account or "").strip()
        if not account_id:
            try:
                account_id = await client.first_account_id()
            except Exception as e:
                await client.close()
                raise HTTPException(502, f"could not resolve your Webull account: {e}")
        if not account_id:
            await client.close()
            raise HTTPException(400, "could not determine a Webull account from your connection.")
        return broker, client, account_id, per_user
    if per_user:
        account_id = (account_override or "").strip() or (req_account or "").strip()
        if not account_id:
            try:
                account_id = await client.resolve_account_id()
            except Exception as e:
                await client.close()
                raise HTTPException(502, f"could not resolve your Tradier account: {e}")
        if not account_id:
            await client.close()
            raise HTTPException(400, "could not determine an account from your broker connection; "
                                     "set the account id on your broker connection in Settings.")
    else:
        account_id = _account_id(req_account)
    return broker, client, account_id, per_user


async def _require_tradier(broker: str, client, per_user: bool, what: str):
    """Torque features that have no Webull equivalent yet. WebullClient exposes
    only list_accounts / first_account_id / preview_option / place_option — no
    order status, cancel, or modify — so these routes cannot be served for a
    Webull connection. Fail with a clear 501 instead of an AttributeError."""
    if broker != "tradier":
        if per_user:
            await client.close()
        raise HTTPException(501, f"{what} is not available for {broker} connections yet.")


def _fee_kw(symbol: str, legs) -> dict:
    """Fee params for close_target_price: commission is per contract PER LEG,
    charged on the open and again on the close. Sourced from torque_config,
    calibrated against Tradier's own order-preview `commission` field."""
    n = len(legs) if isinstance(legs, (list, tuple)) else int(legs or 1)
    return {"legs": n, "fee_per_contract": tcfg.fee_per_contract(symbol)}


_OCC_RE = re.compile(r"^[A-Z]+(\d{6})[CP]\d{8}$")


def _expiration_from_occ(sym: str) -> str | None:
    """`DJXW260710C00526000` → `2026-07-10`. Webull legs are structured
    (strike + expiry + type) rather than OCC strings, so the expiration has to
    be recovered from the symbol Torque already resolved off the chain."""
    m = _OCC_RE.match((sym or "").upper())
    if not m:
        return None
    yy, mm, dd = m.group(1)[0:2], m.group(1)[2:4], m.group(1)[4:6]
    return f"20{yy}-{mm}-{dd}"


def _page_authorized(request: Request) -> bool:
    """Authorize the initial page navigation. Browsers can't attach a custom
    header on a top-level GET, so the shell accepts ?token=<ADMIN_API_TOKEN> in
    the URL (the page then stores it and sends it as X-Admin-Token on fetches).
    A header/Bearer is also honored if present."""
    settings = get_settings()
    if not settings.auth_enabled:
        return True
    if auth._admin_token_ok(request):
        return True
    tok = (request.query_params.get("token") or "").strip()
    if settings.admin_api_token and tok == settings.admin_api_token:
        return True
    return False

_HTML_PATH = Path(__file__).resolve().parents[2] / "ui" / "torque.html"
_ASSETS_DIR = Path(__file__).resolve().parents[2] / "ui" / "assets"

# Fill-confirmation poll cadence (module-level so tests can shrink them).
_POLL_TIMEOUT = 30.0
_POLL_INTERVAL = 1.5

# Background auto-close watcher: a limit entry may fill minutes after the
# request returns, so we DON'T block the request waiting — we register a watcher
# that polls until the entry fills (or the day ends) and then places the close.
_WATCH_TIMEOUT = 6 * 3600.0     # stop watching after ~a trading day
_WATCH_INTERVAL = 5.0
_CLOSE_RETRIES = 4              # retry the close if the position isn't settled yet
_CLOSE_RETRY_DELAY = 2.0
# entry_order_id -> watcher state dict (also holds the asyncio task ref so it's
# not garbage-collected mid-flight).
_WATCHERS: dict[str, dict] = {}
# entry_order_id -> last recorded status, for Reflex orders placed in the
# last 24h (from Supabase torque_orders, refreshed every _SIGNAL_ORDERS_TTL).
# Lets the orders panel flag signal orders — Tradier drops the `tag` on OTOCO
# brackets, so the torqueNews tag alone can't identify them — and keep each
# one's status in the database in sync with the broker.
_SIGNAL_ORDERS: dict = {"t": 0.0, "status": {}}
_SIGNAL_ORDERS_TTL = 10.0

_WATCHER_ROW_FIELDS = (
    "entry_order_id", "uid", "account_id", "symbol", "strategy", "legs", "is_single",
    "entry_type", "quantity", "tick", "auto_close", "close_target_pct", "stop_loss_pct",
    "floor_pct", "state", "entry_status", "entry_fill", "close_order_id",
    "close_target_price", "stop_order_id", "stop_exit_price", "stop_market_fallback",
    "stop_note", "done",
)


def _checkpoint_watcher(w: dict) -> None:
    """Fire-and-forget persistence of a watcher's current state (Supabase
    torque_watchers — see docs/torque_spec.md "Multi-user order persistence").
    Never awaited by the caller: a slow or unreachable Supabase must never
    delay or break the actual trading logic, which stays driven entirely by
    the in-memory `w` dict. Skipped for a non-per-user (dev/admin/house)
    watcher — those aren't tied to a real Supabase uid, and the table's FK
    would reject them anyway; the multi-user persistence project is about
    entitled per-user accounts specifically."""
    if not w.get("per_user") or not w.get("uid"):
        return
    row = {k: w.get(k) for k in _WATCHER_ROW_FIELDS}
    row["done"] = bool(row.get("done", False))

    async def _go():
        try:
            await supabase_admin.upsert_torque_watcher(row)
        except Exception as e:
            log.warning("watcher checkpoint failed for %s: %s", w.get("entry_order_id"), e)
    asyncio.create_task(_go())

# Stop-loss poll cadence (slower than the fill poll — this runs for hours).
_STOP_INTERVAL = 10.0

# close_order_id -> {symbol, entry_type, entry_fill, tick, floor_pct}
# Populated when a profit-target close is placed, so /torque/modify can re-apply
# the ticker's auto-close floor if the user edits that order in the orders panel.
# Without this, editing the close price bypasses every guardrail /torque/place
# enforced (the modify payload carries only a price — no symbol, no strategy).
_CLOSE_GUARD: dict[str, dict] = {}

# Processed copy (live spot + normalized chain), stamped with when its data was pulled.
# The pulls themselves are shared with Matrix (app/market_feed.py). Order paths accept
# nothing older than _CHAIN_TTL; the page's own reads (display) up to market_feed.REFRESH.
_CHAIN_CACHE: dict[tuple, tuple[float, float, str, list[dict]]] = {}    # key: (broker url, symbol)
_CHAIN_TTL = market_feed.EXECUTION_AGE
_CHAIN_FAIL: dict[tuple, tuple[float, int, str]] = {}   # (broker url, symbol, display) -> (t, status, detail)
_CHAIN_FAIL_TTL = 4.0   # brief negative cache: analyze/build/price all call _get_chain,
                        # so during a Tradier blip serve the last error for this long
                        # instead of each poll re-hitting — recovers within ~4s.

# Yahoo live-spot source (primary; Tradier parity is the fallback).
_YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
_YAHOO_TIMEOUT = 2.0


async def _yahoo_spot(ticker: str) -> float | None:
    """Live regularMarketPrice from Yahoo, or None on any failure (so the
    caller falls back to Tradier parity). Short timeout — must not stall the
    3s poll. Wrapped by the 2s chain cache, so hit at most ~every 2s."""
    ysym = tcfg.yahoo_symbol(ticker)
    if not ysym:
        return None
    try:
        async with httpx.AsyncClient(timeout=_YAHOO_TIMEOUT) as cli:
            r = await cli.get(_YAHOO_URL.format(sym=ysym),
                              headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            res = r.json()["chart"]["result"][0]["meta"]
            px, ts = res.get("regularMarketPrice"), res.get("regularMarketTime")
            # Only a FRESH regular-session print: at 09:30:00, in a halt or when
            # Yahoo lags, regularMarketPrice is still the prior close. Never the
            # previousClose fallback.
            if px is None or ts is None or time.time() - float(ts) > _FRESH_QUOTE_SEC:
                return None
            return float(px)
    except Exception as e:                       # network, parse, http — all soft
        log.warning("yahoo spot failed for %s (%s): %s", ticker, ysym, e)
        return None


_MKT_CACHE: dict = {"t": 0.0, "state": None, "open": None, "session": None}
_MKT_OK_TTL = 30.0     # serve a good read this long
_MKT_FAIL_TTL = 8.0    # serve a FAILED read briefly too, so an outage doesn't
                       # re-hit every poll — still recovers within seconds
_NY_TZ = ZoneInfo("America/New_York")

# The whole month's calendar, refetched only when the month rolls over — one
# Tradier call a day in practice, not one per /torque/clock poll.
_CALENDAR_CACHE: dict = {"ym": None, "days": {}}


async def _tradier_calendar_days(client) -> dict[str, dict]:
    """This month's Tradier trading calendar, keyed by `YYYY-MM-DD`."""
    now_ny = datetime.now(_NY_TZ)
    ym = (now_ny.year, now_ny.month)
    if _CALENDAR_CACHE["ym"] == ym:
        return _CALENDAR_CACHE["days"]
    try:
        d = await client.market_calendar(now_ny.month, now_ny.year)
        raw = ((d.get("calendar") or {}).get("days") or {}).get("day") or []
        if isinstance(raw, dict):
            raw = [raw]
        days = {x["date"]: x for x in raw if x.get("date")}
        _CALENDAR_CACHE.update(ym=ym, days=days)
        return days
    except Exception as e:
        log.warning("tradier market calendar fetch failed: %s", e)
        return _CALENDAR_CACHE["days"]   # stale beats nothing; {} if never fetched


def _hhmm_today(hhmm: str, now_ny: datetime) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return now_ny.replace(hour=h, minute=m, second=0, microsecond=0)


# ── Torque trading window (incl. the broker's extended options sessions) ──
# public.app_config keys, written by `make db-push` from edgelane_market.config
# (TORQUE_TRADING_HOURS / TORQUE_EXTENDED_HOURS_TICKERS). A missing or
# malformed DB value falls back to the config value. Cached for _HOURS_TTL.
_HOURS_KEY, _EXT_TICKERS_KEY = "torque_trading_hours", "torque_extended_hours_tickers"
_HOURS_TTL = 60.0
_HOURS_CACHE: dict = {"t": 0.0, "hours": None, "tickers": None}
_HOURS_RE = re.compile(r"^\s*([01]\d|2[0-3]):([0-5]\d)\s*-\s*([01]\d|2[0-3]):([0-5]\d)\s*$")


def _parse_hours(v: str | None) -> tuple[str, str] | None:
    m = _HOURS_RE.match(str(v or ""))
    if not m:
        return None
    start, end = f"{m.group(1)}:{m.group(2)}", f"{m.group(3)}:{m.group(4)}"
    return (start, end) if start < end else None


def _parse_tickers(v: str | None) -> frozenset[str] | None:
    out = frozenset(t.strip().upper() for t in str(v or "").split(",") if t.strip())
    return out or None


async def torque_hours() -> tuple[tuple[str, str], frozenset[str]]:
    """Torque's trading window ("HH:MM", "HH:MM" ET) and the tickers allowed to
    trade inside it but outside the regular session."""
    now = time.time()
    if _HOURS_CACHE["hours"] and now - _HOURS_CACHE["t"] < _HOURS_TTL:
        return _HOURS_CACHE["hours"], _HOURS_CACHE["tickers"]
    s = get_settings()
    hours = _parse_hours(s.torque_trading_hours) or ("09:30", "16:00")
    tickers = _parse_tickers(s.torque_extended_hours_tickers) or frozenset()
    try:
        hours = _parse_hours(await supabase_admin.get_app_config(_HOURS_KEY)) or hours
        tickers = _parse_tickers(await supabase_admin.get_app_config(_EXT_TICKERS_KEY)) or tickers
    except Exception as e:
        log.warning("torque hours: app_config read failed, using config values: %s", e)
    _HOURS_CACHE.update(t=now, hours=hours, tickers=tickers)
    return hours, tickers


def _minutes(hhmm: str) -> int:
    h, m = (int(x) for x in hhmm.split(":"))
    return h * 60 + m


async def _torque_session(client) -> tuple[str | None, bool | None, str | None]:
    """(market_state, open, session). `open` is the regular session (Tradier's
    calendar, unchanged). `session` is Torque's own view:
      "regular"  — the regular session;
      "extended" — inside TORQUE_TRADING_HOURS but outside the regular session
                   (only the extended-hours tickers trade). After the close the
                   window runs as long past the day's actual close as the
                   configured end is past 16:00, so an early close is honoured;
      "closed"   — anything else, incl. a non-trading day;
      None       — unknown (calendar never fetched)."""
    st, is_open = await _tradier_market_state(client)
    if is_open is True:
        return st, True, "regular"
    if st is None:
        return st, is_open, None
    now_ny = datetime.now(_NY_TZ)
    day = (await _tradier_calendar_days(client)).get(now_ny.strftime("%Y-%m-%d")) or {}
    reg = day.get("open") or {}
    if str(day.get("status") or "").lower() != "open" or not (reg.get("start") and reg.get("end")):
        return st, is_open, "closed"
    (h_start, h_end), _ = await torque_hours()
    now_m = now_ny.hour * 60 + now_ny.minute
    if _minutes(h_start) <= now_m < _minutes(reg["start"]):
        return st, is_open, "extended"
    post = max(0, _minutes(h_end) - 16 * 60)
    if _minutes(reg["end"]) <= now_m < _minutes(reg["end"]) + post:
        return st, is_open, "extended"
    return st, is_open, "closed"


# ── extended-hours exits (stop / target for entries placed outside 09:30-16:00)
_EXT_KEYS = ("torque_ext_stop_loss_pct", "torque_ext_close_target_pct")
_EXT_CACHE: dict = {"t": 0.0, "vals": None}


def _pct_or_none(v, lo: float, hi: float) -> float | None:
    try:
        f = float(str(v).strip())
    except (TypeError, ValueError):
        return None
    return f if lo <= f <= hi else None


async def _ext_globals() -> tuple[float | None, float | None]:
    """Global extended-hours (stop, target) %: public.app_config first, else
    the TORQUE_EXT_* settings; None where neither has a valid value. 60s cache."""
    now = time.time()
    if _EXT_CACHE["vals"] is not None and now - _EXT_CACHE["t"] < _HOURS_TTL:
        return _EXT_CACHE["vals"]
    s = get_settings()
    sl = _pct_or_none(s.torque_ext_stop_loss_pct, 1, 99)
    tp = _pct_or_none(s.torque_ext_close_target_pct, 1, 500)
    try:
        sl = _pct_or_none(await supabase_admin.get_app_config(_EXT_KEYS[0]), 1, 99) or sl
        tp = _pct_or_none(await supabase_admin.get_app_config(_EXT_KEYS[1]), 1, 500) or tp
    except Exception as e:
        log.warning("extended exits: app_config read failed, using config values: %s", e)
    _EXT_CACHE.update(t=now, vals=(sl, tp))
    return sl, tp


async def ext_exit_pcts(symbol: str) -> tuple[float, float]:
    """(stop_loss_pct, close_target_pct) for an entry on `symbol` placed in the
    extended session: the ticker row's ext_stop_loss_pct / ext_close_target_pct,
    else the global extended values, else the ticker's regular defaults."""
    row = tcfg._row(symbol)
    g_sl, g_tp = await _ext_globals()
    sl = _pct_or_none(row.get("ext_stop_loss_pct"), 1, 99) or g_sl \
        or float(tcfg.stop_loss_default(symbol) or tcfg.DEFAULT_STOP_LOSS_PCT)
    tp = _pct_or_none(row.get("ext_close_target_pct"), 1, 500) or g_tp \
        or float(tcfg.close_target_default(symbol))
    return float(sl), float(tp)


async def _session_stop_pct(client, symbol: str, base_pct: float) -> float:
    """The stop % a watcher enforces right now: the extended stop for an
    extended-hours ticker inside the extended session, else `base_pct`."""
    try:
        if await _in_extended_session(client) and symbol.upper() in (await torque_hours())[1]:
            return (await ext_exit_pcts(symbol))[0]
    except Exception as e:
        log.warning("session stop for %s: %s — keeping %s%%", symbol, e, base_pct)
    return base_pct


_ENTRY_LOCKS: dict[tuple[str, str, str], asyncio.Lock] = {}


def _entry_lock(account_id, symbol: str, strategy: str) -> asyncio.Lock | None:
    """The lock serialising entries per account + ticker + direction (None for
    non-directional strategies). Single process (one uvicorn worker)."""
    d = (tcfg.STRATEGY_DEFS.get(strategy) or {}).get("dir")
    if not d:
        return None
    key = (str(account_id), str(symbol or "").upper(), str(d))
    lock = _ENTRY_LOCKS.get(key)
    if lock is None:
        lock = _ENTRY_LOCKS[key] = asyncio.Lock()
    return lock


# Entries submitted in the last few seconds, so a signal arriving before the
# broker lists the new order is still refused: (account, ticker, dir) →
# {t, order_id, signal_id}. Used only until the order shows in get_orders.
_RECENT_ENTRIES: dict[tuple[str, str, str], dict] = {}
_RECENT_ENTRY_SEC = 10.0


def _note_entry(account_id, symbol: str, strategy: str, order_id, signal_id: str | None) -> None:
    d = (tcfg.STRATEGY_DEFS.get(strategy) or {}).get("dir")
    if d and order_id:
        _RECENT_ENTRIES[(str(account_id), str(symbol or "").upper(), str(d))] = {
            "t": time.monotonic(), "order_id": str(order_id), "signal_id": signal_id}


def _order_ids(orders) -> set[str]:
    ids = set()
    for o in orders or []:
        ids.add(str(o.get("id")))
        legs = o.get("leg") or []
        for lg in ([legs] if isinstance(legs, dict) else legs):
            ids.add(str((lg or {}).get("id")))
    return ids


async def _same_direction_block(client, account_id: str, symbol: str, strategy: str,
                                signal_id: str | None = None) -> str | None:
    """Refusal reason when the account already has an open position or a
    working entry on `symbol` in the same direction as `strategy`; None when
    clear. Neutral strategies (condor / iron fly) aren't directional. Fails
    closed: positions/orders that can't be read refuse the order. An entry
    submitted in the last _RECENT_ENTRY_SEC that the broker doesn't list yet
    counts as open too — except for the same signal (its own step-up / hold
    re-places, which confirmed their cancel first)."""
    d = (tcfg.STRATEGY_DEFS.get(strategy) or {}).get("dir")
    if not d:
        return None
    try:
        positions = await client.get_positions(account_id)
        orders = await client.get_orders(account_id)
    except Exception as e:
        log.warning("same-direction check: could not read %s: %s", account_id, e)
        return "couldn't verify open positions on the account — order not placed, try again"
    if d in guardian.open_directions(positions, orders, symbol):
        word = "bullish" if d == "bull" else "bearish"
        return (f"already have an open {word} trade (or a working {word} entry) on "
                f"{symbol.upper()} — one trade per ticker per direction")
    rec = _RECENT_ENTRIES.get((str(account_id), str(symbol or "").upper(), str(d)))
    if rec and time.monotonic() - rec["t"] < _RECENT_ENTRY_SEC \
            and not (signal_id and rec["signal_id"] == signal_id) \
            and rec["order_id"] not in _order_ids(orders):
        word = "bullish" if d == "bull" else "bearish"
        return (f"a {word} entry on {symbol.upper()} was just placed (order {rec['order_id']}) — "
                f"one trade per ticker per direction")
    return None


def in_options_pause(now_ny: datetime | None = None) -> bool:
    """Inside the broker's daily options pause (TORQUE_OPTIONS_PAUSE, ET,
    default 09:25-09:30) — no option trades or reliable quotes then."""
    w = _parse_hours(get_settings().torque_options_pause)
    if not w:
        return False
    now_ny = now_ny or datetime.now(_NY_TZ)
    m = now_ny.hour * 60 + now_ny.minute
    return _minutes(w[0]) <= m < _minutes(w[1])


async def _in_extended_session(client) -> bool:
    """True only when Torque's session is confirmed `extended` — the broker
    refuses market orders then, and only the extended-hours tickers trade.
    Any read failure is False: callers then keep their regular behaviour."""
    try:
        return (await _torque_session(client))[2] == "extended"
    except Exception:
        return False


async def _tradier_market_state(client) -> tuple[str | None, bool | None]:
    """Authoritative open/closed from Tradier's own market calendar — holidays
    and early closes both handled exactly, no external dependency (Torque
    already has the credentials/client). Recommended by
    facades-news-reactor's own integration doc (2026-09-26) after finding
    Yahoo's `marketState` field had silently disappeared from the v8 chart
    endpoint; this replaces that Yahoo-based check entirely rather than
    layering on top of it. Verified against a real closed day (Thanksgiving
    2026-11-26) and a real early close (2026-11-27, 13:00) via the live API.

    Returns (state, open) mirroring the old Yahoo shape (PRE/REGULAR/POST/
    CLOSED, open bool) so the frontend's existing label map needs no change.
    (None, None) only on a total calendar-fetch failure with nothing cached
    yet."""
    now_ny = datetime.now(_NY_TZ)
    date_str = now_ny.strftime("%Y-%m-%d")
    days = await _tradier_calendar_days(client)
    day = days.get(date_str)
    if not day:
        return None, None
    if str(day.get("status") or "").lower() == "closed":
        return "CLOSED", False
    for label, is_open in (("open", True), ("premarket", False), ("postmarket", False)):
        window = day.get(label) or {}
        start, end = window.get("start"), window.get("end")
        if not (start and end):
            continue
        if _hhmm_today(start, now_ny) <= now_ny < _hhmm_today(end, now_ny):
            return ("REGULAR" if is_open else ("PRE" if label == "premarket" else "POST")), is_open
    return "CLOSED", False


# ── helpers ────────────────────────────────────────────────────────────────
def _client(request: Request):
    c = getattr(request.app.state, "tradier", None)
    if c is None:
        raise HTTPException(500, "tradier client not initialized")
    return c


def _account_id(req_account: str | None = None) -> str:
    settings = get_settings()
    from .. import main as _main
    aid = (req_account or settings.active_account_id
           or getattr(_main, "_tradier_account_id", "") or "").strip()
    if not aid:
        raise HTTPException(400, "no account_id (set TRADIER_ACCOUNT_ID[_SANDBOX] or pass account_id)")
    return aid


# ── live underlying price ──────────────────────────────────────────────────
# Before the open (and after the close) Tradier's quote `last` and Yahoo's
# `regularMarketPrice` are the PREVIOUS session's final print — choosing strikes
# from them put pre-market Reflex entries ~$7 in the money (2026-11-24). Outside
# the regular session the spot is the fresh bid/ask midpoint, else the latest
# time & sales print, else option put-call parity — never a stale `last`.
_FRESH_QUOTE_SEC = 120        # bid/ask (or a last print) older than this is stale
_FRESH_TIMESALE_SEC = 300     # newest 1-min time & sales bar older than this is stale
_SPOT_SOURCE: dict[str, str] = {}


def _fresh(ms, now: float, max_age: float) -> bool:
    try:
        return ms is not None and now - float(ms) / 1000.0 <= max_age
    except (TypeError, ValueError):
        return False


def _quote_mid_if_fresh(q: dict, now: float) -> float | None:
    bid, ask = teng._f(q.get("bid")), teng._f(q.get("ask"))
    if not (bid and ask) or bid <= 0 or ask < bid:
        return None
    if not (_fresh(q.get("bid_date"), now, _FRESH_QUOTE_SEC) and _fresh(q.get("ask_date"), now, _FRESH_QUOTE_SEC)):
        return None
    return round((bid + ask) / 2.0, 4)


def _last_if_fresh(q: dict, now: float) -> float | None:
    last = teng._f(q.get("last"))
    return last if last and _fresh(q.get("trade_date"), now, _FRESH_QUOTE_SEC) else None


async def _timesale_price(client, sym: str, now: float) -> float | None:
    """Close of the newest 1-minute time & sales bar (extended hours included),
    if it is fresh."""
    try:
        d = await client._get("markets/timesales", {"symbol": sym, "interval": "1min", "session_filter": "all"})
        data = (d.get("series") or {}).get("data") if isinstance(d, dict) else None
        bar = data[-1] if isinstance(data, list) and data else (data if isinstance(data, dict) else None)
        if not bar or now - float(bar.get("timestamp") or 0) > _FRESH_TIMESALE_SEC:
            return None
        return teng._f(bar.get("close") or bar.get("price"))
    except Exception as e:
        log.warning("time & sales for %s failed: %s", sym, e)
        return None


async def _regular_session_now(client) -> bool:
    """True only inside the regular session per Tradier's calendar."""
    try:
        _st, is_open = await _tradier_market_state(client)
    except Exception:
        is_open = None
    return is_open is True


async def _live_spot(client, sym: str, q: dict, contracts: list[dict]) -> tuple[float | None, str]:
    """(spot, source). Regular session: a fresh Yahoo print → a fresh Tradier
    last → fresh bid/ask mid → parity. Otherwise: fresh bid/ask mid → time &
    sales → nothing (no parity). Never a stale `last` or a prior close."""
    now = time.time()
    parity = teng.implied_spot(contracts, fallback=None)
    if await _regular_session_now(client):
        for src, fn in (("yahoo", lambda: _yahoo_spot(sym)),):
            px = await fn()
            if px:
                return px, src
        for src, px in (("last", _last_if_fresh(q, now)), ("bid_ask_mid", _quote_mid_if_fresh(q, now)),
                        ("parity", parity)):
            if px:
                return px, src
        return None, "none"
    mid = _quote_mid_if_fresh(q, now)
    if mid:
        return mid, "bid_ask_mid"
    ts = await _timesale_price(client, sym, now)
    if ts:
        return ts, "timesales"
    # No parity outside the regular session: pre-market option quotes are often
    # last night's, so parity would be the same stale-strike bug by another route.
    return None, "none"


def strike_too_far(spot: float, contracts: list[dict], side: str, strike: float) -> bool:
    """A single-leg strike more than ONE listed strike away from the live
    price (the strike nearest to spot ±1) — the Reflex entry rule."""
    grid = teng._grid(contracts, side)
    if not grid or strike not in grid:
        return True
    near = min(range(len(grid)), key=lambda i: abs(grid[i] - spot))
    return abs(grid.index(strike) - near) > 1


# ── max $ per Reflex contract ──────────────────────────────────────────────────
# Fails CLOSED: a failed read never loosens the cap. An account whose override
# can't be read uses its last value read OK, else the entry is refused; a failed
# global read keeps the last good value, else the entry is refused.
_CAP_CACHE: dict = {"t": 0.0, "global": None}
_CAP_BOUNDS = (0.01, 10_000_000)


async def _global_reflex_cap() -> float | None:
    now = time.time()
    if _CAP_CACHE["global"] is not None and now - _CAP_CACHE["t"] <= _HOURS_TTL:
        return float(_CAP_CACHE["global"])
    try:
        rows = await supabase_admin.select_many("app_config", select="value",
                                                filters={"key": "eq.torque_reflex_max_trade_usd"})
    except Exception as e:
        log.warning("reflex cap: app_config read failed: %s", e)
        rows = None
    if rows is None:                                   # read failed: last good, never a default
        return float(_CAP_CACHE["global"]) if _CAP_CACHE["global"] is not None else None
    val = _pct_or_none(rows[0].get("value"), *_CAP_BOUNDS) if rows else None
    g = val or float(get_settings().torque_reflex_max_trade_usd)
    _CAP_CACHE.update(t=now, **{"global": g})
    return g


_ACCOUNT_ROW_LKG: dict[str, dict] = {}   # last-known-good torque_account_settings row ({} = none)


async def _account_row(account_key: str) -> dict | None:
    """This account's torque_account_settings row ({} if it has none). On a
    failed read, the last row read OK is reused ONLY when it says Reflex is
    off (reusing an "on" could mask a switch-off made on another device);
    otherwise None — callers refuse (fail closed)."""
    try:
        row = await supabase_admin.get_account_settings(account_key)
    except Exception as e:
        log.warning("account settings read failed for %s: %s", account_key, e)
        row = None
    if row is None:
        lkg = _ACCOUNT_ROW_LKG.get(account_key)
        return dict(lkg) if lkg is not None and lkg.get("reflex_enabled") is False else None
    _ACCOUNT_ROW_LKG[account_key] = dict(row)
    return dict(row)


async def _reflex_trade_cap(account_key: str, row: dict | None = None) -> float | None:
    """Max cost of one Reflex entry for this broker account: its
    torque_account_settings value, else app_config torque_reflex_max_trade_usd,
    else the TORQUE_REFLEX_MAX_TRADE_USD setting (500). None = can't be
    determined safely → the caller refuses the entry."""
    if row is None:
        row = await _account_row(account_key)
    if row is None:
        return None
    acct = _pct_or_none(row.get("reflex_max_trade_usd"), *_CAP_BOUNDS)
    if acct:
        return float(acct)
    return await _global_reflex_cap()


# ── Reflex strength sizing (docs/torque_spec.md "Strength sizing…", step 1) ────────
# Fails SMALL: an unreadable global falls back to the last good value, else
# strong sizing is off for that entry (normal size) — a read failure can only
# make Torque trade smaller, never bigger.
_SIZING_CACHE: dict = {"t": 0.0, "v": None}
_QTY_BOUNDS = (1, 20)


def _int_in(v, lo: int, hi: int) -> int | None:
    try:
        if isinstance(v, bool):
            return None
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f == int(f) and lo <= f <= hi else None


def _conf_in(v) -> float | None:
    try:
        if isinstance(v, bool):
            return None
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if 0.0 <= f <= 1.0 else None


async def _global_reflex_sizing() -> dict | None:
    """{"qty_normal": int|None, "qty_strong": int|None, "min_conf": float} from
    app_config (60 s cache), else the config defaults. None = couldn't read and
    nothing known."""
    now = time.time()
    if _SIZING_CACHE["v"] is not None and now - _SIZING_CACHE["t"] <= _HOURS_TTL:
        return dict(_SIZING_CACHE["v"])
    try:
        rows = await supabase_admin.select_many(
            "app_config", select="key,value",
            filters={"key": "in.(torque_reflex_signal_quantity,torque_reflex_qty_strong,"
                            "torque_reflex_strong_min_conf)"})
    except Exception as e:
        log.warning("reflex sizing: app_config read failed: %s", e)
        rows = None
    if rows is None:
        return dict(_SIZING_CACHE["v"]) if _SIZING_CACHE["v"] is not None else None
    kv = {r.get("key"): r.get("value") for r in rows}
    st = get_settings()
    qn = _int_in(kv.get("torque_reflex_signal_quantity"), *_QTY_BOUNDS)
    qs = _int_in(kv.get("torque_reflex_qty_strong"), *_QTY_BOUNDS)
    mc = _conf_in(kv.get("torque_reflex_strong_min_conf"))
    v = {"qty_normal": qn,                     # None → the caller's REFLEX_SIGNAL_QUANTITY
         "qty_strong": qs if qs is not None else st.reflex_qty_strong,
         "min_conf": mc if mc is not None else float(st.reflex_strong_min_conf)}
    _SIZING_CACHE.update(t=now, v=v)
    return dict(v)


def _is_strong(strength, min_conf: float) -> bool:
    """level=strong, confidence ≥ min_conf, and the brains not disagreeing.
    Anything missing or malformed → not strong."""
    if not isinstance(strength, dict):
        return False
    if str(strength.get("level") or "").lower() != "strong":
        return False
    conf = _conf_in(strength.get("confidence"))
    if conf is None or conf < min_conf:
        return False
    return strength.get("brains_agree") is not False


async def _reflex_entry_size(row: dict, strength, base_qty: int) -> tuple[int, str]:
    """(contracts, why) for one Reflex entry on this account. Normal = the
    account's reflex_qty_normal, else app_config torque_reflex_signal_quantity,
    else base_qty (the REFLEX_SIGNAL_QUANTITY setting); strong = the account's
    reflex_qty_strong, else the global, else normal."""
    g = await _global_reflex_sizing()
    normal = (_int_in(row.get("reflex_qty_normal"), *_QTY_BOUNDS)
              or (g or {}).get("qty_normal") or int(base_qty))
    if not isinstance(strength, dict):
        return normal, "normal"
    if g is None:
        return normal, "normal (sizing settings unreadable)"
    min_conf = _conf_in(row.get("reflex_strong_min_conf"))
    min_conf = g["min_conf"] if min_conf is None else min_conf
    if not _is_strong(strength, min_conf):
        return normal, "normal"
    strong = _int_in(row.get("reflex_qty_strong"), *_QTY_BOUNDS) or g.get("qty_strong") or normal
    return int(strong), "strong"


def _account_reflex_exits(row: dict | None) -> tuple[float | None, float | None]:
    """This account's Reflex (stop %, take-profit %) override for every ticker —
    torque_account_settings.reflex_stop_loss_pct / reflex_close_target_pct;
    None = no override (the ticker's defaults apply). Regular session only."""
    row = row or {}
    return (_pct_or_none(row.get("reflex_stop_loss_pct"), 1, 99),
            _pct_or_none(row.get("reflex_close_target_pct"), 1, 500))


_REFLEX_EXITS_LKG: dict[str, tuple[float | None, float | None]] = {}


async def account_reflex_exits(account_key: str) -> tuple[float | None, float | None]:
    """The guardian's read of an account's Reflex exit override: a failed read
    reuses the last value read OK (so a blip never moves a position's stop),
    else no override."""
    try:
        row = await supabase_admin.get_account_settings(account_key)
    except Exception as e:
        log.warning("reflex exits: account settings read failed for %s: %s", account_key, e)
        row = None
    if row is None:
        return _REFLEX_EXITS_LKG.get(account_key, (None, None))
    vals = _account_reflex_exits(row)
    _REFLEX_EXITS_LKG[account_key] = vals
    return vals


_REFLEX_SL_LKG: dict[str, bool] = {}


async def account_reflex_sl_on(account_key: str) -> bool:
    """The guardian's read of the account's REFLEX SL switch. Fails SAFE: a
    failed read reuses the last value read OK, else ON (stops enforced)."""
    try:
        row = await supabase_admin.get_account_settings(account_key)
    except Exception as e:
        log.warning("reflex sl switch: account settings read failed for %s: %s", account_key, e)
        row = None
    if row is None:
        return _REFLEX_SL_LKG.get(account_key, True)
    on = row.get("reflex_sl_enabled") is not False
    _REFLEX_SL_LKG[account_key] = on
    return on


async def _independent_price(client, sym: str) -> tuple[float | None, str]:
    """A fresh price fetched NOW, independent of the build's cached spot: the
    fresh bid/ask mid, else the newest time & sales bar. Never Yahoo, last or
    parity."""
    now = time.time()
    try:
        q = await client.stock_quote(sym)
    except Exception:
        q = {}
    mid = _quote_mid_if_fresh(q or {}, now)
    if mid:
        return mid, "bid_ask_mid"
    ts = await _timesale_price(client, sym, now)
    return (ts, "timesales") if ts else (None, "none")


async def _strike_too_far(request, symbol: str, build: dict) -> str | None:
    """Reflex single-leg guard, checked against an INDEPENDENT fresh price (the
    build's spot can't check itself). No fresh reference → refuse."""
    legs = build.get("legs") or []
    if len(legs) != 1:
        return None
    lg = legs[0]
    client = _client(request)
    ref, src = await _independent_price(client, symbol.upper())
    if not ref:
        return f"no fresh {symbol.upper()} price to verify the strike against — not placed"
    _spot, _exp, contracts = await _get_chain(client, symbol)
    if strike_too_far(ref, contracts, lg.get("side"), lg.get("strike")):
        return (f"strike {lg.get('strike')} is more than one strike from the live price "
                f"{ref} ({src}) — not placed")
    return None


async def _get_chain(client, symbol: str, *, display: bool = False) -> tuple[float, str, list[dict]]:
    """Return (spot, expiration, normalized_contracts), at most `_CHAIN_TTL` old —
    or, with `display=True` (what the page shows), up to the shared feed's refresh
    interval, which also keeps the ticker refreshing while the page is asking."""
    sym = symbol.upper()
    now = time.time()
    feed = market_feed.current
    if feed is not None and not feed.serves(client):
        feed = None                        # a user's own sandbox / production connection
    ckey = (getattr(client, "base_url", ""), sym)
    # A user's own connection prices its own orders: it may borrow the feed's copy while that
    # is fresh, but a slow or limited app key must never hold up that account's stop or entry.
    own = feed is not None and not display and not feed.is_own(client)
    # a page's failed reads never block an order's, nor one account's another's
    fkey = (*ckey, display, getattr(client, "token", None) if not display else None)
    max_age = _CHAIN_TTL
    if display and feed is not None:
        max_age = market_feed.REFRESH
        feed.watch(sym)
    client = feed if feed is not None and not own else client
    hit = _CHAIN_CACHE.get(ckey)
    if hit and now - hit[0] < max_age:
        return hit[1], hit[2], hit[3]
    # brief negative cache: serve the last error instead of re-hitting Tradier on
    # every poll during an outage (recovers after _CHAIN_FAIL_TTL).
    fail = _CHAIN_FAIL.get(fkey)
    if fail and now - fail[0] < _CHAIN_FAIL_TTL:
        raise HTTPException(fail[1], fail[2])
    try:
        pulled = now
        if own:
            q, q_at = feed.held(max_age, "quote", sym) or (None, feed.now())
            q = q or await client.stock_quote(sym)
        elif feed is not None:
            q, q_at = await feed.read_quote(sym, max_age)
        else:
            q = await client.stock_quote(sym)
        spot = teng._f(q.get("last") or q.get("close") or q.get("prevclose"))
        exps = (feed.held_expirations(sym) if own else None) or await client.option_expirations(sym)
        cands = teng.expiration_candidates(exps)
        if not cands:
            raise HTTPException(404, f"no listed option expirations for {sym}")
        # Walk forward until an expiration yields a tradeable chain. For tickers
        # with a root allowlist (DJX→DJXW) the monthly 3rd-Friday dates list only
        # the excluded AM-settled root and normalize to []; skip them.
        exp, contracts = None, []
        for cand in cands:
            if own:
                raw, c_at = feed.held(max_age, "chain", sym, str(cand)[:10]) or (None, feed.now())
                raw = raw or await client.options_chain(sym, cand)
            elif feed is not None:
                raw, c_at = await feed.read_chain(sym, cand, max_age)
            else:
                raw = await client.options_chain(sym, cand)
            if feed is not None:           # stamped with the age of the data actually used
                pulled = time.time() - (feed.now() - min(q_at, c_at))
            rows = teng.normalize_chain(raw, sym)
            if rows:
                exp, contracts = cand, rows
                break
        if not contracts:
            raise HTTPException(404, f"no tradeable option chain for {sym} in {cands}")
    except HTTPException as e:
        _CHAIN_FAIL[fkey] = (now, e.status_code, e.detail if isinstance(e.detail, str) else str(e.detail))
        raise
    except Exception as e:
        msg = f"Tradier chain fetch failed for {sym}: {e}"
        _CHAIN_FAIL[fkey] = (now, 502, msg)
        raise HTTPException(502, msg)
    # Spot: the CURRENT price (see _live_spot) — never a stale `last` / prior
    # close. No fresh price at all → refuse rather than build strikes off a guess.
    spot, source = await _live_spot(client, sym, q or {}, contracts)
    if not spot:
        msg = f"no fresh price for {sym} (quote, time & sales and option parity all stale)"
        _CHAIN_FAIL[fkey] = (now, 503, msg)
        raise HTTPException(503, msg)
    _SPOT_SOURCE[sym] = source
    _CHAIN_CACHE[ckey] = (pulled, spot, exp, contracts)
    _CHAIN_FAIL.pop(fkey, None)   # recovered — drop any stale negative-cache entry
    return spot, exp, contracts


def _grid_neighbors(contracts: list[dict], side: str, strike: float, span: int = 6) -> list[float]:
    grid = teng._grid(contracts, side)
    if strike not in grid and grid:
        strike = teng._nearest(grid, strike)
    if strike not in grid:
        return grid[:span]
    i = grid.index(strike)
    return grid[max(0, i - span): i + span + 1]


# ── page + config ──────────────────────────────────────────────────────────
@router.get("/torque")
async def torque_page(request: Request):
    if not _page_authorized(request):
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><title>Torque — locked</title>"
            "<body style='background:#0b0f14;color:#aab7c5;font:15px system-ui;"
            "display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>"
            "<div style='text-align:center'><h2 style='color:#36d399'>Torque is locked</h2>"
            "<p>Append <code>?token=YOUR_ADMIN_TOKEN</code> to the URL to access.</p></div>",
            status_code=401, headers={"Cache-Control": "no-store, max-age=0"})
    if not _HTML_PATH.is_file():
        raise HTTPException(404, f"torque.html not found at {_HTML_PATH}")
    # never cache the page — so UI fixes land on a normal reload, not only a
    # hard refresh.
    return FileResponse(str(_HTML_PATH), media_type="text/html",
                        headers={"Cache-Control": "no-store, max-age=0"})


@router.get("/torque/assets/{name}")
async def torque_asset(name: str):
    """Serve the logo / favicon from market/backend/ui/assets."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "", name)
    f = _ASSETS_DIR / safe
    if not safe or not f.is_file():
        raise HTTPException(404, "asset not found")
    media = "image/svg+xml" if safe.endswith(".svg") else "application/octet-stream"
    return FileResponse(str(f), media_type=media, headers={"Cache-Control": "max-age=3600"})


@router.get("/torque/config", dependencies=_GATE)
async def torque_cfg():
    settings = get_settings()
    return {
        "tickers": tcfg.tickers(),
        # False until public.torque_tickers_setup has been read once — an empty
        # ticker list with this false means the database is unreachable.
        "tickers_loaded": tcfg.ticker_setup_loaded(),
        "default_strategy": tcfg.default_strategy(),
        "strategies": tcfg.strategy_list(),
        "close_target_pct": tcfg.DEFAULT_CLOSE_TARGET_PCT,
        # Per-ticker {default,min} auto-close profit targets. `min` is a hard
        # floor the server clamps up to (wide-spread names like DJX cannot be
        # closed at the global 30% default) — the UI should prefill `default`
        # and refuse to submit below `min`.
        "close_targets": tcfg.close_targets_map(),
        "reflex_alert": {"style": _alert_style(), "volume": get_settings().torque_reflex_alert_volume},
        # Per-ticker stop-loss default — DJX 50%, everyone else 30% globally.
        # See stop_loss_defaults_map()'s docstring for why the UI needs this
        # rather than just always sending a flat 30%.
        "stop_loss_defaults": tcfg.stop_loss_defaults_map(),
        # Per-ticker Counter Read noise floor — below this, both compared sides'
        # mids being under it means the reading is 0DTE-close penny noise, not a
        # real richness signal, so the UI suppresses it (see Counter Read docs).
        "richness_floors": tcfg.richness_floors_map(),
        # Per-ticker price step: {tick, tick_above_3} — tick_above_3 (when set)
        # applies at prices >= $3 (penny pilot). Drives the page's price inputs.
        "ticks": tcfg.ticks_map(),
        "env": settings.tradier_env,
        "mode": settings.tradier_mode,
        "devmode": bool(getattr(settings, "devmode", False)),
        "version": TORQUE_VERSION,
    }


@router.get("/torque/clock", dependencies=_GATE)
async def torque_clock(request: Request):
    """Authoritative market-open flag from Tradier's own market calendar —
    handles holidays and early closes exactly, no hardcoded calendar and no
    external (Yahoo) dependency. Cached ~30s for the open/closed instant
    check (cheap — a local time comparison, no network call); the underlying
    calendar itself is cached for the whole month (see _tradier_calendar_days
    — about one Tradier call a day, not one per poll). `open` is None
    (unknown) only if the calendar fetch has never once succeeded, so the
    client falls back to its own weekday+time gate."""
    now = time.time()
    # serve cache while fresh — a good read for _MKT_OK_TTL, a failed one (open
    # still None) for the shorter _MKT_FAIL_TTL so a sustained outage is
    # shielded, not spammed.
    ttl = _MKT_OK_TTL if _MKT_CACHE["open"] is not None else _MKT_FAIL_TTL
    if not (_MKT_CACHE["t"] and now - _MKT_CACHE["t"] < ttl):
        st, is_open, session = await _torque_session(_client(request))
        _MKT_CACHE.update(t=now, state=st, open=is_open, session=session)
    (h_start, h_end), ext = await torque_hours()
    return {"market_state": _MKT_CACHE["state"], "open": _MKT_CACHE["open"],
            "session": _MKT_CACHE.get("session"), "trading_hours": f"{h_start}-{h_end}",
            "extended_tickers": sorted(ext)}


# ── analysis ───────────────────────────────────────────────────────────────
@router.get("/torque/analyze/{symbol}", dependencies=_GATE)
async def torque_analyze(symbol: str, request: Request):
    client = _client(request)
    symbol = _require_tradeable_ticker(symbol)
    spot, exp, contracts = await _get_chain(client, symbol, display=True)
    result = teng.analyze(spot, contracts)
    result["symbol"] = symbol.upper()
    result["expiration"] = exp
    return result


def _require_tradeable_ticker(symbol: str | None) -> str:
    """Gate for anything that starts a NEW entry (build / price / place).

    Every per-ticker safety rule — DJX's forced limit orders, mandatory
    auto-close and 45% floor, its 50% stop default and penny step — now comes
    from torque_tickers_setup. Without the setup loaded (or for a ticker with
    no enabled row) those rules would silently fall back to permissive
    defaults, so new entries are refused instead: 503 while the setup hasn't
    loaded, 400 for a ticker that isn't configured. Exits, cancels and modifies
    on existing positions don't go through here and keep working."""
    if not tcfg.ticker_setup_loaded():
        raise HTTPException(503, ("Torque's ticker setup hasn't loaded yet (database unreachable) — "
                                  "new orders are refused until it does, so no ticker trades "
                                  "without its own safety rules."))
    sym = (symbol or "").upper()
    if sym not in tcfg.tickers():
        raise HTTPException(400, f"{sym or 'that symbol'} is not a configured Torque ticker")
    return sym


# ── build (auto-fill legs) ─────────────────────────────────────────────────
class BuildRequest(BaseModel):
    symbol: str
    strategy: str
    adjustments: dict[str, int] = Field(default_factory=dict)
    anchor_spot: float | None = None   # Lock Strikes: derive strikes from this frozen spot instead of live
    first_otm: bool = False            # Reflex: single legs take the first out-of-the-money strike
    _for_order: bool = PrivateAttr(default=False)   # built to place an order now: execution-fresh prices


@router.post("/torque/build", dependencies=_GATE)
async def torque_build(req: BuildRequest, request: Request):
    _require_tradeable_ticker(req.symbol)
    if req.strategy not in tcfg.STRATEGY_DEFS:
        raise HTTPException(400, f"unknown strategy {req.strategy!r}")
    client = _client(request)
    spot, exp, contracts = await _get_chain(client, req.symbol, display=not req._for_order)
    # Lock Strikes: when the client sends a frozen anchor spot, derive the strikes
    # from THAT (so they stop re-centering as price moves). Prices still come from
    # the live chain below, so premiums keep updating for the locked strikes.
    anchor = req.anchor_spot if (req.anchor_spot and req.anchor_spot > 0) else spot
    struct = teng.build_structure(anchor, contracts, req.symbol, req.strategy, req.adjustments,
                                  first_otm=req.first_otm)
    px_map = {c["symbol"]: c for c in contracts if c.get("symbol")}
    price = teng.price_structure(struct["legs"], px_map)
    tick = struct["rule"]["tick"]          # TickSize — keep it, never float() it
    # attach steppable grid neighbors per leg
    for lg in struct["legs"]:
        lg["grid"] = _grid_neighbors(contracts, lg["side"], lg["strike"])
    missing = [lg["role"] for lg in struct["legs"] if not lg.get("symbol")]
    # Relative-richness read: also price the natural opposite structure (own
    # independently-configured strikes, not a mirror at the same strikes — see
    # COUNTER_STRATEGY) off this SAME already-fetched chain/anchor, so both
    # sides are guaranteed from one consistent snapshot instead of two calls
    # that could straddle a spot tick. Best-effort: any failure here must never
    # break the primary build the user is actually trying to place.
    counter = None
    counter_key = tcfg.COUNTER_STRATEGY.get(req.strategy)
    if counter_key:
        try:
            c_struct = teng.build_structure(anchor, contracts, req.symbol, counter_key, {})
            c_price = teng.price_structure(c_struct["legs"], px_map)
            counter = {
                "strategy": counter_key, "name": c_struct["name"], "type": c_struct["type"],
                "legs": c_struct["legs"], "price": c_price,
            }
        except Exception:
            log.warning("counter build failed for %s -> %s", req.strategy, counter_key, exc_info=True)
    return {
        "symbol": req.symbol.upper(), "expiration": exp, "spot": spot,
        "strategy": req.strategy, "name": struct["name"], "type": struct["type"],
        "legs": struct["legs"], "price": price, "tick": tick,
        "tick_above_3": getattr(tick, "above", None),
        "suggested_limit": teng.suggested_limit(price, tick),
        "missing_legs": missing,
        "counter": counter,
    }


# ── live price ─────────────────────────────────────────────────────────────
class PriceRequest(BaseModel):
    legs: list[dict]            # [{symbol, action, quantity, side, strike, role}]
    symbol: str | None = None   # underlying (optional; recovered from legs if absent)
    strategy: str | None = None # optional; only used to resolve `tick`


@router.post("/torque/price", dependencies=_GATE)
async def torque_price(req: PriceRequest, request: Request):
    client = _client(request)
    syms = [l.get("symbol") for l in req.legs if l.get("symbol")]
    if not syms:
        raise HTTPException(400, "no leg symbols")
    # Price straight from the (deduped, live-root) chain — the SAME source as
    # /torque/build — so the displayed net never disagrees with the legs and
    # can't drop a leg the way a separate /markets/quotes call can. The symbol
    # in each leg is the chain's canonical OCC, so it always matches.
    sym = (req.symbol or _underlying_from_legs(req.legs))
    if not sym:
        raise HTTPException(400, "cannot determine underlying for pricing")
    sym = _require_tradeable_ticker(sym)
    _, _, contracts = await _get_chain(client, sym, display=True)
    px = {c["symbol"]: c for c in contracts if c.get("symbol")}
    out = teng.price_structure(req.legs, px)

    # Cost-of-crossing, surfaced so the Send button can label what you ACTUALLY
    # pay vs fair value. `cross_cost` is not a fee — it's the amount you overpay
    # (debit) or under-collect (credit) by taking the marketable price instead of
    # the mid. It shows up as an instant unrealized loss, never as a line item.
    sp = teng.package_spread_pct(out)
    out["package_spread_pct"] = round(sp, 2) if sp is not None else None
    out["market_orders_allowed"] = tcfg.market_orders_allowed(sym)
    out["auto_close_required"] = tcfg.close_target_required(sym)
    out["untradeable"] = bool(sp is not None and sp > tcfg.max_spread_pct(sym))
    if out.get("complete"):
        if out["type"] == "credit":
            out["marketable_price"] = out["abs_bid"]          # you receive the bid
            out["cross_cost"] = round(abs(out["abs_mid"] - out["abs_bid"]), 4)
        else:
            out["marketable_price"] = out["abs_ask"]          # you pay the ask
            out["cross_cost"] = round(abs(out["abs_ask"] - out["abs_mid"]), 4)
    else:
        out["marketable_price"] = out["cross_cost"] = None

    # LIVE auto-close floor — the same number /torque/place will clamp to, so the
    # UI's min never disagrees with the server's.
    floor = tcfg.close_target_min(sym)
    if tcfg.close_target_spread_scaled(sym) and sp is not None:
        floor = max(floor, sp)
    out["min_close_target_pct"] = round(min(floor, 500.0), 2)

    # PRE-CALCULATED close economics. The entry fill isn't known yet, so both
    # scenarios are shown: filling passively at the mid, and crossing to the
    # marketable price. Both fold in the round-trip commission (per contract PER
    # LEG, open + close), so `breakeven_*` is the price at which the trade nets
    # exactly zero and `close_target_*` is the price that nets the floor %.
    # `tick` is a per-ticker property of the merged rule, identical across
    # strategies, so any strategy resolves it. Fall back if the name is unknown.
    try:
        tick = tcfg.ticker_rule(sym, req.strategy or "long_call")["tick"]
    except KeyError:
        tick = tcfg.ticker_rule(sym, "long_call")["tick"]
    fee = tcfg.fee_per_contract(sym)
    nlegs = len(req.legs)
    out["fee_per_contract"] = fee
    out["round_trip_fee"] = round(teng.round_trip_fee_price(fee, nlegs), 4)
    out["tick"] = tick
    out["tick_above_3"] = getattr(tick, "above", None)
    if out.get("complete") and out.get("abs_mid"):
        kw = {"legs": nlegs, "fee_per_contract": fee}
        t = out["type"]
        for label, entry in (("at_mid", out["abs_mid"]), ("at_market", out["marketable_price"])):
            if entry is None:
                continue
            out[f"breakeven_{label}"] = teng.breakeven_close_price(entry, t, tick, **kw)
            out[f"close_target_{label}"] = teng.close_target_price(
                entry, t, out["min_close_target_pct"], tick, **kw)
    return out


def _underlying_from_legs(legs: list[dict]) -> str | None:
    """Recover the root underlying (NDX, SPX…) from a leg's OCC symbol."""
    for l in legs:
        s = l.get("symbol") or ""
        m = re.match(r"^([A-Z]+?)\d{6}[CP]\d{8}$", s)
        if m:
            root = m.group(1)
            # strip the weekly/PM suffix variants back to the base underlying
            for base in tcfg.known_tickers():
                if root == base or root.startswith(base):
                    return base
            return root
    return None


# ── place (entry + confirm + auto-close) ───────────────────────────────────
class PlaceRequest(BaseModel):
    symbol: str
    strategy: str
    legs: list[dict]
    order_type: str                       # "market" | "limit"
    limit_price: float | None = None
    duration: str = "day"
    quantity: int = Field(default=1, ge=1, le=50)
    # Reflex only (tag_prefix torqueNews…): the signal's strength block. place()
    # sizes the entry from it and this account's settings, replacing quantity.
    reflex_strength: dict | None = None
    _signal_id: str | None = PrivateAttr(default=None)     # the Reflex signal this entry belongs to
    _reflex_size: str | None = PrivateAttr(default=None)   # set by place(): "strong" / "normal" …
    auto_close: bool = False
    close_target_pct: float = Field(default=tcfg.DEFAULT_CLOSE_TARGET_PCT, ge=1, le=500)
    # None → use the ticker's configured default (30% globally, DJX 50%).
    # 0 → explicitly disable. ge=0 (not 1) so 0 actually passes validation instead
    # of being rejected before it ever reaches the "0 is falsy -> no stop" check.
    stop_loss_pct: float | None = Field(default=None, ge=0, le=99)
    spread_type: str | None = None        # "debit"|"credit" (net direction of the entry)
    confirm: bool = False
    dry_run: bool = False                 # preview-only: validate entry+close, place nothing
    account_id: str | None = None
    # Entry tag prefix — default "torque" for every normal UI-placed order.
    # Internal callers (e.g. the Reflex webhook) override this so their
    # orders are visibly distinguishable in the orders/history table and can
    # be detected client-side (for the sound alert) without special-casing
    # the execution path itself.
    tag_prefix: str = "torque"


def _single_option_payload(*, symbol, leg, otype, price, duration, preview, tag, side_override=None):
    p = {
        "class": "option", "symbol": symbol.upper(),
        "option_symbol": leg["symbol"],
        "side": side_override or leg["action"],
        "quantity": str(int(leg["quantity"])),
        "type": "market" if otype == "market" else "limit",
        "duration": duration,
    }
    if otype != "market":
        p["price"] = f"{float(price):.2f}"
    if preview:
        p["preview"] = "true"
    if tag:
        clean = re.sub(r"[^a-zA-Z0-9]", "", tag)[:30]
        if clean:
            p["tag"] = clean
    return p


def _multileg_close_type(entry_type: str) -> str:
    # closing a debit spread is a credit (you sell to close); vice-versa
    return "credit" if entry_type == "debit" else "debit"


def _is_rejected(order: dict) -> tuple[bool, str]:
    if not order:
        return True, "empty Tradier response"
    if order.get("errors"):
        errs = order["errors"].get("error") if isinstance(order["errors"], dict) else order["errors"]
        return True, f"errors: {errs}"
    st = str(order.get("status") or "").lower()
    if st == "rejected" or order.get("result") is False:
        return True, order.get("reason_description") or "rejected"
    return False, ""


async def _poll_fill(client, account_id, order_id, timeout=None, interval=None) -> dict:
    """Poll until the order reaches a terminal state or timeout. Returns the
    last order dict seen."""
    timeout = _POLL_TIMEOUT if timeout is None else timeout
    interval = _POLL_INTERVAL if interval is None else interval
    terminal = {"filled", "rejected", "canceled", "expired", "error"}
    last: dict = {}
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            last = await client.get_order(account_id, order_id)
        except Exception as e:
            log.warning("poll get_order failed: %s", e)
            await asyncio.sleep(interval)
            continue
        st = str(last.get("status") or "").lower()
        if st in terminal:
            return last
        await asyncio.sleep(interval)
    return last


async def _submit(client, account_id, payload) -> dict:
    resp = await client.place_order(account_id, payload)
    order = resp.get("order") or resp
    p = payload or {}
    txn("order submitted", account=account_id, cls=p.get("class"), symbol=p.get("symbol"),
        option=p.get("option_symbol") or p.get("option_symbol[0]"),
        side=p.get("side") or p.get("side[0]"), type=p.get("type"),
        qty=p.get("quantity") or p.get("quantity[0]"), price=p.get("price"), tag=p.get("tag"),
        order_id=order.get("id"), status=order.get("status"),
        errors=(order.get("errors") or None))
    return order


async def _place_webull(req: PlaceRequest, client, account_id: str, legs: list[dict]) -> dict:
    """Entry-only placement through a per-user Webull connection.

    Torque's auto-close is app-managed: place → poll until FILLED → place the
    close. WebullClient has no order-status surface (no get_order), so we cannot
    confirm the entry filled. Placing the entry anyway and *hoping* would either
    (a) never place the close, or (b) place a naked close against an unfilled
    entry. Both are worse than refusing, so auto_close is rejected up front —
    the user can still place the entry and close manually.

    Webull has no OTO/OCO bracket in this SDK surface either, so the single-leg
    fast path doesn't apply.
    """
    from ..webull_client import WebullError
    from ..webull_order_builder import build_webull_option_order

    if req.auto_close:
        raise HTTPException(501, (
            "auto-close is not available for Webull connections yet — it needs order-status "
            "polling, which the Webull client does not expose. Place with auto_close=false "
            "and close manually, or connect Tradier."))

    expiration = next((e for e in (_expiration_from_occ(l.get("symbol")) for l in legs) if e), None)
    if not expiration:
        raise HTTPException(400, "could not recover the expiration from the leg symbols")

    sdef = tcfg.STRATEGY_DEFS.get(req.strategy, {})
    entry_type = (sdef.get("type") or req.spread_type or "debit").lower()
    order_type = "market" if req.order_type.lower() == "market" else entry_type

    try:
        orders = build_webull_option_order(
            strategy=req.strategy,
            legs=teng.legs_to_order_legs(legs, req.quantity),
            expiration=expiration,
            underlying=req.symbol.upper(),
            quantity=int(req.quantity),
            order_type=order_type,
            limit_price=req.limit_price,
        )
    except ValueError as e:
        raise HTTPException(400, f"could not build Webull order: {e}")

    try:
        # Always preview first — the option_strategy enum mapping is best-effort,
        # so Webull validates the payload before anything goes live.
        preview = await client.preview_option(account_id, orders)
        if req.dry_run:
            return {"mode": "dry_run", "broker": "webull", "account_id": account_id,
                    "entry_ok": True, "entry_preview": preview, "payload": orders,
                    "expiration": expiration, "auto_close": False}
        placed = await client.place_option(account_id, orders)
    except WebullError as e:
        raise HTTPException(502, str(e))

    return {"mode": "entry_only", "broker": "webull", "account_id": account_id,
            "entry": placed, "entry_preview": preview, "payload": orders,
            "expiration": expiration, "rejected": False, "reason": "",
            "auto_close": False, "close": None, "close_placed": False}


@router.post("/torque/place", dependencies=_GATE)
async def torque_place(req: PlaceRequest, request: Request,
                       user: dict = Depends(get_current_user)):
    if not req.confirm and not req.dry_run:
        raise HTTPException(400, "place requires confirm=true (or dry_run=true to preview only)")
    _require_tradeable_ticker(req.symbol)
    legs = req.legs
    if not legs or any(not l.get("symbol") for l in legs):
        raise HTTPException(400, "every leg needs a resolved symbol (call /torque/build first)")
    is_single = len(legs) == 1
    otype = req.order_type.lower()
    if otype not in ("market", "limit"):
        raise HTTPException(400, "order_type must be 'market' or 'limit'")
    in_ext = await _in_extended_session(_client(request))
    ext_exits = None
    if in_ext:
        if req.symbol.upper() not in (await torque_hours())[1]:
            raise HTTPException(400, f"{req.symbol.upper()} options don't trade in extended hours")
        if otype == "market":
            raise HTTPException(400, "market orders aren't accepted in the extended session — use a limit")
        # Extended-hours exits are Torque's, not the page's: always armed, at
        # the extended stop / target (ticker row, else global, else default).
        ext_exits = await ext_exit_pcts(req.symbol)
        req.stop_loss_pct, req.close_target_pct = ext_exits
        req.auto_close = True
    if otype == "limit" and req.limit_price is None:
        raise HTTPException(400, "limit order needs limit_price")
    if otype == "market" and not tcfg.market_orders_allowed(req.symbol):
        raise HTTPException(400, (
            f"market orders are disabled for {req.symbol.upper()} — its book is too wide "
            f"(the ask can be ~2x the mid). Use a limit order so you see the fill price."))
    if otype == "limit" and req.limit_price is not None:
        # Snap a typed price to the ticker's legal increment AT that price
        # (penny pilot: $0.01 below $3, $0.05 at/above) — the broker rejects an
        # off-increment limit anyway. An already-legal price is unchanged.
        snapped = teng.round_to_tick(float(req.limit_price),
                                     tcfg.structure_tick(req.symbol, single=len(legs) == 1))
        if snapped > 0:
            req.limit_price = snapped

    # Auto-close target floor. A target below the package's OWN bid/ask width
    # prices the close order inside the spread, so it can never fill and the
    # position sits open to expiry. The floor is therefore the greater of the
    # per-ticker static minimum and the LIVE package spread — static alone is not
    # enough (DJX 0DTE decays to net_mid 0.02 with a 0.16 spread = 800%).
    # Best-effort: a chain hiccup must not block an order, so fall back to static.
    # Auto-close is MANDATORY on some tickers (DJX): the exit may be re-priced but
    # never disarmed. Reject rather than silently coercing — auto_close=true places
    # a second real order, and no caller should get one they didn't ask for.
    if tcfg.close_target_required(req.symbol) and not req.auto_close:
        raise HTTPException(400, (
            f"auto-close is mandatory for {req.symbol.upper()} — its spread is too wide to "
            f"leave a position without a resting exit. Raise close_target_pct if you want a "
            f"wider target, but it cannot be disabled."))

    close_floor = tcfg.close_target_min(req.symbol)
    live_spread_pct = None
    spread_warning = None
    if tcfg.close_target_spread_scaled(req.symbol):
        try:
            _, _, _contracts = await _get_chain(_client(request), req.symbol)
            _px = teng.price_structure(legs, {c["symbol"]: c for c in _contracts})
            live_spread_pct = teng.package_spread_pct(_px)
        except Exception:
            live_spread_pct = None
        if live_spread_pct is not None and live_spread_pct > tcfg.max_spread_pct(req.symbol):
            if req.auto_close:
                # Can't arm an exit that provably cannot fill. Where auto-close is
                # mandatory that also means the ENTRY is refused: no exit, no trade.
                tail = ("Widen the spread or pick a further expiration."
                        if tcfg.close_target_required(req.symbol)
                        else "Widen the spread, pick a further expiration, or place without auto_close.")
                raise HTTPException(400, (
                    f"{req.symbol.upper()} {req.strategy}: package bid/ask is "
                    f"{live_spread_pct:.0f}% of its mid — no profit target can fill. " + tail))
            # Manual close: the trade is the caller's call — WARN loudly, allow.
            spread_warning = (
                f"package bid/ask is {live_spread_pct:.0f}% of its mid — you pay roughly "
                f"half of that crossing in, and again crossing out. No auto-close is armed.")
        if live_spread_pct is not None and req.auto_close:
            close_floor = max(close_floor, live_spread_pct)
    close_floor = min(close_floor, 500.0)          # PlaceRequest caps at 500
    close_target_clamped = req.close_target_pct < close_floor
    if close_target_clamped:
        req.close_target_pct = round(close_floor, 2)

    # Credit CEILING. A credit buy-to-close at entry*(1-pct) goes non-positive at
    # pct≥~100 — the broker rejects a ≤0 limit and the auto-close silently unarms.
    # Cap pct so the buy-back stays a fillable, positive price, using the entry
    # credit (limit_price) as the fill proxy; the watcher re-derives from the real
    # fill and close_target_price() floors at one tick as a final backstop.
    _sdef = tcfg.STRATEGY_DEFS.get(req.strategy, {})
    _entry_type = (_sdef.get("type") or req.spread_type or "debit").lower()
    if req.auto_close and _entry_type == "credit" and req.limit_price:
        _tick = tcfg.ticker_rule(req.symbol, req.strategy)["tick"]
        ceil = teng.max_credit_pct(abs(float(req.limit_price)), _tick, **_fee_kw(req.symbol, legs))
        if req.close_target_pct > ceil:
            req.close_target_pct = ceil
            close_target_clamped = True

    # Stop-loss: explicit value wins, else the ticker default (DJX 50%). The stop
    # needs the background watcher, so a stop alone is enough to arm one.
    stop_pct = req.stop_loss_pct if req.stop_loss_pct is not None else tcfg.stop_loss_default(req.symbol)

    # Resolve the broker AFTER input validation so a malformed request never
    # opens a per-user client. Entitled users trade their OWN connection; the
    # admin/dev path uses the house account.
    broker, client, account_id, per_user = await _resolve_torque_broker(request, user, req.account_id)
    handed_off = False    # set True once the background watcher owns the client

    if broker == "webull":
        try:
            return await _place_webull(req, client, account_id, legs)
        finally:
            if per_user:
                await client.close()

    entry_lock, entry_lock_held = None, False   # held only once OUR acquire() returned
    try:
        if req.confirm and not req.dry_run:
            # One at a time per account + ticker + direction: the "already have
            # a trade?" check and the entry are one step, so two signals a few
            # ms apart can't both pass the check (2026-12-11 14:21:14 SPY: 19 ms).
            entry_lock = _entry_lock(account_id, req.symbol, req.strategy)
            if entry_lock is not None:
                await entry_lock.acquire()
                entry_lock_held = True
            block = await _same_direction_block(client, account_id, req.symbol, req.strategy,
                                                signal_id=req._signal_id)
            if block:
                raise HTTPException(409, block)
        if req.confirm and not req.dry_run and str(req.tag_prefix or "").startswith("torqueNews"):
            # Reflex only: refuse an entry that would cost more than the cap
            # (checked on every step-up re-place too, so a chase can't cross it).
            # Fails closed: no limit price / a market order, or an unreadable
            # cap, is refused rather than uncapped.
            if otype != "limit" or req.limit_price is None:
                raise HTTPException(400, "Reflex entries must be limit orders (the trade cap needs a price)")
            akey = guardian.account_key(client, account_id)
            arow = await _account_row(akey)
            if arow is None:
                raise HTTPException(503, "couldn't read this account's Reflex settings — not placed")
            if arow.get("reflex_enabled") is False:
                raise HTTPException(400, "Reflex execution is turned off for this account")
            # This account's own Reflex stop / take-profit (all tickers), from
            # the SAME row as the switch and the cap (a failed read is the 503
            # above, never silently the ticker's). Regular session only — the
            # extended session keeps its extended exits.
            acct_sl, acct_tp = _account_reflex_exits(arow)
            if not ext_exits and (acct_sl or acct_tp):
                if acct_sl:
                    stop_pct = req.stop_loss_pct = float(acct_sl)
                if acct_tp:
                    close_target_clamped = float(acct_tp) < close_floor
                    req.close_target_pct = round(max(float(acct_tp), close_floor), 2)
                txn("reflex exits from account", symbol=req.symbol, account=akey,
                    stop_loss_pct=stop_pct, close_target_pct=req.close_target_pct)
            if arow.get("reflex_sl_enabled") is False:
                # The account's REFLEX SL switch is off: no stop at all — the
                # bracket goes out as entry + take-profit only (OTO), in the
                # regular and the extended session alike.
                stop_pct = req.stop_loss_pct = None
                txn("reflex stop-loss off for account", symbol=req.symbol, account=akey)
            req.quantity, req._reflex_size = await _reflex_entry_size(arow, req.reflex_strength, req.quantity)
            txn("reflex entry sized", symbol=req.symbol, quantity=req.quantity, size=req._reflex_size)
            cap = await _reflex_trade_cap(akey, arow)
            if cap is None:
                raise HTTPException(503, "couldn't read the Reflex trade cap — not placed")
            # The cap is PER CONTRACT (one option = limit × 100), not per order:
            # a 2-contract strong entry may cost up to 2 × cap.
            cost = abs(float(req.limit_price)) * 100.0
            if cost > cap:
                raise HTTPException(400, f"over the ${cap:,.0f} max per Reflex contract (this one ${cost:,.0f})")
        if ext_exits:
            txn("extended-hours exits armed", symbol=req.symbol, strategy=req.strategy,
                stop_pct=ext_exits[0], target_pct=ext_exits[1])
        tick = tcfg.ticker_rule(req.symbol, req.strategy)["tick"]
        # Authoritative: a bull_call is a debit and a long fly is a debit
        # regardless of what a wide live bid/ask momentarily nets to — use the
        # declared type so the auto-close is built in the right direction.
        sdef = tcfg.STRATEGY_DEFS.get(req.strategy, {})
        entry_type = (sdef.get("type") or req.spread_type or "debit").lower()
        tag = f"{req.tag_prefix}{req.strategy}"

        # qty-scaled order legs
        o_legs = teng.legs_to_order_legs(legs, req.quantity)

        def _entry_payload(preview: bool) -> dict:
            if is_single:
                return _single_option_payload(
                    symbol=req.symbol,
                    leg={"symbol": legs[0]["symbol"], "action": legs[0]["action"],
                         "quantity": int(legs[0]["quantity"]) * req.quantity},
                    otype=otype, price=req.limit_price, duration=req.duration,
                    preview=preview, tag=tag)
            ml_type = "market" if otype == "market" else entry_type
            return build_tradier_order_payload(
                account_id=account_id, symbol=req.symbol, legs=o_legs,
                order_type=ml_type, limit_price=req.limit_price, duration=req.duration,
                preview=preview, tag=tag)

        def _close_payload(close_px: float, preview: bool) -> dict:
            if is_single:
                cs = "sell_to_close" if legs[0]["action"].startswith("buy") else "buy_to_close"
                return _single_option_payload(
                    symbol=req.symbol,
                    leg={"symbol": legs[0]["symbol"], "action": cs,
                         "quantity": int(legs[0]["quantity"]) * req.quantity},
                    otype="limit", price=close_px, duration="gtc", preview=preview,
                    tag=f"torqueClose{req.strategy}", side_override=cs)
            c_legs = teng.legs_to_order_legs(teng.build_close_legs(legs), req.quantity)
            return build_tradier_order_payload(
                account_id=account_id, symbol=req.symbol, legs=c_legs,
                order_type=_multileg_close_type(entry_type), limit_price=close_px,
                duration="gtc", preview=preview, tag=f"torqueClose{req.strategy}")

        # ── dry run: preview BOTH the entry and the close, execute nothing ─────
        if req.dry_run:
            entry_prev = await _submit(client, account_id, _entry_payload(True))
            e_rej, e_why = _is_rejected(entry_prev)
            proxy_fill = float(req.limit_price) if req.limit_price else 1.0
            close_px = teng.close_target_price(proxy_fill, entry_type, req.close_target_pct, tick,
                                                **_fee_kw(req.symbol, legs))
            close_prev = await _submit(client, account_id, _close_payload(close_px, True))
            c_rej, c_why = _is_rejected(close_prev)
            # A close preview can't fully validate without the position open yet —
            # Tradier replies "cannot be placed unless closing a long/short position".
            # That confirms the close is a recognized CLOSING order (right format),
            # so treat it as OK-with-caveat rather than a failure.
            unverifiable = c_rej and ("closing a long position" in c_why.lower()
                                      or "closing a short position" in c_why.lower())
            return {
                "mode": "dry_run", "account_id": account_id,
                "entry_ok": not e_rej, "entry_reason": e_why, "entry_preview": entry_prev,
                "close_ok": (not c_rej) or unverifiable,
                "close_format_valid": (not c_rej) or unverifiable,
                "close_needs_position": unverifiable,
                "close_reason": c_why, "close_preview": close_prev,
                "close_target_price": close_px,
                "close_target_pct": req.close_target_pct,
                "close_target_clamped": close_target_clamped,
                "package_spread_pct": live_spread_pct,
                "spread_warning": spread_warning,
            }

        # ── single-leg + limit + auto_close → native broker-held bracket ───────
        # No stop requested → plain 2-leg OTO (entry + profit), unchanged.
        # Stop ALSO requested → try a native 3-leg OTOCO (entry + profit + stop)
        # instead of the app-managed watcher: BOTH exits then live on Tradier's
        # own book, and Tradier's own OCO logic cancels whichever exit doesn't
        # fire — no app-side coordination code needed. Verified against a live
        # Tradier sandbox preview (2026-09-18): plain "oto" flatly rejects a
        # second leg priced below entry ("must be higher than price[0]") — it
        # only understands entry+profit, never a stop — so the stop leg has to
        # ride "otoco" with type=stop_limit specifically, and Tradier enforces a
        # $0.10 minimum gap between the two exit prices. Below that floor (cheap
        # 0DTE premium can land a 30/30 band closer than $0.10 apart) we don't
        # submit a bracket we already know gets rejected — fall through to the
        # app-managed watcher for both exits instead, same as multi-leg spreads.
        if is_single and req.auto_close and otype == "limit":
            close_px = teng.close_target_price(float(req.limit_price), entry_type, req.close_target_pct, tick,
                                                **_fee_kw(req.symbol, legs))
            close_side = "sell_to_close" if legs[0]["action"].startswith("buy") else "buy_to_close"
            qty0 = str(int(legs[0]["quantity"]) * req.quantity)
            leg0 = {
                "symbol[0]": req.symbol.upper(), "option_symbol[0]": legs[0]["symbol"],
                "side[0]": legs[0]["action"], "quantity[0]": qty0,
                "type[0]": "limit", "price[0]": f"{float(req.limit_price):.2f}",
            }
            leg1_profit = {
                "symbol[1]": req.symbol.upper(), "option_symbol[1]": legs[0]["symbol"],
                "side[1]": close_side, "quantity[1]": qty0,
                "type[1]": "limit", "price[1]": f"{close_px:.2f}",
            }
            if not stop_pct:
                oto = {"class": "oto", "duration": req.duration, **leg0, **leg1_profit,
                       "tag": re.sub(r"[^a-zA-Z0-9]", "", tag)[:30]}
                entry = await _submit(client, account_id, oto)
                rej, why = _is_rejected(entry)
                if not rej:
                    _note_entry(account_id, req.symbol, req.strategy, (entry or {}).get("id"), req._signal_id)
                return {
                    "mode": "oto_bracket", "rejected": rej, "reason": why,
                    "entry": entry, "close_target_price": close_px,
                    "account_id": account_id, "auto_close": True,
                }
            stop_trigger, stop_limit = teng.stop_limit_leg_prices(
                float(req.limit_price), entry_type, float(stop_pct), tick, tcfg.STOP_LIMIT_BUFFER_TICKS)
            if abs(close_px - stop_trigger) >= tcfg.OCO_MIN_PRICE_GAP:
                leg2_stop = {
                    "symbol[2]": req.symbol.upper(), "option_symbol[2]": legs[0]["symbol"],
                    "side[2]": close_side, "quantity[2]": qty0,
                    "type[2]": "stop_limit", "stop[2]": f"{stop_trigger:.2f}", "price[2]": f"{stop_limit:.2f}",
                }
                otoco = {"class": "otoco", "duration": req.duration, **leg0, **leg1_profit, **leg2_stop,
                         "tag": re.sub(r"[^a-zA-Z0-9]", "", tag)[:30]}
                entry = await _submit(client, account_id, otoco)
                rej, why = _is_rejected(entry)
                if not rej:
                    _note_entry(account_id, req.symbol, req.strategy, (entry or {}).get("id"), req._signal_id)
                return {
                    "mode": "otoco_bracket", "rejected": rej, "reason": why,
                    "entry": entry, "close_target_price": close_px,
                    "stop_loss_price": stop_trigger, "stop_loss_pct": float(stop_pct),
                    "account_id": account_id, "auto_close": True,
                }
            # gap too narrow for Tradier's OCO rule — fall through to the
            # app-managed watcher below, which owns both exits reactively.

        # ── entry payload (single option or multileg spread) ──────────────────
        if is_single:
            entry_payload = _single_option_payload(
                symbol=req.symbol, leg={"symbol": legs[0]["symbol"], "action": legs[0]["action"],
                                        "quantity": int(legs[0]["quantity"]) * req.quantity},
                otype=otype, price=req.limit_price, duration=req.duration, preview=False, tag=tag)
        else:
            ml_type = "market" if otype == "market" else entry_type
            entry_payload = build_tradier_order_payload(
                account_id=account_id, symbol=req.symbol, legs=o_legs,
                order_type=ml_type, limit_price=req.limit_price, duration=req.duration,
                preview=False, tag=tag)

        entry = await _submit(client, account_id, entry_payload)
        rej, why = _is_rejected(entry)
        order_id = entry.get("id")
        if not rej:
            _note_entry(account_id, req.symbol, req.strategy, order_id, req._signal_id)
        result = {
            "mode": "confirm_then_close", "entry": entry, "order_id": order_id,
            "rejected": rej, "reason": why, "account_id": account_id,
            "auto_close": req.auto_close, "close": None, "close_placed": False,
            "close_target_pct": req.close_target_pct,
            "close_target_clamped": close_target_clamped,
            "package_spread_pct": live_spread_pct,
            "spread_warning": spread_warning,
            "stop_loss_pct": stop_pct,
        }
        if rej or not order_id:
            return result
        if not req.auto_close and not stop_pct:
            return result

        # ── auto-close: watch for the fill in the BACKGROUND, then place the close.
        # We do NOT block the request — a limit entry can fill minutes later, and the
        # old synchronous 30s poll meant a slow fill silently got no close. The
        # watcher polls until the entry fills (or the day ends) and places the close
        # then, retrying if the position isn't settled yet. Progress shows in the
        # orders panel (/torque/orders). For a per-user broker, the watcher takes
        # ownership of the client (it needs it to poll for hours) and closes it.
        est_fill = float(req.limit_price) if req.limit_price else 0.0
        # Only meaningful when a profit-target close will actually be placed. A
        # stop-only watcher (auto_close=false) must not advertise a close target.
        est_close = (teng.close_target_price(est_fill, entry_type, req.close_target_pct, tick,
                                            **_fee_kw(req.symbol, legs))
                     if (est_fill and req.auto_close) else None)
        w = {
            "entry_order_id": str(order_id), "symbol": req.symbol.upper(),
            "strategy": req.strategy, "state": "watching_fill", "entry_status": "open",
            "close_order_id": None, "close_target_price": est_close,
            "close_reason": None, "done": False,
            "stop_loss_pct": stop_pct, "stop_order_id": None, "stop_exit_price": None,
            # Caller identity. _WATCHERS is a process-global store shared across
            # every user hitting this backend, so tag each watcher with the uid
            # that placed it; /torque/orders returns only the caller's own (never
            # sent to the client). dev/admin/supabase all carry a stable "id".
            "uid": user.get("id"),
            # Everything below is otherwise-static context needed to fully
            # reconstruct this watcher after a restart (see
            # _checkpoint_watcher / docs/torque_spec.md "Multi-user order
            # persistence") — not used by the live in-memory watcher itself.
            "per_user": per_user, "account_id": account_id, "legs": legs,
            "is_single": is_single, "entry_type": entry_type, "quantity": req.quantity,
            "tick": tick, "auto_close": req.auto_close, "close_target_pct": req.close_target_pct,
            "floor_pct": close_floor,
        }
        _WATCHERS[str(order_id)] = w
        _checkpoint_watcher(w)
        w["task"] = asyncio.create_task(_watch_and_close(
            client, account_id, str(order_id), w,
            is_single=is_single, legs=legs, symbol=req.symbol, strategy=req.strategy,
            entry_type=entry_type, pct=req.close_target_pct, tick=tick,
            quantity=req.quantity, close_client=per_user,
            floor_pct=close_floor, stop_pct=stop_pct, auto_close=req.auto_close))
        handed_off = True
        result["mode"] = "watching_fill"
        result["watch_id"] = str(order_id)
        result["close_target_price"] = est_close
        result["close_note"] = "auto-close will be placed when the entry fills (watching in background)"
        return result
    finally:
        if entry_lock_held:           # never release a lock another entry holds
            entry_lock.release()
        # Close the per-user client unless the watcher took ownership of it.
        if per_user and not handed_off:
            await client.close()


# ── Reflex ingestion (facades-news-reactor) ────────────────────────────
class ReflexSignalPayload(BaseModel):
    """See ../../docs/torque_spec.md 'Reflex signal ingestion' and the sibling repo's
    docs/torque-integration-proposal.md — this mirrors that payload exactly.

    `state`/`cancels_event_id` are the CANCEL extension: a normal directional
    trigger omits `state` entirely (or sends "confirmed"); `state="cancel"`
    instead names a prior signal (`cancels_event_id`, its `source_event_id`)
    to unwind. `direction`/`confidence` are only required for the former —
    Optional here so a cancel payload doesn't need to fabricate either."""
    source_event_id: str
    headline: str
    category: str | None = None
    symbol: str
    direction: str | None = None            # "bullish" | "bearish" — required unless state="cancel"
    sentiment: str | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    rationale: str | None = None
    tradier_confirmation: dict | None = None
    generated_at: str | None = None
    state: str | None = None                # None/"confirmed" = entry trigger; "cancel" = unwind a prior signal
    cancels_event_id: str | None = None     # required when state="cancel"
    # state="active" nudge (Reflex: is the call building or fading?) — logged, muted
    refers_to_event_id: str | None = None
    trend: str | None = None                # "building" | "fading"
    since_entry: dict | None = None
    # Reflex's per-entry strength block (level, confidence, brains_agree, …) —
    # stored with the signal (news_reactor_signals.payload); not acted on yet.
    strength: dict | None = None
    # Reflex's entry price context (ETF prices around the headline, chase/slip
    # bps, threshold_bps, noise_bps, vol_scale) — stored with the signal; the
    # holding-period rule (facades-news-reactor proposal §D8) isn't built yet.
    price_context: dict | None = None


_REFLEX_DIRECTION_STRATEGY = {"bullish": "long_call", "bearish": "long_put"}
_REFLEX_SIGNAL_TS_WINDOW_SEC = 300   # +/-5min — bounds how long a captured request stays replayable
_REFLEX_SIGNAL_RATE: dict = {"window_start": 0.0, "count": 0}


async def require_reflex_signal_auth(request: Request) -> None:
    """HMAC-signed webhook auth for POST /webhook/news_signal — this endpoint
    places real trades, so it authenticates the CALLER, not just what the
    payload is allowed to do (every other check on this route constrains
    WHAT gets traded; this is the only one that checks WHO is asking).
    Fails CLOSED (401) whenever REFLEX_WEBHOOK_SECRET is unset —
    "unconfigured" must mean "closed," never "open to anyone who can reach
    this host."

    Signature: hex HMAC-SHA256 of "{X-Signal-Timestamp}.{raw body}" using the
    shared secret, in the `X-Signal-Signature` header. The timestamp must be
    within _REFLEX_SIGNAL_TS_WINDOW_SEC of now, so a captured request can't be
    replayed indefinitely — source_event_id idempotency (claim_reflex_signal,
    below) is the second, independent layer against replay, covering both
    the window itself and the sender's own legitimate retries."""
    secret = (get_settings().reflex_webhook_secret or "").strip()
    if not secret:
        raise HTTPException(401, "Reflex webhook not configured")
    ts_header = request.headers.get("X-Signal-Timestamp", "")
    sig_header = request.headers.get("X-Signal-Signature", "")
    try:
        ts = int(ts_header)
    except ValueError:
        raise HTTPException(401, "missing or invalid X-Signal-Timestamp")
    if abs(time.time() - ts) > _REFLEX_SIGNAL_TS_WINDOW_SEC:
        raise HTTPException(401, "stale timestamp")
    raw = await request.body()
    expected = hmac.new(secret.encode(), f"{ts_header}.".encode() + raw, hashlib.sha256).hexdigest()
    if not sig_header or not hmac.compare_digest(sig_header, expected):
        raise HTTPException(401, "invalid signature")


def _reflex_signal_rate_ok(settings) -> bool:
    """Fixed-window backstop cap on signal-driven orders, independent of
    auth/entitlement/idempotency — a compromised secret or a malfunctioning
    sender still can't place unbounded orders."""
    now = time.time()
    if now - _REFLEX_SIGNAL_RATE["window_start"] >= settings.reflex_signal_rate_window_sec:
        _REFLEX_SIGNAL_RATE.update(window_start=now, count=0)
    if _REFLEX_SIGNAL_RATE["count"] >= settings.reflex_signal_max_per_window:
        return False
    _REFLEX_SIGNAL_RATE["count"] += 1
    return True


def _entry_order_id_from_place_result(result: dict) -> str | None:
    """torque_place's return shape varies by path: the reactive-watcher path
    ("confirm_then_close"/"watching_fill") sets a top-level order_id, while
    the native OTO/OTOCO bracket paths nest the raw Tradier response under
    "entry" instead."""
    oid = result.get("order_id")
    if oid:
        return str(oid)
    entry = result.get("entry") or {}
    oid = entry.get("id")
    return str(oid) if oid else None


async def _is_sandbox_account(uid) -> bool:
    """True only for an active Tradier SANDBOX connection. Anything else —
    production, Webull, no connection, a lookup failure — is False, so the
    out-of-hours test mode fails closed onto real-money accounts."""
    try:
        cfg = await supabase_admin.get_broker_config(uid)
    except Exception:
        return False
    if not cfg:
        return False
    return ((cfg.get("broker") or "tradier").lower() == "tradier"
            and (cfg.get("tradier_env") or "").lower() == "sandbox")


def _reflex_signal_exit_pcts(symbol: str) -> tuple[float, float]:
    """(stop_loss_pct, close_target_pct) for a Reflex entry on `symbol`:
    the ticker's torque_tickers_setup values, else the code defaults. A value
    outside what PlaceRequest accepts (stop 1-99, target 1-500) falls back to
    the default with a warning instead of failing the signal."""
    stop = tcfg.stop_loss_default(symbol)
    if stop is None or not (1 <= float(stop) <= 99):
        if stop is not None:
            log.warning("reflex_signal: %s stop_loss_default=%s out of range — using %s",
                        symbol, stop, tcfg.DEFAULT_STOP_LOSS_PCT)
        stop = tcfg.DEFAULT_STOP_LOSS_PCT
    target = tcfg.close_target_default(symbol)
    if not (1 <= float(target) <= 500):
        log.warning("reflex_signal: %s close_target_default=%s out of range — using %s",
                    symbol, target, tcfg.DEFAULT_CLOSE_TARGET_PCT)
        target = tcfg.DEFAULT_CLOSE_TARGET_PCT
    return float(stop), float(target)


async def _place_reflex_signal_for_uid(uid, *, request, source_event_id, symbol, strategy,
                                     legs, is_single, entry_type, tick,
                                     limit_price, stop_pct, quantity, target_pct=None,
                                     sandbox_only: bool = False, expiration=None,
                                     attempt: int = 1, entry_ask: float | None = None,
                                     strength: dict | None = None) -> dict:
    """One qualified account's attempt: entitlement + broker checks, then a
    fresh PlaceRequest through the real place() path. Never raises — every
    outcome (not entitled, no broker, rejected) comes back as a dict so one
    account's failure can't stop the fan-out to the rest."""
    user = {"id": uid, "auth": "supabase"}
    # Direct function calls bypass the HTTP dependency layer entirely (no
    # FastAPI Depends() runs for a plain call), so both entitlement checks
    # normally gated via `_GATE`/`require_torque_access` are done explicitly
    # here — non-raising, since "not entitled" must be a silent drop for a
    # webhook, never a 403. A user needs "torque" (can use Torque at all) AND
    # "news-reactor" (opted into this specific signal source).
    tools = await supabase_admin.get_user_tools(uid)
    if "torque" not in tools:
        return {"uid": uid, "accepted": False, "reason": "not entitled to torque"}
    if "news-reactor" not in tools:
        return {"uid": uid, "accepted": False, "reason": "not entitled to Reflex (news-reactor)"}
    if sandbox_only and not await _is_sandbox_account(uid):
        return {"uid": uid, "accepted": False,
                "reason": "market closed — out-of-hours test mode only trades Tradier sandbox accounts"}

    place_req = PlaceRequest(
        symbol=symbol, strategy=strategy, legs=legs, order_type="limit",
        limit_price=limit_price, quantity=quantity,
        auto_close=True, stop_loss_pct=stop_pct, confirm=True, tag_prefix="torqueNews",
        close_target_pct=(target_pct if target_pct is not None else _reflex_signal_exit_pcts(symbol)[1]),
        reflex_strength=strength,
    )
    place_req._signal_id = str(source_event_id)
    try:
        result = await torque_place(place_req, request, user=user)
    except HTTPException as e:
        # Most commonly: this account has no active broker connection
        # (resolve_broker's own 403) — exactly the "not configured, so ignore
        # it" case this gate is meant to produce, not an error.
        return {"uid": uid, "accepted": False, "reason": e.detail}

    entry_order_id = _entry_order_id_from_place_result(result)
    if not entry_order_id or result.get("rejected"):
        return {"uid": uid, "accepted": False, "rejected": True,
                "reason": f"broker rejected: {result.get('reason') or 'no order id returned'}"}

    # Tradier ACCEPTS the submission first and rejects a moment later
    # (asynchronously) — "submitted" is not "live". Confirm the real status
    # before calling this placed.
    status, why = await _confirm_entry_status(uid, entry_order_id)
    rejected = status == "rejected"
    # Correlation index for a CANCEL signal to find and act on this exact
    # order, plus its status — recorded for rejected attempts too, so the
    # database shows every order a signal produced. Best-effort: a logging
    # failure must never be reported back as "the order wasn't placed."
    try:
        await supabase_admin.insert_torque_order({
            "source_event_id": str(source_event_id), "uid": uid,
            "entry_order_id": entry_order_id, "symbol": symbol, "strategy": strategy,
            # place() sizes Reflex entries (strength sizing) — record what it placed
            "quantity": place_req.quantity, "is_single": is_single, "entry_type": entry_type,
            "legs": legs, "tick": tick, "expiration": expiration, "attempt": attempt,
            "status": status or "submitted", "status_reason": why,
            "status_at": datetime.now(timezone.utc).isoformat(),
        })
        _SIGNAL_ORDERS["t"] = 0.0   # new signal order — refresh the orders panel's view
    except Exception as e:
        log.warning("insert_torque_order failed for %s/%s: %s", source_event_id, uid, e)
    if rejected:
        return {"uid": uid, "accepted": False, "rejected": True, "entry_order_id": entry_order_id,
                "position_conflict": _is_position_conflict(why),
                "reason": f"broker rejected: {why or 'no reason given'}"}
    return {"uid": uid, "accepted": True, "entry_order_id": entry_order_id,
            "expiration": expiration, "attempt": attempt, "place_result": result,
            "quantity": place_req.quantity, "size": place_req._reflex_size,
            # internal — what the entry step-up needs; popped before responding
            "_chase": {"limit_price": limit_price, "ask": entry_ask, "tick": tick, "legs": legs,
                       "expiration": expiration, "attempt": attempt}}


# Poll the just-submitted entry a few times: a rejection lands within
# milliseconds of acceptance; a resting order simply stays pending/open.
_CONFIRM_TRIES = 3
_CONFIRM_DELAY = 0.7


async def _confirm_entry_status(uid, order_id) -> tuple[str | None, str | None]:
    """(status, reason_description) of a just-submitted signal order, read
    back from the account's own broker. (None, None) if it can't be read —
    treated as live, since the submission itself was accepted."""
    resolved = await resolve_client_for_uid(uid)
    if not resolved:
        return None, None
    _broker, client, account_id = resolved
    status, why = None, None
    try:
        for i in range(_CONFIRM_TRIES):
            if i:
                await asyncio.sleep(_CONFIRM_DELAY)
            try:
                o = await client.get_order(account_id, order_id)
            except Exception:
                continue
            status = str(o.get("status") or "").lower() or status
            why = o.get("reason_description") or why
            if status in ("rejected", "filled", "canceled", "expired"):
                break
        return status, (why.strip() if isinstance(why, str) else why)
    finally:
        try:
            await client.close()
        except Exception:
            pass


def _is_position_conflict(reason: str | None) -> bool:
    """Tradier's rejection when this contract already has resting exit orders
    (an earlier signal's bracket on the SAME contract) — the case that gets
    retried on the next expiry as an independent trade."""
    r = (reason or "").lower()
    return "long position" in r or "open orders" in r


async def _build_next_expiry(client, symbol: str, strategy: str, after_exp: str, spot: float) -> dict | None:
    """The same strategy rebuilt on the first tradeable expiry AFTER
    `after_exp` — the retry for a same-contract rejection. Same shape as the
    fields news_signal uses from torque_build, or None if nothing usable."""
    try:
        exps = await client.option_expirations(symbol)
    except Exception:
        return None
    for cand in teng.expiration_candidates(exps, limit=12):
        if str(cand) <= str(after_exp):
            continue
        try:
            contracts = teng.normalize_chain(await client.options_chain(symbol, cand), symbol)
        except Exception:
            continue
        if not contracts:
            continue
        struct = teng.build_structure(spot, contracts, symbol, strategy, {}, first_otm=True)
        if any(not lg.get("symbol") for lg in struct["legs"]):
            return None
        price = teng.price_structure(struct["legs"], {c["symbol"]: c for c in contracts if c.get("symbol")})
        return {"expiration": cand, "legs": struct["legs"], "price": price,
                "tick": struct["rule"]["tick"]}
    return None


# ── Reflex CANCEL: unwind a prior signal by source_event_id ───────────
_SUPERSEDED: set[str] = set()   # entry_order_ids closed out-of-band by a cancel signal


def _is_superseded(w: dict) -> bool:
    return str(w.get("entry_order_id") or "") in _SUPERSEDED


def _supersede_watcher(entry_order_id: str, reason: str) -> None:
    """Mark an entry order's underlying position as closed out-of-band (by a
    cancel-signal), so any in-memory watcher still polling ITS OWN tracked
    order (a TP close, a resting stop) stops acting on a position that no
    longer exists. There is no way to forcibly interrupt a running asyncio
    task mid-`sleep` — this is a cooperative flag, checked at the top of every
    poll iteration in `_monitor_stop`/`_run_stop_exit_ladder`."""
    key = str(entry_order_id)
    _SUPERSEDED.add(key)
    w = _WATCHERS.get(key)
    if w is not None:
        w["superseded_reason"] = reason


_BRACKET_CLASSES = {"oto", "otoco", "oco"}


def _entry_state(o: dict) -> tuple[str, float, float]:
    """(entry status, entry exec qty, qty still open) for an order.

    A Reflex entry is an OTOCO bracket (entry + profit leg + stop leg).
    Tradier reports the ENTRY's fill on the bracket's first leg, not on the
    parent — the parent can still read "open" (exits resting) after the entry
    has filled, and carries no exec_quantity of its own. Reading the parent
    alone mistakes a filled bracket for an unfilled one. For a bracket, "still
    open" is the entry's fill minus whatever the exit legs have executed."""
    parent_st = str(o.get("status") or "").lower()
    legs = o.get("leg") or o.get("legs")
    if isinstance(legs, dict):
        legs = [legs]
    if str(o.get("class") or "").lower() in _BRACKET_CLASSES and isinstance(legs, list) and legs:
        entry = legs[0] or {}
        filled = teng._f(entry.get("exec_quantity")) or 0.0
        exited = sum(teng._f((lg or {}).get("exec_quantity")) or 0.0 for lg in legs[1:])
        st = str(entry.get("status") or parent_st).lower()
        return st, filled, max(filled - exited, 0.0)
    filled = teng._f(o.get("exec_quantity")) or 0.0
    return parent_st, filled, filled


async def _cancel_or_close_entry(client, account_id, order_id, quantity):
    """Ground truth for an ENTRY order when a cancel-signal arrives — same
    "cancel best-effort, then a fresh get_order read decides" discipline as
    `_resolve_stalled_stop`, but answering a different question: not "how much
    is still unfilled and needs a fresh stop," but "how much is executed and
    still open, and needs a market close" (a cancel already kills whatever
    never filled — and, for a bracket, its resting exits too).

    Returns one of:
      ("canceled", 0)              — never executed; the cancel alone was enough
      ("close_market", open_qty)   — executed and still open; must market-close this much
      ("already_closed", 0)        — executed, but its own exits already closed it
      ("needs_attention", 0)       — final state unconfirmed; do NOT act further
    """
    try:
        await client.cancel_order(account_id, order_id)
        txn("order cancel requested", account=account_id, order_id=order_id, via="cancel-signal")
    except Exception as e:
        log.warning("cancel-signal: cancel failed for %s (may have already filled): %s", order_id, e)
    try:
        o = await client.get_order(account_id, order_id)
    except Exception as e:
        log.warning("cancel-signal: could not confirm order %s's state: %s", order_id, e)
        return "needs_attention", 0.0
    st, filled, open_qty = _entry_state(o)
    if filled > 0:
        return ("close_market", open_qty) if open_qty > 0 else ("already_closed", 0.0)
    if st in ("rejected", "expired", "canceled"):
        return "canceled", 0.0
    if st in ("filled", "partially_filled"):
        return "needs_attention", 0.0      # reported filled with no exec quantity — don't guess
    # Still open/pending even after a cancel attempt — not safe to act on.
    return "needs_attention", 0.0
    st = str(o.get("status") or "").lower()
    exec_qty = teng._f(o.get("exec_quantity")) or 0.0
    if st in ("rejected", "expired"):
        return "canceled", 0.0
    if st == "canceled":
        return ("canceled", 0.0) if exec_qty <= 0 else ("close_market", exec_qty)
    if st in ("filled", "partially_filled"):
        return ("close_market", exec_qty) if exec_qty > 0 else ("needs_attention", 0.0)
    # Still open/pending even after a cancel attempt — not safe to act on.
    return "needs_attention", 0.0


# ── Reflex entry step-up ─────────────────────────────────────────────
_CANCELLED_SIGNALS: set[str] = set()    # source_event_ids a cancel signal has targeted (this container)
_CHASE_TASKS: set = set()               # strong refs, so running step-ups aren't garbage-collected


# ── Reflex entry hold (facades-news-reactor proposal §D8) ─────────────────────
# Simple by design: when a signal arrives after most of the move (chase_bps ≥
# N × threshold_bps) and the price is slipping, rest ONE cheaper limit — the
# premium for the ETF giving back about half the chase — for a bounded wait.
# A new best by more than one normal hop (noise_bps), or the wait running out,
# → cancel it and enter as today (mid + step-up). Never skips. Anything missing
# → as today.
_HOLD_CACHE: dict = {"t": 0.0, "v": None}
_HOLD_POLL_SEC = 2.0


async def _global_reflex_hold() -> bool:
    """app_config torque_reflex_hold (REFLEX_HOLD, pushed by make db-push),
    else the config value (default off). A failed read keeps the last value,
    else off — i.e. trade as today."""
    now = time.time()
    if _HOLD_CACHE["v"] is not None and now - _HOLD_CACHE["t"] <= _HOURS_TTL:
        return bool(_HOLD_CACHE["v"])
    try:
        v = await supabase_admin.get_app_config("torque_reflex_hold")
    except Exception as e:
        log.warning("reflex hold: app_config read failed: %s", e)
        return bool(_HOLD_CACHE["v"]) if _HOLD_CACHE["v"] is not None else False
    on = (str(v).strip().lower() in ("on", "true")) if v is not None else bool(get_settings().reflex_hold)
    _HOLD_CACHE.update(t=now, v=on)
    return on


async def reflex_hold_enabled(symbol: str) -> bool:
    t = tcfg.reflex_hold_setting(symbol)
    return t if t is not None else await _global_reflex_hold()


def _num(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


_HOLD_FIELDS = ("chase_bps", "threshold_bps", "since_news_bps", "off_best_bps", "noise_bps",
                "price_3m_before_news", "price_at_confirm", "price_best_since_news")


def reflex_hold_plan(pc, *, symbol: str, direction: str, mult: float) -> tuple[dict | None, str]:
    """(plan, why). plan is None → enter as today. The test, once at arrival:
    chase_bps ≥ mult × threshold_bps AND slipping (since_news_bps < 0 or
    off_best_bps ≤ −noise_bps). All bps are in the signal's direction."""
    if not isinstance(pc, dict):
        return None, "no price_context"
    if str(pc.get("symbol") or "").upper() != str(symbol).upper():
        return None, f"price_context is for {pc.get('symbol')!r}, not {symbol}"
    v: dict[str, float] = {}
    for k in _HOLD_FIELDS:
        f = _num(pc.get(k))
        if f is None:
            return None, f"{k} missing"
        v[k] = f
    if v["threshold_bps"] <= 0 or v["noise_bps"] < 0 or min(
            v["price_3m_before_news"], v["price_at_confirm"], v["price_best_since_news"]) <= 0:
        return None, "price_context values out of range"
    line = mult * v["threshold_bps"]
    if v["chase_bps"] < line:
        return None, f"running: chase {v['chase_bps']:g} < {mult:g}x{v['threshold_bps']:g} bps"
    if not (v["since_news_bps"] < 0 or v["off_best_bps"] <= -v["noise_bps"]):
        return None, "running: moved far but not slipping"
    dirn = 1 if str(direction).lower() == "bullish" else -1
    best = v["price_best_since_news"]
    return ({"dir": dirn,
             "target_etf": (v["price_3m_before_news"] + v["price_at_confirm"]) / 2.0,
             "run_px": best * (1 + dirn * v["noise_bps"] / 1e4),
             "mult": mult, "numbers": v},
            f"moved far and slipping: chase {v['chase_bps']:g} >= {line:g} bps")


_CUSHION_CACHE: dict = {"t": 0.0, "v": None}


def _cushion_ok(v) -> float | None:
    f = _num(v) if not isinstance(v, str) else _num(v.strip().rstrip("%"))
    return f if f is not None and 0 <= f <= 90 else None


async def _reflex_hold_cushion() -> float:
    """Share (%) of the hold's discount given back so a near miss still fills:
    app_config torque_reflex_hold_cushion_pct (REFLEX_HOLD_CUSHION_PCT, make
    db-push), else the config value (default 25). 0 = the full discount."""
    now = time.time()
    if _CUSHION_CACHE["v"] is not None and now - _CUSHION_CACHE["t"] <= _HOURS_TTL:
        return float(_CUSHION_CACHE["v"])
    fallback = _cushion_ok(get_settings().reflex_hold_cushion_pct)
    fallback = 25.0 if fallback is None else fallback
    try:
        v = _cushion_ok(await supabase_admin.get_app_config("torque_reflex_hold_cushion_pct"))
    except Exception as e:
        log.warning("reflex hold: cushion read failed: %s", e)
        return float(_CUSHION_CACHE["v"]) if _CUSHION_CACHE["v"] is not None else fallback
    _CUSHION_CACHE.update(t=now, v=fallback if v is None else v)
    return float(_CUSHION_CACHE["v"])


_HOLD_SEC_CACHE: dict = {"t": 0.0, "v": None}


async def _global_reflex_hold_sec() -> int:
    """app_config torque_reflex_hold_sec (REFLEX_HOLD_SEC, make db-push), else
    the config value (default 180). A failed read keeps the last value."""
    now = time.time()
    if _HOLD_SEC_CACHE["v"] is not None and now - _HOLD_SEC_CACHE["t"] <= _HOURS_TTL:
        return int(_HOLD_SEC_CACHE["v"])
    fallback = tcfg.hold_sec_ok(get_settings().reflex_hold_sec) or tcfg.DEFAULT_REFLEX_HOLD_SEC
    try:
        v = tcfg.hold_sec_ok(await supabase_admin.get_app_config("torque_reflex_hold_sec"))
    except Exception as e:
        log.warning("reflex hold: wait read failed: %s", e)
        return int(_HOLD_SEC_CACHE["v"]) if _HOLD_SEC_CACHE["v"] is not None else fallback
    _HOLD_SEC_CACHE.update(t=now, v=v if v is not None else fallback)
    return int(_HOLD_SEC_CACHE["v"])


async def reflex_hold_wait(symbol: str) -> int:
    """How long a held entry waits: the ticker's reflex_hold_sec → the global
    REFLEX_HOLD_SEC → 180 s."""
    t = tcfg.reflex_hold_sec_setting(symbol)
    return t if t is not None else await _global_reflex_hold_sec()


async def _reflex_hold_limit(client, plan: dict, build: dict, limit_price: float, tick,
                             cushion_pct: float = 0.0) -> tuple[float | None, str]:
    """The held entry's limit: today's limit minus delta × the ETF move back to
    the target (the option's delta from a greeks quote, else 0.5), less a
    cushion — cushion_pct of that discount given back, so a near miss by a
    few cents still fills. One plain limit order; never moved."""
    spot = _num(build.get("spot"))
    if not spot:
        return None, "no live price"
    gap = plan["dir"] * (spot - plan["target_etf"])
    if gap <= 0:
        return None, "price already back at the target"
    delta, src = 0.5, "assumed"
    try:
        q = await client.quotes([build["legs"][0]["symbol"]], greeks=True)
        d = _num(((q or [{}])[0].get("greeks") or {}).get("delta"))
        if d is not None and 0.05 <= abs(d) <= 0.95:
            delta, src = abs(d), "quote"
    except Exception as e:
        log.warning("reflex hold: greeks quote failed: %s", e)
    keep = 1.0 - max(0.0, min(float(cushion_pct), 90.0)) / 100.0
    px = teng.round_to_tick(float(limit_price) - keep * delta * gap, tick)
    if not px or px < teng._tick_at(px, tick) or px >= float(limit_price):
        return None, f"no cheaper price ({px})"
    return float(px), (f"delta {delta:.2f} ({src}), ETF {spot:g} → {plan['target_etf']:.4f}, "
                       f"cushion {cushion_pct:g}%")


async def _hold_etf_price(client, symbol: str) -> float | None:
    try:
        q = await client.stock_quote(symbol) or {}
    except Exception:
        return None
    return _quote_mid_if_fresh(q, time.time()) or _num(q.get("last"))


def _spawn_hold(uid: str, entry_order_id: str, info: dict, common: dict, plan: dict) -> None:
    t = asyncio.create_task(_hold_entry(uid, str(entry_order_id), plan=plan, common=common, **info))
    _CHASE_TASKS.add(t)
    t.add_done_callback(_CHASE_TASKS.discard)


async def _hold_entry(uid: str, entry_order_id: str, *, plan: dict, limit_price: float, ask,
                      tick, legs: list[dict], expiration, attempt: int, common: dict) -> None:
    """Watch a held Reflex entry. Filled → done (its bracket exits are live).
    The order dies or a cancel signal arrives → stop (the cancel handler owns
    it). The ETF makes a new best beyond run_px, or the wait runs out → cancel
    the hold, confirm, and enter as today: fresh mid + the usual step-up."""
    sid, symbol = str(common["source_event_id"]), common["symbol"]
    resolved = await resolve_client_for_uid(uid)
    if not resolved:
        log.warning("reflex hold: no broker for %s — leaving %s at %s", uid, entry_order_id, limit_price)
        return
    _broker, client, account_id = resolved
    _sec = plan.get("sec")
    deadline = time.monotonic() + float(_sec if _sec is not None else tcfg.DEFAULT_REFLEX_HOLD_SEC)
    why = "wait ran out"

    async def _state_of(oid):
        try:
            return _entry_state(await client.get_order(account_id, oid))
        except Exception as e:
            log.warning("reflex hold: could not read %s: %s", oid, e)
            return None

    async def _state():
        return await _state_of(entry_order_id)

    try:
        while True:
            await asyncio.sleep(_HOLD_POLL_SEC)
            if await _signal_cancelled(sid):
                return
            st = await _state()
            if st is not None and (st[1] > 0 or st[0] not in _WORKING_STATES):
                txn("reflex hold ended", id=sid, uid=uid, order_id=entry_order_id,
                    status=st[0], filled=st[1], price=limit_price)
                return
            px = await _hold_etf_price(client, symbol)
            if px is not None and plan["dir"] * (px - plan["run_px"]) > 0:
                why = f"running again ({px:g} beyond {plan['run_px']:.4f})"
                break
            if time.monotonic() >= deadline:
                break
        try:
            await client.cancel_order(account_id, entry_order_id)
            txn("order cancel requested", account=account_id, order_id=entry_order_id, via="reflex hold")
        except Exception as e:
            log.warning("reflex hold: cancel failed for %s (may have filled): %s", entry_order_id, e)
        st = await _state()
        if st is None:
            return                         # can't confirm — leave it rather than risk a double entry
        status, filled, _open = st
        if status == "filled":
            return                         # filled at the held price: exits live
        if filled > 0:
            await supabase_admin.update_torque_order_status(
                entry_order_id, "needs_attention",
                "held entry partly filled while being released; its bracket exits were cancelled — review")
            return
        if status not in ("canceled", "rejected", "expired"):
            return                         # the cancel didn't take — don't stack a second entry
        try:
            await supabase_admin.update_torque_order_status(entry_order_id, "canceled", f"hold released: {why}")
        except Exception as e:
            log.warning("reflex hold: status update failed for %s: %s", entry_order_id, e)
        if await _signal_cancelled(sid):
            return
        price = await _package_price(client, symbol, legs)
        new_lim = reflex_entry_limit(symbol, price, tick) if price else None
        new_ask = (price or {}).get("abs_ask")
        if not new_lim:
            new_lim, new_ask = float(plan.get("normal_limit") or limit_price), ask
        txn("reflex hold released", id=sid, uid=uid, reason=why, price=new_lim)
        res = await _place_reflex_signal_for_uid(
            uid, legs=legs, tick=tick, limit_price=new_lim, expiration=expiration,
            attempt=attempt, entry_ask=new_ask, **common)
        res.pop("_chase", None)
        if not res.get("accepted"):
            log.warning("reflex hold: entry after release failed for %s: %s", uid, res.get("reason"))
            return
        new_id = str(res["entry_order_id"])
        if await _signal_cancelled(sid):
            # A CANCEL that landed while this order was being placed may have read
            # torque_orders before its row existed — unwind it ourselves.
            try:
                await client.cancel_order(account_id, new_id)
                txn("order cancel requested", account=account_id, order_id=new_id, via="reflex hold")
            except Exception as e:
                log.warning("reflex hold: cancel failed for %s (may have filled): %s", new_id, e)
            st = await _state_of(new_id)
            if st is not None and st[1] > 0:
                await supabase_admin.update_torque_order_status(
                    new_id, "needs_attention",
                    "entry filled while a cancel signal was unwinding it; its bracket exits were cancelled — review")
            elif st is not None and st[0] in ("canceled", "rejected", "expired"):
                await supabase_admin.update_torque_order_status(
                    new_id, "canceled", "cancel signal arrived during hold release")
            return
        if int(get_settings().reflex_signal_entry_steps) > 0:
            await _chase_entry_fill(uid, new_id, limit_price=new_lim, ask=new_ask,
                                    tick=tick, legs=legs, expiration=expiration, attempt=attempt,
                                    common=common)
    except Exception as e:                 # never let the task die silently
        log.warning("reflex hold failed for %s/%s: %s", sid, uid, e)
    finally:
        try:
            await client.close()
        except Exception:
            pass


def _spawn_entry_chase(uid: str, entry_order_id: str, info: dict, common: dict) -> None:
    if int(get_settings().reflex_signal_entry_steps) <= 0:
        return
    t = asyncio.create_task(_chase_entry_fill(uid, str(entry_order_id), common=common, **info))
    _CHASE_TASKS.add(t)
    t.add_done_callback(_CHASE_TASKS.discard)


async def _signal_cancelled(source_event_id: str) -> bool:
    """Has a cancel for this signal arrived — on this container (in memory), or
    on any container (the signal log, `cancels_event_id`)? A failed read counts
    as not cancelled; the in-memory check still covers this container."""
    if str(source_event_id) in _CANCELLED_SIGNALS:
        return True
    try:
        rows = await supabase_admin.select_many(
            "news_reactor_signals", select="source_event_id",
            filters={"cancels_event_id": f"eq.{source_event_id}"}, limit=1)
    except Exception:
        rows = None
    return bool(rows)


_FINAL_ASK_TRIES = 2                       # extra rounds at the live ask after the last step
_CHASE_PCT_CACHE: dict = {"t": 0.0, "v": None}


def _chase_pct_ok(v) -> float | None:
    f = _num(v) if not isinstance(v, str) else _num(v.strip().rstrip("%"))
    return f if f is not None and 1 <= f <= 100 else None


async def _reflex_max_chase_pct() -> float:
    """How far above its first price a step-up entry may go, in %:
    app_config torque_reflex_max_chase_pct (REFLEX_MAX_CHASE_PCT, make
    db-push), else the config value (default 25). Failed read → last value."""
    now = time.time()
    if _CHASE_PCT_CACHE["v"] is not None and now - _CHASE_PCT_CACHE["t"] <= _HOURS_TTL:
        return float(_CHASE_PCT_CACHE["v"])
    fallback = _chase_pct_ok(get_settings().reflex_max_chase_pct) or 25.0
    try:
        v = _chase_pct_ok(await supabase_admin.get_app_config("torque_reflex_max_chase_pct"))
    except Exception as e:
        log.warning("entry step-up: max chase read failed: %s", e)
        return float(_CHASE_PCT_CACHE["v"]) if _CHASE_PCT_CACHE["v"] is not None else fallback
    _CHASE_PCT_CACHE.update(t=now, v=v if v is not None else fallback)
    return float(_CHASE_PCT_CACHE["v"])


def _floor_tick(px: float, tick) -> float:
    step = teng._tick_at(px, tick) if tick else 0.01
    return round(math.floor(px / step + 1e-9) * step, 4)


async def _chase_ceiling(client, account_id: str, first_px: float, tick, fast: bool) -> float | None:
    """The most a Reflex entry may be repriced to: the account's $ max per
    contract (÷ 100), and for step-up tickers also first price × (1 + max
    chase %). None = the $ max can't be read (the caller doesn't reprice)."""
    try:
        akey = guardian.account_key(client, account_id)
        cap = await _reflex_trade_cap(akey)
    except Exception as e:
        log.warning("entry step-up: cap read failed: %s", e)
        cap = None
    if cap is None:
        return None
    ceil = _floor_tick(float(cap) / 100.0, tick)
    if not fast:
        ceil = min(ceil, _floor_tick(first_px * (1 + await _reflex_max_chase_pct() / 100.0), tick))
    return max(ceil, float(first_px))


def chase_step_price(cur_px: float, live_ask: float | None, arrival_ask: float | None, ceiling: float,
                     tick, *, fast: bool, steps_left: int) -> float:
    """Next step-up price. With a live ask: fast-fill → the live ask; else an
    even share of the way to it (≥ one tick), so the last step lands on it.
    No live quote → one tick, capped at the arrival ask. Never above the
    ceiling; never below the current price."""
    one_tick = teng.round_to_tick(cur_px + teng._tick_at(cur_px, tick), tick)
    if live_ask and live_ask > 0:
        target = teng.round_to_tick(float(live_ask), tick)
        if fast or steps_left <= 1:
            new = target
        else:
            new = teng.round_to_tick(cur_px + max(teng._tick_at(cur_px, tick), (target - cur_px) / steps_left), tick)
            new = min(new, target)
    else:
        new = one_tick
        if arrival_ask:
            new = min(new, teng.round_to_tick(float(arrival_ask), tick))
    return float(max(min(new, ceiling), cur_px))


def reflex_entry_limit(symbol: str, price: dict | None, tick) -> float | None:
    """A Reflex entry's first price: the live ask on fast-fill tickers
    (SPY/QQQ — penny-wide, where the ask IS the price), else mid."""
    if not price:
        return None
    if tcfg.reflex_fast_fill(symbol):
        a = teng._f(price.get("abs_ask"))
        if a and a > 0:
            return float(teng.round_to_tick(a, tick))
    return teng.suggested_limit(price, tick) or None


async def _chase_entry_fill(uid: str, entry_order_id: str, *, limit_price: float, ask: float | None,
                            tick, legs: list[dict], expiration, attempt: int, common: dict) -> None:
    """Step a Reflex entry up until it fills — tracking the LIVE ask.

    Every REFLEX_SIGNAL_ENTRY_STEP_SEC: if the entry is still unfilled, re-read
    the live quote, cancel, confirm the cancel took (a fill can land in between
    — never re-place on top of one), then re-place the same bracket higher:
    an even share of the way to the live ask (at least one tick), so the last
    of REFLEX_SIGNAL_ENTRY_STEPS steps is AT the live ask; then up to
    _FINAL_ASK_TRIES more rounds re-chase the live ask if it moved. Fast-fill
    tickers (reflex_fast_fill, SPY/QQQ) go straight to the live ask each step.
    Never above the ceiling: the $ max per contract, and for step-up tickers
    also the first price + REFLEX_MAX_CHASE_PCT. (Before 2026-12-15 the cap was
    the ask seen at arrival, which a fast 0DTE market leaves behind in seconds
    — QQQ 2026-12-14 15:50 never filled for one cent.) No live quote → one
    tick, capped at the arrival ask. Ceiling unknown → no repricing (the order
    rests). Stops the moment the entry fills, the order dies, or a cancel
    signal for this trade arrives (the cancel handler then owns the order).
    Each re-placed order is its own torque_orders row; each superseded one is
    recorded as canceled with the reason."""
    settings = get_settings()
    steps = max(0, int(settings.reflex_signal_entry_steps))
    wait = max(0.0, float(settings.reflex_signal_entry_step_sec))
    sid = str(common["source_event_id"])
    resolved = await resolve_client_for_uid(uid)
    if not resolved:
        log.warning("entry step-up: no broker for %s — leaving %s at %s", uid, entry_order_id, limit_price)
        return
    _broker, client, account_id = resolved
    cur_id, cur_px = str(entry_order_id), float(limit_price)
    symbol = common["symbol"]
    fast = tcfg.reflex_fast_fill(symbol)
    ceiling = await _chase_ceiling(client, account_id, float(limit_price), tick, fast)
    if ceiling is None:
        log.warning("entry step-up: no ceiling readable for %s — leaving %s at %s", uid, entry_order_id, limit_price)
        try:
            await client.close()
        except Exception:
            pass
        return
    total = steps + (_FINAL_ASK_TRIES if steps > 0 else 0)

    async def _state(oid):
        try:
            return _entry_state(await client.get_order(account_id, oid))
        except Exception as e:
            log.warning("entry step-up: could not read %s: %s", oid, e)
            return None

    async def _record(oid, status, reason):
        try:
            await supabase_admin.update_torque_order_status(oid, status, reason)
        except Exception as e:
            log.warning("entry step-up: status update failed for %s: %s", oid, e)

    async def _cancel_unfilled(oid, reason) -> str:
        """Cancel a still-unfilled entry: 'canceled' | 'filled' | 'unknown'."""
        try:
            await client.cancel_order(account_id, oid)
            txn("order cancel requested", account=account_id, order_id=oid, via="entry step-up")
        except Exception as e:
            log.warning("entry step-up: cancel failed for %s (may have filled): %s", oid, e)
        st = await _state(oid)
        if st is None:
            return "unknown"
        status, filled, _open = st
        if filled > 0:
            # The fill landed between the last read and the cancel: the entry is
            # live but cancelling the bracket took its exits with it.
            await _record(oid, "needs_attention",
                          "entry filled while being repriced; its bracket exits were cancelled — "
                          "position has no profit target or stop, review")
            log.warning("entry step-up: %s filled during cancel — no exits, needs review", oid)
            return "filled"
        if status in ("canceled", "rejected", "expired"):
            await _record(oid, "canceled", reason)
            return "canceled"
        return "unknown"

    try:
        for n in range(1, total + 2):
            await asyncio.sleep(wait)
            if await _signal_cancelled(sid):
                return
            st = await _state(cur_id)
            if st is None:
                return                     # can't confirm — leave it resting rather than guess
            status, filled, _open = st
            if filled > 0 or status not in _WORKING_STATES:
                return                     # filled (bracket exits live) or already closed out
            if n > total:
                if await _cancel_unfilled(cur_id, f"no fill after {steps} price steps + {total - steps} "
                                                  f"at the ask (last {cur_px}, ceiling {ceiling})") == "canceled":
                    txn("reflex_signal entry gave up", id=sid, uid=uid, order_id=cur_id, last=cur_px,
                        ceiling=ceiling)
                return
            live = await _package_price(client, symbol, legs)
            live_ask = teng._f((live or {}).get("abs_ask"))
            new_px = chase_step_price(cur_px, live_ask, ask, ceiling, tick, fast=fast,
                                      steps_left=max(steps - n + 1, 1))
            if new_px <= cur_px:
                continue                   # at the live ask / the ceiling — wait out the remaining rounds
            if await _cancel_unfilled(cur_id, f"repriced: step {n} → {new_px}") != "canceled":
                return
            if await _signal_cancelled(sid):
                return
            res = await _place_reflex_signal_for_uid(
                uid, legs=legs, tick=tick, limit_price=new_px, expiration=expiration,
                attempt=attempt, entry_ask=ask, **common)
            res.pop("_chase", None)
            if not res.get("accepted"):
                log.warning("entry step-up: re-place at %s failed for %s: %s", new_px, uid, res.get("reason"))
                return
            cur_id, cur_px = str(res["entry_order_id"]), new_px
            txn("reflex_signal entry stepped", id=sid, uid=uid, step=n, price=new_px, order_id=cur_id,
                live_ask=live_ask, ceiling=ceiling)
            if await _signal_cancelled(sid):
                await _cancel_unfilled(cur_id, "cancel signal arrived during step-up")
                return
    except Exception as e:                 # never let the task die silently
        log.warning("entry step-up failed for %s/%s: %s", sid, uid, e)
    finally:
        try:
            await client.close()
        except Exception:
            pass


async def _close_one_signal_order(row: dict, *, sandbox_only: bool = False) -> dict:
    """One (signal, account) correlation row from `torque_orders`: resolve
    that account's own broker client (no HTTP Request in scope — a webhook
    has no browser session, same as watcher restart-recovery), ground-truth
    the entry order, and either market-close whatever actually executed or
    let the plain cancel stand. Never raises — one account's failure can't
    stop the unwind of the rest."""
    uid = row.get("uid")
    entry_order_id = str(row.get("entry_order_id") or "")
    resolved = await resolve_client_for_uid(uid)
    if not resolved:
        return {"uid": uid, "entry_order_id": entry_order_id, "action": "skipped",
                "reason": "no usable broker connection to act on this account"}
    _broker, client, account_id = resolved
    # Checked against the exact client about to act — not a separate lookup.
    if sandbox_only and "sandbox.tradier.com" not in str(getattr(client, "base_url", "")):
        try:
            await client.close()
        except Exception:
            pass
        return {"uid": uid, "entry_order_id": entry_order_id, "action": "skipped",
                "reason": "market closed — out-of-hours test mode only acts on Tradier sandbox accounts"}
    try:
        outcome, exec_qty = await _cancel_or_close_entry(
            client, account_id, entry_order_id, float(row.get("quantity") or 1))
        result = {"uid": uid, "entry_order_id": entry_order_id, "action": outcome}
        if outcome == "close_market":
            # No market order in the extended session (the broker refuses it):
            # cross at the live bid/ask instead, exactly like a no-market ticker.
            use_market = tcfg.market_orders_allowed(row["symbol"]) and not await _in_extended_session(client)
            close_px = None
            if not use_market:
                # A market order on this ticker pays ~2x fair — cross at the
                # live bid/ask instead; with no live quote, leave it to a human.
                px = await _package_price(client, row["symbol"], row["legs"])
                tick = tcfg.structure_tick(row["symbol"], single=bool(row["is_single"]))
                close_px = teng.stop_exit_price(px, row["entry_type"], tick) if px else None
            result["exec_quantity"] = exec_qty
            if not use_market and close_px is None:
                result["action"] = "needs_attention"
                result["reason"] = (f"filled position left open: no live quote and market orders are off "
                                    f"for {row['symbol']} — close it manually")
            else:
                payload = _build_close_payload(
                    account_id=account_id, symbol=row["symbol"], strategy=row["strategy"],
                    legs=row["legs"], is_single=bool(row["is_single"]), entry_type=row["entry_type"],
                    close_px=close_px, quantity=int(round(exec_qty)), entry_order_id=entry_order_id,
                    market=use_market, tag_prefix="torqueCancelMkt" if use_market else "torqueCancelLmt")
                close_res = await _submit(client, account_id, payload)
                crej, cwhy = _is_rejected(close_res)
                result["action"] = ("close_rejected" if crej
                                    else "closed_at_market" if use_market else "closing_at_limit")
                if crej:
                    result["reason"] = cwhy
        elif outcome == "needs_attention":
            result["reason"] = "entry order's final state could not be confirmed after cancel — needs manual review"
        _supersede_watcher(entry_order_id, f"cancel-signal: {result['action']}")
        return result
    finally:
        try:
            await client.close()
        except Exception:
            pass


async def _handle_cancel_signal(payload: "ReflexSignalPayload", request: Request) -> dict:
    """Unwind every order a prior signal (`payload.cancels_event_id`) placed,
    across every account it fanned out to: close at market whatever actually
    executed (only the executed quantity), or simply let the cancel stand for
    whatever never filled — per spec, regardless of current profitability or
    stop-loss threshold. Same fail-closed posture as an entry signal on
    everything that isn't itself the cancel decision."""
    if not payload.cancels_event_id:
        return {"ok": True, "accepted": False, "reason": "cancel signal missing cancels_event_id"}
    _CANCELLED_SIGNALS.add(str(payload.cancels_event_id))   # stops a step-up still running here
    sandbox_only, gate_reason = await _market_gate_sandbox_only(request, (payload.symbol or "").upper())
    if sandbox_only is None:
        return {"ok": True, "accepted": False, "reason": gate_reason}
    rows = await supabase_admin.get_torque_orders_by_event(payload.cancels_event_id)
    if not rows:
        return {"ok": True, "accepted": False,
                "reason": f"no orders on file for {payload.cancels_event_id} (never placed, or already purged)"}
    # A signal can own more than one order row (a rejected first attempt + its
    # next-expiry retry). An attempt already closed at the broker has nothing
    # to unwind — leave it (and its recorded status) alone.
    closed = {"rejected", "canceled", "expired"}
    live_rows = [row for row in rows if str(row.get("status") or "").lower() not in closed]
    skipped = [{"uid": row.get("uid"), "entry_order_id": str(row.get("entry_order_id") or ""),
                "action": "already_closed", "reason": f"order already {row.get('status')}"}
               for row in rows if row not in live_rows]
    results = [await _close_one_signal_order(row, sandbox_only=sandbox_only) for row in live_rows]
    for r in results:
        try:
            await supabase_admin.update_torque_order_status(
                r["entry_order_id"], r["action"],
                r.get("reason") or f"cancel signal {payload.source_event_id}")
        except Exception as e:
            log.warning("torque_orders status update failed for %s: %s", r.get("entry_order_id"), e)
    TXN.info("reflex_signal cancel %s -> %s: %d account(s) processed",
             payload.source_event_id, payload.cancels_event_id, len(results))
    out = {"ok": True, "accepted": True, "cancels_event_id": payload.cancels_event_id,
           "results": results + skipped}
    if sandbox_only:
        out["test_mode"] = "out-of-hours, sandbox accounts only"
    return out


async def _market_gate_sandbox_only(request: Request, symbol: str | None = None
                                   ) -> tuple[bool | None, str | None]:
    """The shared market-hours gate for entry and cancel signals, as
    (sandbox_only, reason):
      False → Torque's trading session is live for `symbol` (the regular
              session, or the extended session for an extended-hours ticker):
              act normally on every account.
      True  → not live BUT the backend runs in DEVMODE / sandbox (the same
              switch that lifts the Torque UI's own market gate): proceed,
              restricted to Tradier sandbox accounts — DEVMODE only flips the
              house client, never a user's own connection, so a production
              account must still be skipped out of hours.
      None  → not live in production mode: drop, with `reason`.
    Fails closed — an unreadable clock counts as closed."""
    try:
        clock = await torque_clock(request)
    except Exception:
        clock = {"open": None}
    if clock.get("open") is True:
        return False, None
    reason = "market is closed or its state is unknown"
    if clock.get("session") == "extended":
        if symbol and symbol.upper() in set(clock.get("extended_tickers") or []):
            return False, None
        reason = f"{symbol} options don't trade in extended hours"
    s = get_settings()
    return (True, reason) if (s.devmode or s.tradier_env == "sandbox") else (None, reason)


@router.post("/webhook/news_signal", dependencies=[Depends(require_reflex_signal_auth)])
async def reflex_signal(payload: ReflexSignalPayload, request: Request):
    """Receive a directional Reflex signal ONCE and fan it out, backend-side,
    to every qualified account — the sender posts a single time and forgets;
    Torque decides how many accounts act on it, not the reverse. Each
    qualifying account places it through Torque's own place() path — same
    guardrails (auto-close, stop-loss, the fully-hardened stop-exit ladder)
    as a human clicking Send, zero special-casing for "this came from a
    webhook".

    "Qualified" means: entitled to `news-reactor` in Supabase right now
    (queried live — get_users_with_tool — not a separately-maintained
    allowlist; granting/revoking takes effect on the very next signal, no
    restart), also entitled to `torque`, and has an active broker connection.
    A webhook has no browser session to bind to, so this DB query is the only
    way to know which accounts should react — see docs/torque_spec.md. Every
    account is checked and acted on independently; one account having no
    broker connected doesn't block another that does.

    Single-leg only (long_call/long_put) — the payload carries no strike or
    spread guidance, and single-leg is the only structure that gets the fully
    broker-native OTOCO bracket for both the profit target and the stop, the
    safest execution path for something that fires with no one watching it.
    The chain is fetched and the limit price/stop computed ONCE and shared
    across every qualified account, so they all act on the identical quote
    rather than staggered re-fetches drifting apart.

    Authentication (require_reflex_signal_auth, above) happens before any of
    this runs and fails CLOSED — everything below authenticates WHAT gets
    traded, not WHO is asking. ALWAYS returns 200/ok:true past that point
    regardless of outcome — the proposal is explicit that the sender must not
    need to know Torque's mode. Every non-execution path (flag off, no ticker
    match, no operator configured, not entitled, no broker connected, spread
    too wide, market closed/unknown, duplicate source_event_id, rate-capped)
    is a log-and-drop, never an error response.
    """
    settings = get_settings()
    if not settings.accept_reflex_signals:
        TXN.info("reflex_signal dropped (feature off): %s", payload.source_event_id)
        return {"ok": True, "accepted": False, "reason": "ACCEPT_REFLEX_SIGNALS is off"}

    # Idempotency: a replay of an already-authenticated request (within the
    # signature's timestamp window) or the sender's own legitimate retry must
    # never place a second order. Checked before anything else so a replay
    # never even reaches the rate cap or does any real work. The same insert
    # also persists the full signal (payload + key fields) — this table is the
    # first place a signal lands. Supabase, not DuckDB — see
    # supabase_admin.claim_reflex_signal's docstring.
    if not await supabase_admin.claim_reflex_signal(payload.source_event_id, _signal_log_row(payload)):
        TXN.info("reflex_signal duplicate or idempotency check failed: %s", payload.source_event_id)
        return {"ok": True, "accepted": False, "reason": "duplicate source_event_id or idempotency check failed"}

    result = await _reflex_signal_after_claim(payload, request, settings)
    # Outcome onto the log row — only for signals THIS request claimed (a
    # duplicate above must never overwrite the original's recorded outcome).
    try:
        is_cancel = (payload.state or "").lower() == "cancel"
        outcome = result.get("outcome") or (
            "dropped" if not result.get("accepted") else
            "cancel_processed" if is_cancel else "placed")
        txn("reflex_signal outcome", id=payload.source_event_id, state=payload.state or "entry",
            symbol=payload.symbol, outcome=outcome, reason=result.get("reason"))
        await supabase_admin.record_reflex_signal_outcome(
            payload.source_event_id, outcome, result.get("reason"))
    except Exception as e:
        log.warning("reflex_signal outcome log failed for %s: %s", payload.source_event_id, e)
    return result


def _parse_generated_at(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _signal_log_row(payload: ReflexSignalPayload) -> dict:
    """Everything the signal log stores beyond the key. `generated_at` is
    only included when it parses — a malformed value must not fail the claim
    insert (that would silently drop the signal as a "duplicate"); the raw
    string is still preserved inside `payload`."""
    gen = _parse_generated_at(payload.generated_at)
    return {
        "payload": payload.model_dump(mode="json"),
        "symbol": (payload.symbol or "").upper() or None,
        "state": payload.state,
        "direction": payload.direction,
        "cancels_event_id": payload.cancels_event_id,
        "generated_at": gen.isoformat() if gen else None,
    }


def _stale_reason(payload: ReflexSignalPayload, max_age_sec: int) -> str | None:
    """Why an ENTRY signal is too old (or of unknown age) to trade, or None.
    Measured from `generated_at` — when the signal was produced — not the
    request signature's timestamp, which only says when it was SENT: a
    queued, retried or backfilled signal can be freshly signed yet stale."""
    gen = _parse_generated_at(payload.generated_at)
    if gen is None:
        return "missing or unparseable generated_at — refusing to trade a signal of unknown age"
    age = time.time() - gen.timestamp()
    if age > max_age_sec:
        return f"stale signal: generated {age:.0f}s ago (max {max_age_sec}s)"
    if age < -max_age_sec:
        return f"generated_at is {-age:.0f}s in the future (clock skew beyond {max_age_sec}s)"
    return None


async def _handle_active_nudge(payload: ReflexSignalPayload) -> dict:
    """`state: "active"` — Reflex saying an entry it sent is building or fading.
    Muted phase: logged with the entry it refers to (the claim already stored the
    full payload), never acted on. Unknown / unplaced entry → not accepted."""
    ref = (payload.refers_to_event_id or "").strip()
    if not ref:
        return {"ok": True, "accepted": False, "outcome": "ignored", "reason": "active nudge without refers_to_event_id"}
    try:
        rows = await supabase_admin.get_torque_orders_by_event(ref)
    except Exception:
        rows = []
    if not rows:
        return {"ok": True, "accepted": False, "outcome": "ignored", "reason": f"no order for {ref}"}
    TXN.info("reflex_signal nudge %s for %s: %s %s", payload.source_event_id, ref,
             payload.trend or "?", json.dumps(payload.since_entry or {})[:200])
    return {"ok": True, "accepted": True, "outcome": "logged", "action": "logged"}


async def _reflex_signal_after_claim(payload: ReflexSignalPayload, request: Request, settings) -> dict:
    """Everything past the idempotency claim — split out so the route can
    record whatever this decides onto the signal's log row."""
    state = (payload.state or "confirmed").strip().lower()
    if state == "active":
        return await _handle_active_nudge(payload)
    if state not in ("confirmed", "cancel"):
        # An unknown state is never treated as an entry.
        return {"ok": True, "accepted": False, "outcome": "ignored",
                "reason": f"unknown state {payload.state!r} — ignored"}
    is_cancel = state == "cancel"

    # Staleness applies to entries only: a late CANCEL is still worth acting
    # on (unwinding is risk-reducing), a late ENTRY never is.
    if not is_cancel:
        stale = _stale_reason(payload, settings.reflex_signal_max_age_sec)
        if stale:
            TXN.info("reflex_signal %s dropped: %s", payload.source_event_id, stale)
            return {"ok": True, "accepted": False, "reason": stale}

    if is_cancel:
        # Exempt from the rate cap as from staleness: the cap bounds how many
        # NEW positions a runaway sender can open — an unwind only ever
        # reduces risk, and dropping one would leave a position it meant to
        # close still open.
        return await _handle_cancel_signal(payload, request)

    # Pure in-memory refusals first, so a signal refused for its direction or
    # ticker never uses up the rate cap meant for signals that can trade.
    strategy = _REFLEX_DIRECTION_STRATEGY.get((payload.direction or "").lower())
    if not strategy:
        return {"ok": True, "accepted": False, "reason": f"unrecognized direction {payload.direction!r}"}

    symbol = payload.symbol.upper()
    if symbol not in tcfg.tickers():
        return {"ok": True, "accepted": False, "reason": f"{symbol} is not a configured Torque ticker"}
    if not tcfg.reflex_enabled(symbol):
        return {"ok": True, "accepted": False, "reason": f"Reflex signals are off for {symbol}"}

    if not _reflex_signal_rate_ok(settings):
        return {"ok": True, "accepted": False, "reason": "signal rate cap exceeded"}

    # Defensive belt-and-suspenders — facades-news-reactor already enforces
    # trading_hours on the sending side. Torque's own trading window applies
    # (the extended session for extended-hours tickers). Fails CLOSED here: an unattended
    # trader should never act on an uncertain market-open read, so anything
    # other than a confirmed `open is True` (including a calendar-fetch
    # failure) drops the signal rather than trading blind — except in
    # DEVMODE, where only Tradier sandbox accounts are acted on out of hours
    # (see _market_gate_sandbox_only).
    sandbox_only, gate_reason = await _market_gate_sandbox_only(request, symbol)
    if sandbox_only is None:
        return {"ok": True, "accepted": False, "reason": gate_reason}

    # Live query, not a static allowlist — see the docstring above. Whoever
    # currently has news-reactor entitled gets this signal; no separate
    # config to keep in sync with the database.
    uids = await supabase_admin.get_users_with_tool("news-reactor")
    if not uids:
        return {"ok": True, "accepted": False, "reason": "no accounts entitled to Reflex (news-reactor)"}

    try:
        breq = BuildRequest(symbol=symbol, strategy=strategy, first_otm=True)
        breq._for_order = True
        build = await torque_build(breq, request)
    except HTTPException as e:
        return {"ok": True, "accepted": False, "reason": f"build failed: {e.detail}"}
    if build.get("missing_legs"):
        return {"ok": True, "accepted": False, "reason": f"could not resolve contract(s): {build['missing_legs']}"}
    too_far = await _strike_too_far(request, symbol, build)
    if too_far:
        return {"ok": True, "accepted": False, "reason": too_far}

    price = build["price"]
    # Fetched fresh right here, at execution time — this payload deliberately
    # carries no price, so there is no snapshot to fall back to (by design,
    # per the proposal). Reject rather than trade against a garbage book.
    spread_pct = teng.package_spread_pct(price)
    if spread_pct is not None and spread_pct > tcfg.max_spread_pct(symbol):
        return {"ok": True, "accepted": False,
                "reason": f"package spread too wide to trade blind ({spread_pct:.0f}% of mid)"}
    limit_price = reflex_entry_limit(symbol, price, build["tick"])
    if not limit_price:
        return {"ok": True, "accepted": False, "reason": "no live quote available at execution time"}

    # Exit levels are OURS, not the sender's: the ticker's row in
    # torque_tickers_setup (stop_loss_default / close_target_default) when set,
    # else the code defaults (30% / 30%). Never the Torque page's saved per-
    # account stop setting — Reflex keeps its own rules.
    stop_pct, target_pct = _reflex_signal_exit_pcts(symbol)
    if await _in_extended_session(_client(request)):
        stop_pct, target_pct = await ext_exit_pcts(symbol)   # place() arms these anyway
    # Entry hold (proposal §D8): decided once, here, from Reflex's price_context.
    hold_plan, hold_why = None, "hold off for this ticker"
    if await reflex_hold_enabled(symbol):
        hold_plan, hold_why = reflex_hold_plan(payload.price_context, symbol=symbol,
                                               direction=payload.direction or "",
                                               mult=tcfg.reflex_hold_mult(symbol))
        if hold_plan:
            hl, how = await _reflex_hold_limit(_client(request), hold_plan, build, limit_price, build["tick"],
                                               cushion_pct=await _reflex_hold_cushion())
            if hl:
                hold_plan.update(limit=hl, normal_limit=limit_price, sec=await reflex_hold_wait(symbol), how=how)
            else:
                hold_plan, hold_why = None, f"as today: {how}"
    hold_info = ({"case": "hold", "why": hold_why, "limit": hold_plan["limit"], "normal_limit": limit_price,
                  "wait_sec": hold_plan["sec"], "target_etf": round(hold_plan["target_etf"], 4),
                  "run_px": round(hold_plan["run_px"], 4), "how": hold_plan["how"]}
                 if hold_plan else {"case": "as_today", "why": hold_why})
    txn("reflex hold decision", id=payload.source_event_id, symbol=symbol, **hold_info)
    entry_limit = hold_plan["limit"] if hold_plan else limit_price

    common = dict(request=request, source_event_id=payload.source_event_id, symbol=symbol,
                  strategy=strategy, is_single=True, entry_type="debit", stop_pct=stop_pct,
                  target_pct=target_pct,
                  quantity=settings.reflex_signal_quantity, sandbox_only=sandbox_only,
                  strength=payload.strength)
    results = [
        await _place_reflex_signal_for_uid(
            uid, legs=build["legs"], tick=build["tick"], limit_price=entry_limit,
            expiration=build.get("expiration"), entry_ask=price.get("abs_ask"), **common)
        for uid in uids
    ]

    # Same-contract conflict: an earlier signal's bracket already holds exit
    # orders on this exact contract, so the broker rejects a second bracket on
    # it. Walk forward one expiry at a time (up to REFLEX_SIGNAL_MAX_EXPIRY_RETRIES)
    # until one takes — each an independent trade with its own bracket; a later
    # CANCEL for this signal finds it through torque_orders like any other order.
    conflicted = [i for i, r in enumerate(results) if r.get("position_conflict")]
    if conflicted:
        # Each expiry's structure is built once and shared by every account
        # walking through it.
        next_after: dict[str, tuple[dict | None, float | None]] = {}

        async def _next(after_exp: str):
            if after_exp not in next_after:
                nxt = await _build_next_expiry(_client(request), symbol, strategy,
                                               after_exp, build.get("spot"))
                lim = None
                if nxt:
                    sp = teng.package_spread_pct(nxt["price"])
                    if sp is None or sp <= tcfg.max_spread_pct(symbol):
                        lim = reflex_entry_limit(symbol, nxt["price"], nxt["tick"])
                next_after[after_exp] = (nxt, lim)
            return next_after[after_exp]

        max_hops = max(0, int(settings.reflex_signal_max_expiry_retries))
        for i in conflicted:
            cur, first_reason = results[i], results[i].get("reason")
            last_exp = build.get("expiration") or ""
            for attempt in range(2, max_hops + 2):
                nxt, lim = await _next(last_exp)
                if not lim:
                    cur["reason"] += " — no usable next expiry to retry on"
                    break
                cur = await _place_reflex_signal_for_uid(
                    cur["uid"], legs=nxt["legs"], tick=nxt["tick"], limit_price=lim,
                    expiration=nxt["expiration"], attempt=attempt,
                    entry_ask=nxt["price"].get("abs_ask"), **common)
                cur["retried_after"] = first_reason
                last_exp = nxt["expiration"]
                if not cur.get("position_conflict"):
                    break
            else:
                if cur.get("position_conflict"):
                    cur["reason"] += f" — still conflicting after {max_hops} later expiries"
            results[i] = cur

    for r in results:
        info = r.pop("_chase", None)
        if info and r.get("accepted"):
            if hold_plan and int(r.get("attempt") or 1) == 1:
                _spawn_hold(r["uid"], r["entry_order_id"], info, common, hold_plan)
            else:                          # a later-expiry retry enters as today
                _spawn_entry_chase(r["uid"], r["entry_order_id"], info, common)

    placed = [r for r in results if r["accepted"]]
    TXN.info("reflex_signal %s %s %s @ %.2f: %d/%d accounts placed",
             payload.source_event_id, symbol, strategy, limit_price, len(placed), len(results))
    out = {"ok": True, "accepted": len(placed) > 0, "symbol": symbol, "strategy": strategy,
           "limit_price": entry_limit, "stop_loss_pct": stop_pct, "close_target_pct": target_pct,
           "hold": hold_info, "results": results}
    if not placed:
        # No account got a live order — say why on the signal log, and mark
        # broker rejections distinctly from a gate dropping it.
        out["reason"] = "; ".join(sorted({str(r.get("reason")) for r in results if r.get("reason")})) or None
        if any(r.get("rejected") for r in results):
            out["outcome"] = "rejected"
    if sandbox_only:
        out["test_mode"] = "out-of-hours, sandbox accounts only"
    return out


def _close_tag(tag_prefix: str, entry_order_id, strategy: str = "") -> str:
    """Deterministic tag correlating a close/stop order to ONE specific
    entry — computed identically at submission time and again by
    `_find_resting_order` on resume, so an order that merely shares the same
    option symbol (a later signal trading the identical OCC contract, very
    plausible for 0DTE strikes reused across a session) is never mistaken for
    protecting THIS position. `entry_order_id` is what the match actually
    keys on and is placed first so it's never truncated away; `strategy` is a
    purely cosmetic suffix for the Orders panel, trimmed (or dropped) first
    if the combined tag would exceed the ~30-char alphanumeric tag budget."""
    prefix = re.sub(r"[^a-zA-Z0-9]", "", tag_prefix or "")
    eid = re.sub(r"[^a-zA-Z0-9]", "", str(entry_order_id or ""))
    budget = max(30 - len(prefix) - len(eid), 0)
    strat = re.sub(r"[^a-zA-Z0-9]", "", strategy or "")[:budget]
    return f"{prefix}{eid}{strat}"[:30]


def _build_close_payload(*, account_id, symbol, strategy, legs, is_single,
                         entry_type, close_px, quantity, entry_order_id,
                         duration="gtc", tag_prefix="torqueClose", market=False):
    """Closing order payload (single option or multileg), limit or market.

    `tag_prefix` distinguishes the passive profit-target close (torqueClose…)
    from a stop exit (torqueStop…) so the orders panel and the modify guard can
    tell them apart. A stop uses duration=day and a marketable price.
    `entry_order_id` is stamped into the tag (`_close_tag`) so a resumed
    watcher's broker-reconciliation can recognize an order as belonging to
    THIS position specifically, not just any order in the same contract.

    `market=True` gives up price control entirely (no `close_px` needed) — the
    escalation path once a stop-limit has sat unfilled too long: a limit can
    only ever guarantee price, never a fill, on a fast enough move."""
    tag = _close_tag(tag_prefix, entry_order_id, strategy)
    if is_single:
        cs = "sell_to_close" if legs[0]["action"].startswith("buy") else "buy_to_close"
        return _single_option_payload(
            symbol=symbol, leg={"symbol": legs[0]["symbol"], "action": cs,
                                "quantity": int(legs[0]["quantity"]) * quantity},
            otype=("market" if market else "limit"), price=close_px, duration=duration,
            preview=False, tag=tag, side_override=cs)
    c_legs = teng.legs_to_order_legs(teng.build_close_legs(legs), quantity)
    return build_tradier_order_payload(
        account_id=account_id, symbol=symbol, legs=c_legs,
        order_type=("market" if market else _multileg_close_type(entry_type)),
        limit_price=(None if market else close_px),
        duration=duration, preview=False, tag=tag)


async def _package_price(client, symbol: str, legs: list[dict]) -> dict | None:
    """Live net bid/mid/ask for the open position's legs, or None.

    Priced from the cached nearest-expiry chain where it can be; a leg on any
    other expiry (a next-expiry retry, a weekly name, a position opened
    outside Torque) isn't in that chain, so it's quoted directly instead —
    without this an exit on such a position could never re-quote and fell
    straight through to a market order."""
    px_map: dict = {}
    try:
        _, _, contracts = await _get_chain(client, symbol)
        px_map = {c["symbol"]: c for c in contracts}
    except Exception:
        px_map = {}
    missing = [lg["symbol"] for lg in legs if lg.get("symbol") and lg["symbol"] not in px_map]
    if missing:
        try:
            for q in await client.quotes(missing):
                if q.get("symbol"):
                    px_map[q["symbol"]] = q
        except Exception:
            pass
    px = teng.price_structure(legs, px_map)
    return px if px.get("complete") else None


async def _submit_stop_exit(client, account_id, *, symbol, strategy, legs, is_single,
                            entry_type, quantity, entry_order_id, close_px=None, market=False,
                            tag_prefix="torqueStop"):
    """Build + submit a stop-exit close (resting limit, or escalated market).
    Returns (order_id, rejected, reason). `tag_prefix` defaults to the normal
    stop tag; the final market fallback uses a distinct one so it stands out
    in the orders/history table as what it is — a guaranteed exit that gave
    up price control, not a routine bounded fill."""
    payload = _build_close_payload(
        account_id=account_id, symbol=symbol, strategy=strategy, legs=legs,
        is_single=is_single, entry_type=entry_type, close_px=close_px,
        quantity=quantity, entry_order_id=entry_order_id, duration="day",
        tag_prefix=tag_prefix, market=market)
    res = await _submit(client, account_id, payload)
    rej, why = _is_rejected(res)
    return str(res.get("id") or ""), rej, why


async def _resolve_stalled_stop(client, account_id, order_id, quantity):
    """Ground truth for a stop-exit order after its grace window expires —
    called before the ladder is allowed to touch it again.

    A timed-out poll does NOT mean the order didn't fill (or partially fill)
    in between checks — polls are STOP_INTERVAL apart, and a fast move is
    exactly when both a stop trigger and a fill are likely to land in that
    window. Trusting `cancel_order`'s own success/failure is not enough
    either: a cancel commonly throws BECAUSE the order just filled, and
    treating that as "safe to resubmit for the full quantity" sends a second
    closing order on top of a position that's already gone — which fills into
    a fresh NAKED position the moment there's nothing left to close against.
    So the cancel is best-effort; the decision is always made from a fresh
    `get_order` read afterward, never from whether the cancel itself worked.

    Returns one of:
      ("filled", 0)                — fully filled; nothing left to protect
      ("resubmit", remaining_qty)  — safe to replace, for exactly this many
      ("needs_attention", 0)       — final state unknown/unsafe; do NOT resubmit
    """
    try:
        await client.cancel_order(account_id, order_id)
        txn("order cancel requested", account=account_id, order_id=order_id, via="stop-ladder")
    except Exception as e:
        log.warning("stop: cancel failed for %s (may have already filled): %s", order_id, e)
    try:
        o = await client.get_order(account_id, order_id)
    except Exception as e:
        log.warning("stop: could not confirm order %s's state after cancel: %s", order_id, e)
        return "needs_attention", 0
    st = str(o.get("status") or "").lower()
    if st == "filled":
        return "filled", 0    # trust the label alone — no dependency on exec_quantity being present
    if st in ("partially_filled", "canceled", "rejected", "expired"):
        # exec_quantity is read unconditionally, not gated on the status
        # string being literally "partially_filled" — a broker reporting the
        # post-cancel state of a partial fill as plain "canceled" while still
        # carrying a nonzero exec_quantity must not fall through to a full-
        # quantity resubmit; that is the exact over-close bug, just triggered
        # by a different status label instead of a failed cancel.
        exec_qty = teng._f(o.get("exec_quantity")) or 0.0
        remaining = quantity - exec_qty
        return ("filled", 0) if remaining <= 0 else ("resubmit", remaining)
    # Still "open"/"pending" (or some status we don't recognize) even after a
    # cancel attempt — that is not a state the ladder can safely act on.
    return "needs_attention", 0


async def _run_stop_exit_ladder(client, account_id, w, *, symbol, strategy, legs,
                                is_single, entry_type, quantity, tick, first_price):
    """Once the stop has fired: a fresh, live-quoted marketable limit first —
    real, bounded prices, what usually clears close to mid with price
    improvement on a multileg book. If it stalls, the SAME resting order is
    re-quoted in place via MODIFY (not cancelled and replaced) — cheaper, and
    it keeps one continuous order the orders panel/history can track — for up
    to STOP_MAX_REQUOTES chases. Only after all of those still haven't
    cleared does it freeze, alert, and guarantee the exit at a genuine
    unbounded market order: no limit, bounded or not, can ever GUARANTEE a
    fill, and a stop that never exits on a runaway move is worse than one
    that pays the full spread to actually get out.

    Every stall — a failed modify, a failed cancel, anything that isn't a
    clean confirmed status — is resolved through _resolve_stalled_stop before
    the next order goes out. Never a blind resubmit for the original
    quantity, which can over-close a partially-filled position into a naked
    one on the excess."""
    if _is_superseded(w):
        # A cancel-signal already closed this entry out-of-band between the
        # breach firing and the ladder actually starting — nothing left here
        # for a stop to protect.
        w["state"] = "canceled_by_signal"
        _checkpoint_watcher(w)
        return
    order_id, rej, why = await _submit_stop_exit(
        client, account_id, symbol=symbol, strategy=strategy, legs=legs,
        is_single=is_single, entry_type=entry_type, quantity=quantity,
        entry_order_id=w.get("entry_order_id"), close_px=first_price)
    w["stop_exit_price"] = first_price
    w["stop_order_id"] = order_id
    w["stop_market_fallback"] = False
    if rej:
        w["state"] = "stop_rejected"
        w["stop_note"] = why
        _checkpoint_watcher(w)
        return
    w["state"] = "stop_placed"
    _checkpoint_watcher(w)
    remaining = quantity

    for _requote in range(tcfg.STOP_MAX_REQUOTES):
        for _tick in range(tcfg.STOP_ESCALATE_AFTER_TICKS):
            await asyncio.sleep(_STOP_INTERVAL)
            if _is_superseded(w):
                w["state"] = "canceled_by_signal"
                _checkpoint_watcher(w)
                return
            try:
                o = await client.get_order(account_id, order_id)
            except Exception:
                continue
            st = str(o.get("status") or "").lower()
            if st == "filled":
                w["state"] = "stop_filled"
                _checkpoint_watcher(w)
                return
            if st in ("rejected", "canceled", "expired"):
                break   # dead order — resolve immediately rather than waiting out the tick budget

        px = await _package_price(client, symbol, legs)
        fresh_px = teng.stop_exit_price(px, entry_type, tick) if px else None
        modify_ok = False
        if fresh_px is not None:
            try:
                await client.modify_order(account_id, order_id, price=fresh_px)
                modify_ok = True
                txn("order modified", account=account_id, order_id=order_id, price=fresh_px,
                    via="stop-ladder requote")
            except Exception as e:
                log.warning("stop: modify failed for %s (may have already filled): %s", order_id, e)
        if modify_ok:
            w["stop_exit_price"] = fresh_px
            w["state"] = "stop_requoted"
            _checkpoint_watcher(w)
            continue   # same order_id, same tracked order — just a fresh price

        # Modify didn't happen (no live quote, or the modify call itself
        # failed) — get ground truth before touching this order again.
        outcome, remaining = await _resolve_stalled_stop(client, account_id, order_id, remaining)
        if outcome == "filled":
            w["state"] = "stop_filled"
            _checkpoint_watcher(w)
            return
        if outcome == "needs_attention":
            w["state"] = "stop_needs_attention"
            w["stop_note"] = (f"order {order_id} left an unconfirmed final state while requoting — "
                              f"refusing to resubmit and risk closing more than is actually open; "
                              f"needs manual review")
            _checkpoint_watcher(w)
            return
        # Confirmed dead (not filled) — the old order is gone, so this one
        # requote has to be a fresh submission rather than a modify.
        px = await _package_price(client, symbol, legs)
        fresh_px = teng.stop_exit_price(px, entry_type, tick) if px else None
        if fresh_px is None:
            break   # no live quote left to re-cross against — freeze and go to market
        order_id, rej, why = await _submit_stop_exit(
            client, account_id, symbol=symbol, strategy=strategy, legs=legs,
            is_single=is_single, entry_type=entry_type, quantity=remaining,
            entry_order_id=w.get("entry_order_id"), close_px=fresh_px)
        w["stop_exit_price"] = fresh_px
        w["stop_order_id"] = order_id
        w["state"] = "stop_requoted"
        if rej:
            w["state"] = "stop_rejected"
            w["stop_note"] = why
            _checkpoint_watcher(w)
            return
        _checkpoint_watcher(w)

    # Exhausted every bounded re-cross attempt. Freeze: stop trying to chase
    # a moving book with a bounded price and guarantee the exit instead. The
    # same ground-truth check still applies first — the market fallback must
    # never risk closing an already-filled (or over-closed) position either —
    # and the fallback itself gets a distinct tag so it's visibly flagged in
    # the orders/history table as what it is, not a routine bounded fill.
    outcome, remaining = await _resolve_stalled_stop(client, account_id, order_id, remaining)
    if outcome == "filled":
        w["state"] = "stop_filled"
        _checkpoint_watcher(w)
        return
    if outcome == "needs_attention":
        w["state"] = "stop_needs_attention"
        w["stop_note"] = (f"order {order_id} left an unconfirmed final state before the market "
                          f"fallback — refusing to submit and risk an over-close; needs manual review")
        _checkpoint_watcher(w)
        return
    if await _in_extended_session(client):
        # The broker refuses market orders outside the regular session: no
        # fallback — flag it; the next guardian pass (or a human) retries
        # with a fresh limit.
        w["state"] = "stop_needs_attention"
        w["stop_note"] = (f"no bounded fill after {tcfg.STOP_MAX_REQUOTES} re-quotes in the extended "
                          f"session — market orders aren't accepted until 09:30; close it manually "
                          f"or it is retried with a fresh limit")
        _checkpoint_watcher(w)
        return
    market_id, rej, why = await _submit_stop_exit(
        client, account_id, symbol=symbol, strategy=strategy, legs=legs,
        is_single=is_single, entry_type=entry_type, quantity=remaining,
        entry_order_id=w.get("entry_order_id"), market=True, tag_prefix="torqueStopMkt")
    w["stop_order_id"] = market_id
    w["stop_market_fallback"] = True
    w["state"] = "stop_rejected" if rej else "stop_market_placed"
    w["stop_note"] = (why if rej else
                      f"no bounded fill after {tcfg.STOP_MAX_REQUOTES} re-quotes — exited at "
                      f"market to guarantee the stop; verify the fill price")
    _checkpoint_watcher(w)


async def _monitor_stop(client, account_id, w, *, legs, symbol, strategy, is_single,
                        entry_type, entry_fill, stop_pct, tick, quantity, close_order_id):
    """Poll the package's fair value; cross out if it loses `stop_pct`% of entry.

    One deliberate refusal, DJX-driven: the trigger reads the MID, not the bid
    — a wide package is underwater by half its spread the moment it fills, and
    a bid-based stop would fire instantly. If the book is wider than
    STOP_MAX_EXIT_SPREAD_PCT when the stop trips, the first tick does NOT dump
    into it — but this refusal isn't permanent: staying blocked for
    STOP_ESCALATE_AFTER_TICKS ticks running hands off to the same bounded exit
    ladder everyone else gets (see _run_stop_exit_ladder), because a loss
    parked open indefinitely is worse than one bounded crossing.
    """
    deadline = time.time() + _WATCH_TIMEOUT
    blocked_ticks = 0
    while time.time() < deadline:
        await asyncio.sleep(_STOP_INTERVAL)
        if _is_superseded(w):
            # A cancel-signal already closed this position out-of-band —
            # stop watching it for a stop-loss that no longer applies to
            # anything open.
            w["state"] = "canceled_by_signal"
            _checkpoint_watcher(w)
            return
        if close_order_id:                       # target already hit → nothing to protect
            try:
                o = await client.get_order(account_id, close_order_id)
                if str(o.get("status") or "").lower() == "filled":
                    w["state"] = "closed_at_target"
                    _checkpoint_watcher(w)
                    return
            except Exception:
                pass
        px = await _package_price(client, symbol, legs)
        if not px:
            continue
        mark = px.get("abs_mid")
        w["mark"] = mark
        # Exit values follow the clock for extended-hours tickers: the extended
        # stop inside the extended session, the order's own stop otherwise.
        live_pct = await _session_stop_pct(client, symbol, stop_pct)
        w["stop_pct_live"] = live_pct
        if not teng.stop_breached(mark, entry_fill, entry_type, live_pct):
            continue

        sp = teng.package_spread_pct(px)
        if sp is not None and sp > tcfg.STOP_MAX_EXIT_SPREAD_PCT:
            blocked_ticks += 1
            if blocked_ticks < tcfg.STOP_ESCALATE_AFTER_TICKS:
                w["state"] = "stop_blocked_wide_market"
                w["stop_note"] = (f"stop hit (mark {mark}) but the package bid/ask is {sp:.0f}% of mid — "
                                  f"crossing would cost more than the stop saves; holding and re-checking")
                continue
            # stayed too wide too long — stop waiting for it to improve and
            # start the same bounded ladder as any other breach
        exit_px = teng.stop_exit_price(px, entry_type, tick)
        if exit_px is None:
            continue

        protect_qty = quantity
        if close_order_id:
            # The resting profit-target close might already be sitting
            # partially filled (naturally, or because the caller cancelled it
            # by hand right as the stop fired) — cancelling it blind and then
            # sizing the stop-exit for the ORIGINAL full quantity closes
            # units that TP already closed, over-closing into a fresh naked
            # position on the excess. Same ground-truth resolution the ladder
            # itself uses, applied here to the TP order before handing off.
            outcome, protect_qty = await _resolve_stalled_stop(client, account_id, close_order_id, quantity)
            _CLOSE_GUARD.pop(str(close_order_id), None)
            if outcome == "filled":
                # TP already fully closed the position (e.g. it filled in the
                # same window the stop just breached in) — nothing left to
                # protect, and a stop-exit here would open a naked position
                # from nothing.
                w["state"] = "closed_at_target"
                _checkpoint_watcher(w)
                return
            if outcome == "needs_attention":
                w["state"] = "stop_needs_attention"
                w["stop_note"] = (f"could not confirm the profit-target close {close_order_id}'s "
                                  f"final state before handing off to the stop — refusing to guess "
                                  f"how much is actually still open; needs manual review")
                _checkpoint_watcher(w)
                return

        await _run_stop_exit_ladder(
            client, account_id, w, symbol=symbol, strategy=strategy, legs=legs,
            is_single=is_single, entry_type=entry_type, quantity=protect_qty, tick=tick,
            first_price=exit_px)
        return


async def _watch_and_close(client, account_id, entry_id, w, *, is_single, legs,
                           symbol, strategy, entry_type, pct, tick, quantity,
                           close_client=False, floor_pct=1.0, stop_pct=None,
                           auto_close=True):
    """Background: poll the entry until it fills, then place the close (with
    retries if the freshly-filled position isn't settled yet). Updates `w`.

    close_client=True means this watcher owns a per-user broker client and must
    close it when done (the house client is shared and must never be closed)."""
    try:
        filled = await _poll_fill(client, account_id, entry_id,
                                  timeout=_WATCH_TIMEOUT, interval=_WATCH_INTERVAL)
        fst = str(filled.get("status") or "").lower()
        w["entry_status"] = fst or "unknown"
        if fst != "filled":
            w["state"] = "entry_not_filled"
            return
        # Tradier reports avg_fill_price as NEGATIVE for a filled multileg credit
        # order (confirmed live 2026-09-22: submitted price=6.6, avg_fill_price=
        # -6.6) even though every price this module computes is an unsigned
        # premium (direction lives in entry_type, never in the sign). Fed
        # unabsed into close_target_price()'s credit branch, a negative entry
        # drives the target negative, which trips the "floor at one tick" guard
        # meant for pct>=100% edge cases — silently returning the cheapest tick
        # (e.g. $0.05) instead of the real ~70%-of-credit buyback.
        entry_fill = abs(teng._f(filled.get("avg_fill_price")) or 0.0)
        w["entry_fill"] = entry_fill
        _checkpoint_watcher(w)
        close_order_id = None

        if auto_close:
            close_px = teng.close_target_price(float(entry_fill), entry_type, pct, tick,
                                               **_fee_kw(symbol, legs))
            w["close_target_price"] = close_px
            payload = _build_close_payload(
                account_id=account_id, symbol=symbol, strategy=strategy, legs=legs,
                is_single=is_single, entry_type=entry_type, close_px=close_px,
                quantity=quantity, entry_order_id=entry_id)
            placed = False
            for attempt in range(_CLOSE_RETRIES):
                close = await _submit(client, account_id, payload)
                crej, cwhy = _is_rejected(close)
                if not crej:
                    placed = True
                    close_order_id = str(close.get("id") or "")
                    w["close_order_id"] = close_order_id
                    # Arm the modify guard: editing this order in the orders panel
                    # must re-apply the same floor /torque/place enforced.
                    if close_order_id:
                        _CLOSE_GUARD[close_order_id] = {
                            "symbol": symbol.upper(), "entry_type": entry_type,
                            "entry_fill": float(entry_fill), "tick": tick,
                            "floor_pct": float(floor_pct), **_fee_kw(symbol, legs),
                            # captured now, so an edit stays floor-checked even
                            # if the ticker setup is later unavailable
                            "spread_scaled": tcfg.close_target_spread_scaled(symbol),
                        }
                    break
                w["close_reason"] = cwhy
                # position may not be settled the instant the entry fills — retry
                if "position" in (cwhy or "").lower() and attempt < _CLOSE_RETRIES - 1:
                    await asyncio.sleep(_CLOSE_RETRY_DELAY)
                    continue
                break
            w["state"] = "close_placed" if placed else "close_rejected"
            _checkpoint_watcher(w)
            if not placed and not stop_pct:
                return

        if stop_pct:
            w["stop_loss_pct"] = float(stop_pct)
            await _monitor_stop(
                client, account_id, w, legs=legs, symbol=symbol, strategy=strategy,
                is_single=is_single, entry_type=entry_type, entry_fill=entry_fill,
                stop_pct=float(stop_pct), tick=tick, quantity=quantity,
                close_order_id=close_order_id)
    except Exception as e:                       # never let the task die silently
        log.warning("auto-close watcher failed for %s: %s", entry_id, e)
        w["state"] = "error"
        w["close_reason"] = str(e)
    finally:
        w["done"] = True
        _checkpoint_watcher(w)
        if close_client:
            try:
                await client.close()
            except Exception:
                pass


_WORKING_STATES = {"open", "pending", "partially_filled", "calculated", "accepted", "queued", "received"}
# Statuses that record what TORQUE did to a signal order (not a broker state)
# — the broker poll must not overwrite them with the entry's raw status
# (e.g. "filled" for a position a cancel signal then closed at market).
_TORQUE_ACTION_STATUSES = {"closed_at_market", "closing_at_limit", "close_rejected", "needs_attention"}


# ── bracket status + the stop guardian's view, for the Orders panel ───────
_GUARD_VIEW: dict[str, tuple[float, dict, dict]] = {}
_GUARD_LABEL = {
    "watching": "SL by guardian", "broker_stop": "SL by guardian", "wide_book": "SL by guardian",
    "no_quote": "SL by guardian", "exiting": "guardian exiting", "exited": "closed by guardian",
    "sl_off": "no SL (turned off)", "past_stop_alert": "past stop — alert only",
    "unconfirmed": "no SL (unconfirmed spread)", "watcher_managed": "SL by watcher",
    "no_settings": "SL pending", "needs_attention": "guardian needs attention",
    "outside_session": "SL deferred to the open",
}


async def _guardian_view(akey: str) -> tuple[dict, dict]:
    """(guard row by option symbol, ticker -> SL enabled) for an account,
    cached ~10s so the 4s orders poll doesn't hit the database every time."""
    hit = _GUARD_VIEW.get(akey)
    if hit and time.time() - hit[0] < 10:
        return hit[1], hit[2]
    by_sym: dict = {}
    for r in await supabase_admin.get_guarded_positions(akey) or []:
        for sym in r.get("symbols") or []:
            by_sym[str(sym).upper()] = r
    settings = {str(r.get("ticker") or "").upper(): bool(r.get("enabled"))
                for r in await supabase_admin.get_sl_settings(akey) or []
                if guardian.sl_saved_row(r)}
    _GUARD_VIEW[akey] = (time.time(), by_sym, settings)
    return by_sym, settings


def _guard_suffix(sym: str, by_sym: dict, settings: dict) -> str:
    r = by_sym.get(sym)
    if r:
        return _GUARD_LABEL.get(str(r.get("state") or ""), "SL by guardian")
    t = guardian.ticker_of(sym)
    if t is None:
        return "no SL"
    return "SL by guardian" if settings.get(t, True) else "no SL (turned off)"


def _bracket_label(o: dict, by_sym: dict, settings: dict) -> str | None:
    """What a bracket (oto/otoco) actually has live, from its LEGS — the
    parent's own status doesn't say whether the entry filled or which exits
    are still working. None for a non-bracket order."""
    if str(o.get("class") or "").lower() not in _BRACKET_CLASSES:
        return None
    legs = guardian._legs_of(o)
    if not legs:
        return None
    est, filled, _open = _entry_state(o)
    if not filled:
        return "pending" if est in _WORKING_STATES else est
    tp = next((lg for lg in legs[1:] if str(lg.get("type") or "").lower() == "limit"), None)
    sl = next((lg for lg in legs[1:] if str(lg.get("type") or "").lower() in ("stop", "stop_limit")), None)

    def st(lg):
        return str((lg or {}).get("status") or "").lower()
    if st(tp) == "filled":
        return "closed · TP"
    if st(sl) == "filled":
        return "closed · SL"
    live_tp, live_sl = st(tp) in _WORKING_STATES, st(sl) in _WORKING_STATES
    if live_tp and live_sl:
        return "filled · TP + SL live"
    if live_sl:
        return "filled · SL live"
    suffix = _guard_suffix(str(legs[0].get("option_symbol") or "").upper(), by_sym, settings)
    return f"filled · TP live · {suffix}" if live_tp else f"filled · {suffix}"


def _signal_status_code(o: dict) -> str:
    """torque_orders.status for a signal order — read from the entry leg for
    a bracket (pending / filled / closed_tp / closed_sl / canceled …)."""
    if str(o.get("class") or "").lower() in _BRACKET_CLASSES and guardian._legs_of(o):
        lab = _bracket_label(o, {}, {}) or ""
        if lab.startswith("closed · TP"):
            return "closed_tp"
        if lab.startswith("closed · SL"):
            return "closed_sl"
        est, filled, _open = _entry_state(o)
        return "filled" if filled else est
    return str(o.get("status") or "").lower()


async def _known_signal_orders() -> dict[str, str | None]:
    """entry_order_id -> recorded status for Reflex orders from the last
    24h, cached _SIGNAL_ORDERS_TTL. On a read failure keeps serving the last
    good copy — the orders panel must never break over this."""
    now = time.time()
    if now - _SIGNAL_ORDERS["t"] < _SIGNAL_ORDERS_TTL:
        return _SIGNAL_ORDERS["status"]
    try:
        rows = await supabase_admin.get_recent_torque_orders()
    except Exception:
        rows = None
    if rows is not None:
        _SIGNAL_ORDERS["status"] = {str(r.get("entry_order_id")): r.get("status") for r in rows
                                    if r.get("entry_order_id")}
    _SIGNAL_ORDERS["t"] = now
    return _SIGNAL_ORDERS["status"]


async def _record_signal_order_status(order_id: str, status: str, reason: str | None = None) -> None:
    """Persist a signal order's new status (skipping ones that record a Torque
    action) and update the local cache so it isn't rewritten every poll."""
    current = _SIGNAL_ORDERS["status"].get(order_id)
    if current in _TORQUE_ACTION_STATUSES:
        return
    try:
        await supabase_admin.update_torque_order_status(
            order_id, status, (reason.strip() if isinstance(reason, str) else reason))
        _SIGNAL_ORDERS["status"][order_id] = status
    except Exception as e:
        log.warning("torque_orders status sync failed for %s: %s", order_id, e)


# ── stop-loss setting per account + ticker (the page's toggle, saved) ──────
class SLSettingRequest(BaseModel):
    symbol: str
    enabled: bool
    pct: float | None = Field(default=None, gt=0, lt=100)
    account_id: str | None = None


async def _sl_account_key(request: Request, user: dict, account_id: str | None) -> str:
    """The broker-account key whose Supabase-held settings this caller may read
    or write. A signed-in user's request account_id is IGNORED: it is only ever
    the account resolved from their own broker connection (saved id, else the
    broker profile's), so nobody can address another user's account. The
    admin/dev (house) path may still name one."""
    if user.get("auth") not in ("admin", "dev"):     # allow-list: only the house path may name one
        account_id = None
    broker, client, aid, per_user = await _resolve_torque_broker(request, user, account_id)
    try:
        return guardian.account_key(client, aid)
    finally:
        if per_user:
            await client.close()


class AccountSettingsRequest(BaseModel):
    reflex_enabled: bool | None = None        # REFLEX EXEC switch
    reflex_sl_enabled: bool | None = None     # REFLEX SL switch
    account_id: str | None = None


@router.get("/torque/account-settings", dependencies=_GATE)
async def torque_account_settings_get(request: Request, account_id: str | None = None,
                                      user: dict = Depends(get_current_user)):
    """This user's broker-account settings: Reflex execution on/off (the
    header switch) and the Reflex max $ per trade. Polled by the page so a
    change on one device shows on the others."""
    key = await _sl_account_key(request, user, account_id)
    row = await supabase_admin.get_account_settings(key)
    if row is None:
        raise HTTPException(503, "couldn't read the account settings")
    return {"reflex_enabled": row.get("reflex_enabled") is not False,
            "reflex_sl_enabled": row.get("reflex_sl_enabled") is not False,
            "reflex_max_trade_usd": row.get("reflex_max_trade_usd")}


@router.post("/torque/account-settings", dependencies=_GATE)
async def torque_account_settings_set(req: AccountSettingsRequest, request: Request,
                                      user: dict = Depends(get_current_user)):
    if req.reflex_enabled is None and req.reflex_sl_enabled is None:
        raise HTTPException(400, "nothing to change")
    key = await _sl_account_key(request, user, req.account_id)
    row = {"account_key": key, "updated_by": str(user.get("id") or ""),
           "updated_at": datetime.now(timezone.utc).isoformat()}
    if req.reflex_enabled is not None:
        row["reflex_enabled"] = bool(req.reflex_enabled)
    if req.reflex_sl_enabled is not None:
        row["reflex_sl_enabled"] = bool(req.reflex_sl_enabled)
    ok = await supabase_admin.upsert_account_settings(row)
    if not ok:
        raise HTTPException(502, "could not save the setting")
    _ACCOUNT_ROW_LKG.pop(key, None)
    _REFLEX_SL_LKG.pop(key, None)
    out: dict = {}
    if req.reflex_enabled is not None:
        txn("reflex execution switched", account=key, enabled=req.reflex_enabled, user=user.get("id"))
        out["reflex_enabled"] = bool(req.reflex_enabled)
    if req.reflex_sl_enabled is not None:
        txn("reflex stop-loss switched", account=key, enabled=req.reflex_sl_enabled, user=user.get("id"))
        out["reflex_sl_enabled"] = bool(req.reflex_sl_enabled)
    return out


_ALERT_STYLES = ("fanfare", "siren", "chime", "klaxon", "arcade", "off")


def _alert_style() -> str:
    st = (get_settings().torque_reflex_alert or "fanfare").strip().lower()
    return st if st in _ALERT_STYLES else "fanfare"


@router.get("/torque/signals", dependencies=_GATE)
async def torque_signals(limit: int = 20):
    """Latest Reflex signals Torque received, newest first, with
    the outcome it reached (placed / dropped / cancel_processed; null while
    still being processed). The page polls this to play its arrival alert —
    a refusal never creates an order, so the orders feed can't show it."""
    rows = await supabase_admin.get_recent_reflex_signals(max(1, min(int(limit), 50)))
    return {"signals": rows or [], "ok": rows is not None}


@router.get("/torque/sl-setting", dependencies=_GATE)
async def torque_sl_setting_get(symbol: str, request: Request, account_id: str | None = None,
                                user: dict = Depends(get_current_user)):
    """The page's saved exit settings for this ticker on the caller's broker
    account: stop-loss (enabled / pct / saved) and take-profit (tp_enabled /
    tp_pct / tp_saved). The stop guardian applies the stop-loss half to every
    non-Reflex position in the ticker, including ones opened outside Torque.
    Never saved = on, at the ticker's default (torque_tickers_setup)."""
    sym = symbol.upper()
    key = await _sl_account_key(request, user, account_id)
    rows = await supabase_admin.get_sl_settings(key)
    row = next((r for r in (rows or []) if str(r.get("ticker") or "").upper() == sym), None) or {}
    default_pct = guardian.default_stop_pct(sym)
    ext_sl, ext_tp = await ext_exit_pcts(sym)
    out = {"symbol": sym, "enabled": True, "pct": default_pct, "saved": False,
           "tp_enabled": True, "tp_pct": tcfg.close_target_default(sym), "tp_saved": False,
           "ext_sl_pct": ext_sl, "ext_tp_pct": ext_tp}
    if row and guardian.sl_saved_row(row):
        pct = row.get("pct")
        out.update(enabled=bool(row.get("enabled")), saved=True,
                   pct=float(pct) if pct is not None else default_pct)
    if row.get("tp_enabled") is not None:
        tp = row.get("tp_pct")
        out.update(tp_enabled=bool(row["tp_enabled"]), tp_saved=True,
                   tp_pct=float(tp) if tp is not None else out["tp_pct"])
    return out


@router.post("/torque/sl-setting", dependencies=_GATE)
async def torque_sl_setting_set(req: SLSettingRequest, request: Request,
                                user: dict = Depends(get_current_user)):
    sym = req.symbol.upper()
    if sym not in tcfg.known_tickers():
        raise HTTPException(400, f"{sym} is not a configured Torque ticker")
    key = await _sl_account_key(request, user, req.account_id)
    ok = await supabase_admin.upsert_sl_setting({
        "account_key": key, "ticker": sym, "enabled": bool(req.enabled),
        "pct": req.pct, "sl_saved": True, "updated_by": str(user.get("id") or ""),
    })
    if not ok:
        raise HTTPException(502, "could not save the stop-loss setting")
    txn("stop-loss setting saved", account=key, ticker=sym, enabled=req.enabled, pct=req.pct,
        user=user.get("id"))
    return {"symbol": sym, "enabled": bool(req.enabled), "pct": req.pct, "saved": True}


class TPSettingRequest(BaseModel):
    symbol: str
    enabled: bool
    pct: float | None = Field(default=None, ge=1, le=500)
    account_id: str | None = None


@router.post("/torque/tp-setting", dependencies=_GATE)
async def torque_tp_setting_set(req: TPSettingRequest, request: Request,
                                user: dict = Depends(get_current_user)):
    """Save the page's take-profit (auto-close) toggle + % for this ticker on
    the caller's broker account — same row as the stop-loss setting, only the
    tp_* columns are written (a TP save never marks stop-loss as saved)."""
    sym = req.symbol.upper()
    if sym not in tcfg.known_tickers():
        raise HTTPException(400, f"{sym} is not a configured Torque ticker")
    if not req.enabled and tcfg.close_target_required(sym):
        raise HTTPException(400, f"auto-close is required for {sym} and can't be turned off")
    key = await _sl_account_key(request, user, req.account_id)
    ok = await supabase_admin.upsert_sl_setting({
        "account_key": key, "ticker": sym, "tp_enabled": bool(req.enabled),
        "tp_pct": req.pct, "updated_by": str(user.get("id") or ""),
    })
    if not ok:
        raise HTTPException(502, "could not save the take-profit setting")
    txn("take-profit setting saved", account=key, ticker=sym, enabled=req.enabled, pct=req.pct,
        user=user.get("id"))
    return {"symbol": sym, "tp_enabled": bool(req.enabled), "tp_pct": req.pct, "tp_saved": True}


@router.get("/torque/orders", dependencies=_GATE)
async def torque_orders(request: Request, account_id: str | None = None,
                        user: dict = Depends(get_current_user)):
    """Feeds the bottom orders panel from the caller's own broker account:
    `orders` = live/working only, `watchers` = active auto-close watchers, and
    `history` = every Torque-tagged order today at any status (the account-wide
    Past Orders list, identical from any tab)."""
    broker, client, aid, per_user = await _resolve_torque_broker(request, user, account_id)
    await _require_tradier(broker, client, per_user, "the orders panel")
    try:
        try:
            raw = await client.get_orders(aid)
        except Exception as e:
            raise HTTPException(502, f"orders fetch failed: {e}")
        orders = []
        history = []
        signal_status = await _known_signal_orders()
        akey = guardian.account_key(client, aid)
        g_by_sym, g_settings = await _guardian_view(akey)
        for o in raw:
            st = str(o.get("status") or "").lower()
            tag = str(o.get("tag") or "")
            oid = str(o.get("id") or "")
            is_signal = oid in signal_status
            row = {
                "id": oid, "symbol": o.get("symbol"),
                "class": o.get("class"), "type": o.get("type"), "side": o.get("side"),
                "status": st,
                "quantity": teng._f(o.get("quantity")), "exec_quantity": teng._f(o.get("exec_quantity")),
                "price": teng._f(o.get("price")), "avg_fill_price": teng._f(o.get("avg_fill_price")),
                "duration": o.get("duration"), "tag": tag,
                "create_date": o.get("create_date"),
                "reflex_signal": is_signal,
                # what a bracket actually has live (entry / TP / SL / guardian)
                "bracket_status": _bracket_label(o, g_by_sym, g_settings),
            }
            if st in _WORKING_STATES:
                orders.append({**row, "working": True})
            # Past Orders: EVERY Torque order on this account today, any status
            # (pending → filled/canceled/rejected/expired). Account-scoped, so it's the
            # same list from every tab, and the status is the broker's own — no per-tab
            # tracking to drift. Torque tags its orders "torque…" / "torqueClose…", but
            # Tradier drops the tag on OTOCO brackets, so Reflex orders are also
            # recognised by id (torque_orders).
            if tag.lower().startswith("torque") or is_signal:
                history.append(row)
            # The broker is the source of truth: carry any status change on a
            # signal order (a fill, a cancel done here or directly at the broker,
            # expiry) into torque_orders.
            code = _signal_status_code(o) if is_signal else ""
            if is_signal and code and signal_status.get(oid) != code:
                await _record_signal_order_status(
                    oid, code, row["bracket_status"] or o.get("reason_description"))
        orders.sort(key=lambda x: x.get("create_date") or "", reverse=True)
        history.sort(key=lambda x: x.get("create_date") or "", reverse=True)
        history = history[:100]
        # Show watchers that are still PENDING a close (entry not yet confirmed
        # closed) AND belong to THIS caller — _WATCHERS is process-global and
        # shared across users, so scope by uid or another user's in-flight
        # auto-close would leak into this response. Once the close order is live
        # it shows as a working order above, so drop watchers that already placed
        # their close. `stop_needs_attention` is a deliberate exception: it means
        # the stop-exit ladder refused to resubmit rather than risk an over-close,
        # so nothing is on the book to show as a working order — the watcher
        # itself is the only place this ever becomes visible, and it must stay
        # visible until a human clears it. `task`/`uid` are internal — never
        # returned to the client.
        my_uid = user.get("id")
        watchers = [{k: v for k, v in w.items() if k not in ("task", "uid")}
                    for w in _WATCHERS.values()
                    if w.get("state") in ("watching_fill", "stop_needs_attention")
                    and w.get("uid") == my_uid]
        # Positions the stop guardian is tracking on this account (any source).
        guarded = list({r["unit_key"]: {k: r.get(k) for k in ("unit_key", "ticker", "symbols", "source",
                                                             "state", "note", "stop_pct")}
                        for r in g_by_sym.values()}.values())
        return {"account_id": aid, "orders": orders, "watchers": watchers, "history": history,
                "guardian": guarded}
    finally:
        if per_user:
            await client.close()


@router.post("/torque/cancel/{order_id}", dependencies=_GATE)
async def torque_cancel(order_id: str, request: Request, account_id: str | None = None,
                        user: dict = Depends(get_current_user)):
    """Cancel a working order (entry or close) from the orders panel."""
    broker, client, aid, per_user = await _resolve_torque_broker(request, user, account_id)
    await _require_tradier(broker, client, per_user, "cancelling an order")
    try:
        try:
            resp = await client.cancel_order(aid, order_id)
        except Exception as e:
            raise HTTPException(502, f"cancel failed: {e}")
        txn("order cancel requested", account=aid, order_id=order_id, via="torque panel",
            user=user.get("id"))
        if str(order_id) in await _known_signal_orders():
            await _record_signal_order_status(str(order_id), "canceled", "cancelled manually in Torque")
        return {"order_id": order_id, "result": resp}
    finally:
        if per_user:
            await client.close()


class ModifyRequest(BaseModel):
    price: float
    duration: str | None = None
    account_id: str | None = None
    symbol: str | None = None     # underlying — lets the new price snap to its legal step
    order_class: str | None = None  # Tradier order class; "multileg" = a spread (base step)


def _enforce_close_floor_on_modify(order_id: str, new_price: float) -> None:
    """Reject an edit that pushes a profit-target close below the ticker's floor.

    debit  close = SELL to close → a LOWER price is a smaller profit → floor is a
                   MINIMUM price.
    credit close = BUY to close  → a HIGHER price keeps less of the credit → the
                   floor is a MAXIMUM price.
    Unknown orders (not placed by this process, or a native OTO close) pass
    through — we have no entry fill to measure against.
    """
    g = _CLOSE_GUARD.get(order_id)
    if not g:
        return
    scaled = g["spread_scaled"] if "spread_scaled" in g else tcfg.close_target_spread_scaled(g["symbol"])
    if not scaled:
        return
    floor_px = teng.close_target_price(g["entry_fill"], g["entry_type"],
                                       g["floor_pct"], g["tick"],
                                       legs=g.get("legs", 1),
                                       fee_per_contract=g.get("fee_per_contract", 0.0))
    too_low = g["entry_type"] != "credit" and new_price < floor_px
    too_high = g["entry_type"] == "credit" and new_price > floor_px
    if too_low or too_high:
        raise HTTPException(400, (
            f"{g['symbol']}: close target must stay at or beyond {floor_px} "
            f"(≥{g['floor_pct']:.0f}% of the {g['entry_type']} entry fill "
            f"{g['entry_fill']}). A closer target prices the order inside the "
            f"package bid/ask and can never fill."))


@router.post("/torque/modify/{order_id}", dependencies=_GATE)
async def torque_modify(order_id: str, req: ModifyRequest, request: Request,
                        user: dict = Depends(get_current_user)):
    """Change a working order's limit price (and optionally duration).

    If this is a Torque profit-target close on a floor-enforced ticker (DJX), the
    same floor /torque/place applied is re-applied here — otherwise the orders
    panel would be a trivial bypass: place at the clamped 60% target, then edit
    the close down to 5% and get an order that can never fill."""
    broker, client, aid, per_user = await _resolve_torque_broker(request, user, req.account_id)
    await _require_tradier(broker, client, per_user, "modifying an order")
    # Same snap as /torque/place: the ticker's legal increment at this price.
    # Underlying from the page, else from Torque's own record of its closes.
    price = float(req.price)
    guard = _CLOSE_GUARD.get(str(order_id)) or {}
    sym = (req.symbol or guard.get("symbol") or "").upper()
    # Only snap with a step we actually know: the ticker's setup row, else the
    # tick this close was placed with. Never a default — without the setup that
    # would round a penny-quoted DJX 2.68 to 2.70.
    step = (tcfg.structure_tick(sym, single=(req.order_class or "").lower() != "multileg")
            if sym in tcfg.known_tickers() else guard.get("tick"))
    if step:
        snapped = teng.round_to_tick(price, step)
        if snapped > 0:
            price = snapped
    _enforce_close_floor_on_modify(str(order_id), price)
    try:
        try:
            resp = await client.modify_order(aid, order_id, price=price, duration=req.duration)
        except Exception as e:
            raise HTTPException(502, f"modify failed: {e}")
        txn("order modified", account=aid, order_id=order_id, price=price,
            duration=req.duration, via="torque panel", user=user.get("id"))
        return {"order_id": order_id, "price": price, "result": resp}
    finally:
        if per_user:
            await client.close()


@router.get("/torque/order/{order_id}", dependencies=_GATE)
async def torque_order(order_id: str, request: Request, account_id: str | None = None,
                       user: dict = Depends(get_current_user)):
    broker, client, aid, per_user = await _resolve_torque_broker(request, user, account_id)
    await _require_tradier(broker, client, per_user, "order status")
    try:
        try:
            return await client.get_order(aid, order_id)
        except Exception as e:
            raise HTTPException(502, f"get_order failed: {e}")
    finally:
        if per_user:
            await client.close()


# ── watcher restart recovery (Supabase torque_watchers) ─────────────────────
def _order_matches_leg(order: dict, legs: list[dict]) -> bool:
    """True if a raw Tradier order touches the same option symbol(s) as this
    watcher's position — used to recognize an existing resting close/stop for
    THIS specific entry among everything else on the account. Checks both the
    single-leg shape (top-level `option_symbol`) and the multileg shape (a
    `leg`/`legs` array of per-leg dicts), since we don't control which one a
    resumed row's original order actually used."""
    wanted = {str(l.get("symbol") or "").upper() for l in legs if l.get("symbol")}
    if not wanted:
        return False
    found = set()
    top = order.get("option_symbol") or order.get("symbol")
    if top:
        found.add(str(top).upper())
    sub = order.get("leg") or order.get("legs")
    if isinstance(sub, dict):
        sub = [sub]
    if isinstance(sub, list):
        for lg in sub:
            s = (lg or {}).get("option_symbol") or (lg or {}).get("symbol")
            if s:
                found.add(str(s).upper())
    return bool(wanted & found)


async def _find_resting_order(client, account_id, *, legs, tag_prefix,
                              entry_order_id, strategy) -> dict | None:
    """Reconcile with the broker's OWN order list before a resumed watcher
    places a close or stop-exit from a persisted state that can't be trusted
    to reflect reality: `_checkpoint_watcher` is fire-and-forget and never
    retried, so a real side effect (the close/stop actually submitted) can
    land at the broker while the Supabase row is left one step behind —
    forever, if that write failed rather than merely raced. Blindly trusting
    the stale row's state here is exactly the over-close bug this function
    exists to prevent — same principle as `_resolve_stalled_stop`, just
    applied when there's no specific order id on the row to ground-truth
    against yet.

    Matches on the EXACT tag this entry's own close/stop would have been
    submitted with (`_close_tag`) — not merely the shared prefix or option
    symbol. An old order for a DIFFERENT position that happens to trade the
    identical OCC contract (very plausible: 0DTE signals routinely reuse the
    same strike across a session) must never be mistaken for protecting THIS
    one — in EITHER direction: adopting a stale FILLED order as "already
    closed"/"already stopped out" would silently leave the current position
    with no exit at all, which is worse than the duplicate-order bug this
    function was originally built to prevent. The leg/option-symbol check is
    kept as a second, independent signal on top of the tag match, not a
    substitute for it. Returns the matching order (preferring one still
    working over an already-filled one) or None if nothing for this entry
    exists."""
    expected_tag = _close_tag(tag_prefix, entry_order_id, strategy)
    try:
        orders = await client.get_orders(account_id)
    except Exception as e:
        log.warning("resume: could not list orders to reconcile (%s): %s", tag_prefix, e)
        return None
    candidates = [
        o for o in (orders or [])
        if str(o.get("tag") or "") == expected_tag
        and _order_matches_leg(o, legs)
        and str(o.get("status") or "").lower() in (_WORKING_STATES | {"filled"})
    ]
    if not candidates:
        return None
    for o in candidates:
        if str(o.get("status") or "").lower() in _WORKING_STATES:
            return o
    return candidates[-1]


async def _resume_from_resting_stop(client, account_id, w: dict, stop_order_id) -> None:
    """Shared resume path once a stop-exit order is known (or, via broker
    reconciliation, discovered) to be or have been resting for this watcher —
    ground truth is resolved before it's ever touched again, exactly like an
    in-process stall (`_resolve_stalled_stop`)."""
    w["stop_order_id"] = str(stop_order_id)
    outcome, remaining = await _resolve_stalled_stop(
        client, account_id, stop_order_id, w.get("quantity") or 1)
    if outcome == "filled":
        w["state"] = "stop_filled"
    elif outcome == "needs_attention":
        w["state"] = "stop_needs_attention"
        w["stop_note"] = "restart recovery could not confirm the resting stop order's state"
    else:
        px = await _package_price(client, w["symbol"], w["legs"])
        fresh_px = teng.stop_exit_price(px, w["entry_type"], w["tick"]) if px else None
        if fresh_px is None:
            w["state"] = "stop_needs_attention"
            w["stop_note"] = "restart recovery had no live quote to re-cross against"
        else:
            await _run_stop_exit_ladder(
                client, account_id, w, symbol=w["symbol"], strategy=w["strategy"],
                legs=w["legs"], is_single=w["is_single"], entry_type=w["entry_type"],
                quantity=remaining, tick=w["tick"], first_price=fresh_px)
    _checkpoint_watcher(w)


async def _resume_watcher_from_row(client, account_id, w: dict) -> None:
    """Resume monitoring a watcher reconstructed from a persisted Supabase
    row. Never blindly restarts breach-detection OR places a fresh close from
    a state that doesn't itself carry a specific order id to ground-truth
    against — that can submit a second order on top of one that's already
    resting if a fire-and-forget checkpoint write failed or lagged behind the
    real side effect (see `_find_resting_order`). Always resolves ground
    truth — either from a known order id, or by reconciling with the
    broker's own order list first — exactly like a normal in-process stall."""
    state = w.get("state")
    stop_order_id = w.get("stop_order_id")
    close_order_id = w.get("close_order_id")

    if stop_order_id and state in ("stop_placed", "stop_requoted"):
        await _resume_from_resting_stop(client, account_id, w, stop_order_id)
        return

    if state == "watching_fill":
        # The persisted row says nothing beyond the entry was ever placed —
        # but that's only trustworthy if every checkpoint write along the way
        # actually landed. Reconcile with the broker before believing it: a
        # resting torqueStop-tagged order means the process got all the way
        # to arming a stop before its checkpoints stopped landing; a resting
        # torqueClose-tagged one means at least the profit-target close went
        # out. Only when neither exists is _watch_and_close-from-scratch safe.
        existing_stop = await _find_resting_order(
            client, account_id, legs=w["legs"], tag_prefix="torqueStop",
            entry_order_id=w["entry_order_id"], strategy=w["strategy"])
        if existing_stop:
            w["entry_status"] = "filled"
            await _resume_from_resting_stop(client, account_id, w, existing_stop.get("id"))
            return

        existing_close = await _find_resting_order(
            client, account_id, legs=w["legs"], tag_prefix="torqueClose",
            entry_order_id=w["entry_order_id"], strategy=w["strategy"])
        if existing_close:
            w["entry_status"] = "filled"
            w["close_order_id"] = str(existing_close.get("id") or "")
            w["state"] = "close_placed"
            _checkpoint_watcher(w)
            if w.get("stop_loss_pct"):
                await _monitor_stop(
                    client, account_id, w, legs=w["legs"], symbol=w["symbol"], strategy=w["strategy"],
                    is_single=w["is_single"], entry_type=w["entry_type"],
                    entry_fill=w.get("entry_fill") or 0.0, stop_pct=float(w["stop_loss_pct"]),
                    tick=w["tick"], quantity=w["quantity"], close_order_id=w["close_order_id"])
            else:
                w["done"] = True
                _checkpoint_watcher(w)
            return

        # Genuinely nothing beyond the entry on the broker's own book — safe
        # to resume exactly like a fresh watcher.
        await _watch_and_close(
            client, account_id, w["entry_order_id"], w, is_single=w["is_single"],
            legs=w["legs"], symbol=w["symbol"], strategy=w["strategy"],
            entry_type=w["entry_type"], pct=w.get("close_target_pct"), tick=w["tick"],
            quantity=w["quantity"], floor_pct=w.get("floor_pct", 1.0),
            stop_pct=w.get("stop_loss_pct"), auto_close=w.get("auto_close", True))
        return

    if w.get("stop_loss_pct") and state in ("close_placed", "stop_blocked_wide_market"):
        # Same reconciliation: a stop may already be resting even though the
        # persisted row never advanced past close_placed — the identical
        # lost-checkpoint gap _monitor_stop's own breach-to-ladder handoff can
        # fall into (see _run_stop_exit_ladder's own checkpoint-on-placement).
        existing_stop = await _find_resting_order(
            client, account_id, legs=w["legs"], tag_prefix="torqueStop",
            entry_order_id=w["entry_order_id"], strategy=w["strategy"])
        if existing_stop:
            await _resume_from_resting_stop(client, account_id, w, existing_stop.get("id"))
            return
        # A profit-target close may be resting (close_order_id, re-verified by
        # _monitor_stop itself before acting on it) and a stop is armed —
        # resume live protection the normal way.
        await _monitor_stop(
            client, account_id, w, legs=w["legs"], symbol=w["symbol"], strategy=w["strategy"],
            is_single=w["is_single"], entry_type=w["entry_type"],
            entry_fill=w.get("entry_fill") or 0.0, stop_pct=float(w["stop_loss_pct"]),
            tick=w["tick"], quantity=w["quantity"], close_order_id=close_order_id)
        return

    # Terminal, or nothing left for Torque to do (a resting profit-target
    # close with no stop armed just sits on the broker's own book from here).
    w["done"] = True
    _checkpoint_watcher(w)


async def resume_active_torque_watchers() -> int:
    """Called once at backend startup (see main.py). Every not-yet-done
    watcher gets its own resumed background task; one account with no
    resolvable broker connection (revoked since the watcher was checkpointed,
    say) is logged and skipped, never allowed to block the rest. Returns how
    many were actually resumed, for the startup log line."""
    rows = await supabase_admin.get_active_torque_watchers()
    resumed = 0
    for row in rows:
        entry_order_id = row.get("entry_order_id")
        uid = row.get("uid")
        try:
            resolved = await resolve_client_for_uid(uid) if uid else None
        except Exception as e:
            resolved = None
            log.warning("watcher resume: broker resolve failed for uid=%s: %s", uid, e)
        if not resolved:
            log.warning("watcher resume: no usable broker for %s (uid=%s) — marking needs_attention",
                       entry_order_id, uid)
            # Every row in torque_watchers is per-user by construction (see
            # _checkpoint_watcher) — the flag itself is never persisted, so
            # it has to be re-asserted here for the checkpoint write to fire.
            w = {**row, "per_user": True, "state": "stop_needs_attention",
                "stop_note": "no usable broker connection at restart recovery time", "done": True}
            _checkpoint_watcher(w)
            continue
        _broker, client, account_id = resolved
        w = {**row, "per_user": True, "task": None}
        # The persisted tick is a plain number; re-resolve the ticker's price-
        # aware step so a resumed exit still rounds to a valid increment on
        # either side of $3 (penny-pilot names).
        sym = str(row.get("symbol") or "").upper()
        if sym in tcfg.known_tickers():
            w["tick"] = tcfg.structure_tick(sym, single=bool(row.get("is_single")))
        _WATCHERS[str(entry_order_id)] = w
        w["task"] = asyncio.create_task(_resume_watcher_from_row(client, account_id or row.get("account_id"), w))
        resumed += 1
    return resumed
