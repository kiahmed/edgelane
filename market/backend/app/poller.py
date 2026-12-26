"""Continuous polling loop for EdgeLane MARKET.

Started by main.py lifespan as an `asyncio.Task`. For each configured symbol
every `POLL_INTERVAL_SEC` seconds:

  1. Check market hours (America/New_York, 09:30-16:00 weekdays). If closed,
     sleep (5 min) and re-check — don't burn API quota off-hours.
  2. Fetch spot quote + nearest expiration + full options chain (with greeks).
  3. Normalize raw Tradier contracts -> internal shape used by the math layer.
  4. Run `engine.compute_engine_output(...)`.
  5. Persist per-strike GEX snapshot rows + a bias_decision (if a pick exists).
  6. Cache the engine output in module-level PollerState keyed by symbol;
     /snapshot endpoint reads from here.

Errors from a single symbol's poll are logged and stored on PollerState.last_error
but do NOT crash the loop — Tradier 429s, transient HTTP failures, and parsing
errors are all swallowed per-symbol with a retry on the next interval.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, time, timedelta, timezone
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from . import level_view, supabase_admin

log = logging.getLogger("edgelane.market.poller")


class PollerState:
    """In-memory snapshot cache + polling status. Single instance per process."""

    def __init__(self) -> None:
        self.latest_by_symbol: dict[str, dict] = {}
        self.last_poll_at: dict[str, str] = {}  # ISO UTC per symbol
        self.last_error: dict[str, str] = {}
        self.is_polling: bool = False
        self.market_open: bool = False
        self.market_reason: str = "startup"
        # True only while the self-eval should run (market open). Display-only
        # off-hours polling leaves this False so the UI can show "eval paused".
        self.evaluation_active: bool = False
        self.last_loop_at: str | None = None
        # Tradier-specific health surface used by /status
        self.last_tradier_success_at: str | None = None
        self.last_tradier_error: str | None = None
        self.last_tradier_error_at: str | None = None
        # Level Engine feed (docs/matrix_spec.md (Level Engine) §3.2) — populated ONLY when
        # LEVEL_FEED_ENABLED, and written in _poll_all in the same step as
        # latest_by_symbol so they always match that snapshot's `ts`.
        self.latest_contracts_by_symbol: dict[str, list[dict]] = {}
        self.latest_spy_spot: float | None = None
        self.latest_quote_by_symbol: dict[str, dict] = {}   # {SYM: {last, prevclose}}
        # poll_symbol -> _poll_all hand-off for the above (not read by routes).
        self._pending_feed: dict[str, dict] = {}
        # Levels mode: when the level engine last asked for the feed (monotonic),
        # and whether polling is paused because it is off (level_engine_off).
        self.level_feed_asked_at: float | None = None
        self.engine_off: bool = False


# Module-level singleton — routes import this directly.
state = PollerState()


def _is_market_open(tz_name: str = "America/New_York", now: datetime | None = None) -> tuple[bool, str]:
    tz = ZoneInfo(tz_name)
    n = now or datetime.now(tz)
    if n.weekday() >= 5:
        return False, f"weekend ({n.strftime('%A')})"
    t = n.time()
    if t < time(9, 30):
        mins = (9 * 60 + 30) - (t.hour * 60 + t.minute)
        return False, f"pre_market (opens in {mins}m ET)"
    if t >= time(16, 0):
        return False, "after_hours"
    return True, "open"


# ── Matrix regular session (Tradier market calendar) ─────────────────────────
# Matrix polls ONLY in the regular session of a trading day: 09:30–16:00 ET,
# the real close on a half day, nothing on a holiday or weekend. The window
# comes from Tradier's market calendar (read once per day, like Simmer's
# simmer_paper.session_close); when the calendar can't be read the plain
# weekday 09:30–16:00 is used and the read is retried after 10 minutes.
# `_is_market_open` above stays the simple clock — Simmer imports it.
_sessions: dict[str, tuple[time, time] | None] = {}
_session_retry_at: dict[str, float] = {}
_FALLBACK_SESSION = (time(9, 30), time(16, 0))


def _hhmm(v) -> time | None:
    try:
        return time(int(str(v)[:2]), int(str(v)[3:5]))
    except (TypeError, ValueError):
        return None


async def matrix_session(tradier_client, day: date) -> tuple[time, time] | None:
    """(open, close) ET of `day`'s regular session, or None when the market is
    closed all day (weekend / holiday). Weekends never call Tradier."""
    if day.weekday() >= 5:
        return None
    key = day.isoformat()
    if key in _sessions:
        return _sessions[key]
    loop_t = asyncio.get_running_loop().time()
    if loop_t < _session_retry_at.get(key, 0.0):
        return _FALLBACK_SESSION
    cal_fn = getattr(tradier_client, "market_calendar", None)
    try:
        if cal_fn is None:
            raise RuntimeError("client has no market calendar")
        cal = await cal_fn(day.month, day.year)
        days = (((cal or {}).get("calendar") or {}).get("days") or {}).get("day") or []
        for d in days if isinstance(days, list) else [days]:
            if isinstance(d, dict) and d.get("date") == key:
                if d.get("status") != "open":
                    _sessions[key] = None                       # holiday
                else:
                    o = d.get("open") or {}
                    start, end = _hhmm(o.get("start")), _hhmm(o.get("end"))
                    _sessions[key] = (start or _FALLBACK_SESSION[0], end or _FALLBACK_SESSION[1])
                return _sessions[key]
        raise RuntimeError(f"{key} not in the calendar")
    except Exception as e:                                       # noqa: BLE001
        log.warning("market calendar unavailable for %s (%s) — using 09:30–16:00", key, e)
        _session_retry_at[key] = loop_t + 600
        return _FALLBACK_SESSION


def matrix_market_state(session: tuple[time, time] | None, now: datetime) -> tuple[bool, str]:
    """Open / reason for Matrix given today's session window (see matrix_session)."""
    if now.weekday() >= 5:
        return False, f"weekend ({now.strftime('%A')})"
    if session is None:
        return False, "holiday"
    start, end = session
    t = now.time()
    if t < start:
        mins = (start.hour * 60 + start.minute) - (t.hour * 60 + t.minute)
        return False, f"pre_market (opens in {mins}m ET)"
    if t >= end:
        return False, "after_hours" + ("" if end == time(16, 0) else f" (early close {end:%H:%M})")
    return True, "open"


# Levels mode: SPX is fetched only for the level engine, which asks for the feed
# every ~5 s. No request for LEVEL_IDLE_SEC = the engine is off (`make
# levels-down`) → Matrix fetches nothing until it asks again (owner, 2026-12-25).
LEVEL_IDLE_SEC = 90.0      # off-hours the engine may ask only every 60 s
# While the market is open, a snapshot older than this is not live. Room for a
# slow poll or a failed one (30 s Tradier timeout + the 15 s cadence, twice).
SNAPSHOT_MAX_AGE_SEC = 120.0


def snapshot_stale(symbol: str) -> bool:
    """Market open and the cached snapshot is too old to pass as current (the
    engine was off, or it is still the previous session's). Judged by its own
    `ts`, not by engine_off, which clears before the first new poll lands."""
    if not state.market_open:
        return False                    # closed: the last session's read is the right one
    try:
        ts = datetime.fromisoformat(str((state.latest_by_symbol.get(symbol) or {})["ts"]).replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - ts).total_seconds() > SNAPSHOT_MAX_AGE_SEC
    except (KeyError, TypeError, ValueError):
        return True


def level_engine_off(settings) -> bool:
    if not (level_view.levels_mode(settings) and getattr(settings, "level_feed_enabled", False)):
        return False
    asked = state.level_feed_asked_at
    return asked is None or monotonic() - asked > LEVEL_IDLE_SEC


# The last in-session snapshot per symbol, kept on disk so the UI still shows
# the previous session after a restart outside market hours (nothing is
# fetched then). Written at the close and on shutdown; read once at boot.
# The chain + quotes are kept too, so /internal/feed still serves the last
# session off-hours (the level admin's prior-close typo check needs it).
def _last_snapshot_path(settings):
    # the poller gets main._settings_view (a SimpleNamespace without the DB
    # path), so fall back to the process settings — never silently skip
    base = getattr(settings, "db_path_expanded", None)
    try:
        if base is None:
            from .config import get_settings
            base = get_settings().db_path_expanded
        return base.with_name("matrix_last_snapshot.json")
    except Exception as e:                                       # noqa: BLE001
        log.warning("no path for the last snapshot: %s", e)
        return None


def save_last_snapshots(settings) -> None:
    p = _last_snapshot_path(settings)
    if p is None or not state.latest_by_symbol:
        return
    try:
        data = {sym: {"snap": snap, "polled_at": state.last_poll_at.get(sym),
                      "contracts": state.latest_contracts_by_symbol.get(sym)}
                for sym, snap in state.latest_by_symbol.items()}
        data = {"symbols": data, "quotes": state.latest_quote_by_symbol,
                "spy_spot": state.latest_spy_spot}
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, default=str))
        tmp.replace(p)
    except Exception as e:                                       # noqa: BLE001
        log.warning("could not save the last snapshot: %s", e)


def load_last_snapshots(settings) -> int:
    """Seed the (empty) cache from the saved snapshot; returns symbols loaded."""
    p = _last_snapshot_path(settings)
    if p is None or not p.exists():
        return 0
    try:
        data = json.loads(p.read_text())
    except Exception as e:                                       # noqa: BLE001
        log.warning("could not read the last snapshot: %s", e)
        return 0
    if not isinstance(data, dict):
        return 0
    n = 0
    for sym, row in (data.get("symbols") or {}).items():
        if sym not in state.latest_by_symbol and isinstance(row, dict) and isinstance(row.get("snap"), dict):
            state.latest_by_symbol[sym] = row["snap"]
            if row.get("polled_at"):
                state.last_poll_at[sym] = row["polled_at"]
            if isinstance(row.get("contracts"), list):
                state.latest_contracts_by_symbol[sym] = row["contracts"]
            n += 1
    if n:
        for k, v in (data.get("quotes") or {}).items():
            state.latest_quote_by_symbol.setdefault(k, v)
        if state.latest_spy_spot is None and data.get("spy_spot") is not None:
            state.latest_spy_spot = data["spy_spot"]
    return n


def _seconds_until_open(tz_name: str = "America/New_York",
                        now: datetime | None = None) -> float:
    """Seconds from `now` to the NEXT regular open (09:30 ET, weekdays). Mirrors
    `_is_market_open`'s simple schedule (no holiday calendar), so a closed sweep
    can sleep exactly until the bell instead of polling. During market hours it
    returns the delta to the *next* session's open (the only caller is on the
    closed branch, so that never matters).

    Day arithmetic is done on the naive `date`, 09:30 is re-anchored in the zone
    via `datetime.combine(..., tzinfo=tz)`, and the final delta is taken IN UTC.
    Both steps matter across a DST boundary: subtracting two datetimes that share
    the same tzinfo instance does *naive wall-clock* subtraction (a CPython
    shortcut) and would drop the DST hour — converting to UTC first forces the
    true elapsed time."""
    tz = ZoneInfo(tz_name)
    n = now or datetime.now(tz)
    open_t = time(9, 30)
    day = n.date()
    # If today's open hasn't passed and it's a weekday, target is today;
    # otherwise roll to the next day, then skip weekends.
    if not (n.time() < open_t and n.weekday() < 5):
        day = day + timedelta(days=1)
    while day.weekday() >= 5:
        day = day + timedelta(days=1)
    cand = datetime.combine(day, open_t, tzinfo=tz)
    delta = cand.astimezone(timezone.utc) - n.astimezone(timezone.utc)
    return max(0.0, delta.total_seconds())


def _utc_iso(ago_sec: float = 0.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=ago_sec)).isoformat().replace("+00:00", "Z")


def _normalize_tradier_contract(o: dict) -> dict:
    """Tradier raw option shape -> internal contract shape consumed by the
    dealer-exposure aggregator and strategy engine."""
    g = o.get("greeks") or {}

    def f(v: Any, default: float = 0.0) -> float:
        if v is None or v == "":
            return default
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    def i(v: Any, default: int = 0) -> int:
        if v is None or v == "":
            return default
        try:
            return int(v)
        except (TypeError, ValueError):
            try:
                return int(float(v))
            except (TypeError, ValueError):
                return default

    return {
        "symbol": o.get("symbol"),
        "strike": f(o.get("strike")),
        "side": "call" if (o.get("option_type") or "").lower() == "call" else "put",
        "expiration": o.get("expiration_date"),
        "delta": f(g.get("delta")),
        "gamma": f(g.get("gamma")),
        "theta": f(g.get("theta")),
        "vega":  f(g.get("vega")),
        "iv":    f(g.get("mid_iv") or g.get("smv_vol")),
        "open_interest": i(o.get("open_interest")),
        "volume":        i(o.get("volume")),
        "bid":  f(o.get("bid")),
        "ask":  f(o.get("ask")),
        "last": f(o.get("last")),
        # Simmer: `last_volume` + `trade_date` turn repeated chain polls into a
        # poll-sampled quote-rule tape. `trade_date` is the dedup key -- without
        # it the same print is counted once per poll. Cheap to carry, and the
        # only way to sign premium flow without a websocket subscription.
        "last_volume": i(o.get("last_volume")),
        "trade_date":  o.get("trade_date"),
        "bid_size":    i(o.get("bidsize")),
        "ask_size":    i(o.get("asksize")),
    }


def _contract_mid(c: dict) -> float | None:
    """Mid of a contract from bid/ask (averaged) or an explicit mid; None if
    neither is usable. Mirrors strategy_engine._get_mid semantics."""
    m = c.get("mid")
    if m not in (None, ""):
        try:
            return float(m)
        except (TypeError, ValueError):
            pass
    try:
        bid = float(c.get("bid") or 0.0)
        ask = float(c.get("ask") or 0.0)
    except (TypeError, ValueError):
        return None
    if bid <= 0 and ask <= 0:
        return None
    return (bid + ask) / 2.0


def _quote_map(contracts: list[dict]) -> dict[str, dict]:
    """Map OCC option symbol → {bid, ask, mid} for evaluator re-pricing."""
    out: dict[str, dict] = {}
    for c in contracts:
        sym = c.get("symbol")
        if not sym:
            continue
        try:
            bid = float(c.get("bid") or 0.0)
            ask = float(c.get("ask") or 0.0)
        except (TypeError, ValueError):
            bid = ask = 0.0
        out[sym] = {"bid": bid, "ask": ask, "mid": _contract_mid(c)}
    return out


def _spot_from_quote(quote: dict | None) -> float:
    """Spot from a quote dict: first positive of last / close / prevclose.
    Kept bit-for-bit with the original inline loop (including returning the
    last parsed non-positive value when none is positive)."""
    spot = 0.0
    for key in ("last", "close", "prevclose"):
        v = quote.get(key) if quote else None
        if v not in (None, ""):
            try:
                spot = float(v)
                if spot > 0:
                    break
            except (TypeError, ValueError):
                continue
    return spot


def _float_or_none(v: Any) -> float | None:
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _compute_dte_fraction(exp_iso: str) -> float:
    """DTE in days. Same-day expiration -> 0.5 (intraday gate).
    Future expirations -> integer days + 0.5 (mid-day execution assumption)."""
    try:
        exp_date = date.fromisoformat(exp_iso)
    except (TypeError, ValueError):
        return 1.0
    today = date.today()
    diff = (exp_date - today).days
    if diff <= 0:
        return 0.5
    return float(diff) + 0.5


async def poll_symbol(symbol: str, tradier_client, db, settings, persist: bool = True) -> dict:
    """Single poll cycle for one symbol. Returns engine output dict on success.
    Raises on hard failure (caller logs + stores in PollerState.last_error).

    `persist=False` (display-only, market-closed) skips writing gex_snapshots /
    bias_decisions so the self-eval has nothing frozen to score."""
    from .engine import compute_engine_output

    feed_on = bool(getattr(settings, "level_feed_enabled", False))
    spy_quote: dict | None = None

    # 1. spot quote. Level Engine feed on + SPX: SPY rides the SAME request
    # (one batched `markets/quotes`, docs/matrix_spec.md (Level Engine) §3.2). A client
    # without stock_quotes falls back to the single quote (no SPY) rather than
    # spending a second request.
    batched = getattr(tradier_client, "stock_quotes", None) if feed_on else None
    if batched is not None and symbol.upper() == "SPX":
        quotes = await batched(["SPX", "SPY"]) or {}
        quote = quotes.get("SPX") or {}
        spy_quote = quotes.get("SPY")
    else:
        quote = await tradier_client.stock_quote(symbol)
    # The shared feed may answer with a copy a few seconds old: remember how old.
    pulled_at = getattr(tradier_client, "pulled_at", None)
    q_at = pulled_at("quote", symbol.upper()) if pulled_at else None
    spot = _spot_from_quote(quote)
    if not spot:
        raise RuntimeError(f"no spot price for {symbol}")

    # 2. expirations (returns list[str] from TradierClient).
    # INDEX SPEC: always 0DTE — prefer today's expiration if Tradier offers it
    # (SPX/NDX/RUT all have daily expirations Mon-Fri). Fall back to the nearest
    # future expiration only when today isn't listed (weekend, holiday, or a
    # cash-settled index without a same-day expiry). The legacy multi-day
    # barrier model is deliberately NOT used for indices — they always route
    # through the EdgelaneProvider asymmetric scorer (dte<1.5 gate in bias_engine).
    exps = await tradier_client.option_expirations(symbol)
    if not exps:
        raise RuntimeError(f"no expirations for {symbol}")
    today_iso = date.today().isoformat()
    exps_sorted = sorted(str(e) for e in exps)
    if today_iso in exps_sorted:
        chosen_exp = today_iso
    else:
        # Pick nearest future expiration (will be 1DTE on most weekends/holidays).
        future = [e for e in exps_sorted if e >= today_iso]
        chosen_exp = future[0] if future else exps_sorted[0]

    # 3. chain (returns list[dict] of raw Tradier options)
    raw = await tradier_client.options_chain(symbol, chosen_exp)
    data_age = 0.0
    if q_at is not None and (c_at := pulled_at("chain", symbol.upper(), chosen_exp)) is not None:
        data_age = tradier_client.now() - min(q_at, c_at)
    if not raw:
        raise RuntimeError(f"empty chain for {symbol}@{chosen_exp}")
    contracts = [_normalize_tradier_contract(o) for o in raw if o.get("strike") is not None]

    # 4. dte
    dte = _compute_dte_fraction(chosen_exp)

    # 5. engine — resolve this symbol's debit strike profile (DB-backed, hot:
    # edits via /strike-profiles take effect next poll cycle).
    from .strike_profiles import resolve_profile
    strike_profile = resolve_profile(db, symbol)
    output = compute_engine_output(symbol, spot, contracts, chosen_exp, dte,
                                   strike_profile=strike_profile)

    # Attach a per-OCC-symbol quote map so the evaluator can re-price the saved
    # pick legs against THIS (later) snapshot without re-fetching the chain.
    # Engine output itself is left math-pure (parity); this is a poller add-on.
    output["_quote_by_symbol"] = _quote_map(contracts)
    output["_data_age"] = data_age         # _poll_all turns it into the capture time

    # Level Engine feed: stage the chain + quotes; _poll_all commits them to
    # PollerState together with latest_by_symbol. Nothing staged when off.
    if feed_on:
        quotes_seen = {symbol.upper(): {"last": spot,
                                        "prevclose": _float_or_none((quote or {}).get("prevclose"))}}
        spy_spot = None
        if spy_quote:
            spy_spot = _spot_from_quote(spy_quote) or None
            quotes_seen["SPY"] = {"last": spy_spot,
                                  "prevclose": _float_or_none(spy_quote.get("prevclose"))}
        state._pending_feed[symbol] = {
            "contracts": contracts,
            "quotes": quotes_seen,
            "spy_spot": spy_spot,
            "spy_fetched": symbol.upper() == "SPX",
        }

    # 6. persist — DuckDB ops are sync; run in default executor so we don't
    # block the asyncio loop on disk I/O. Skipped for display-only polls.
    output["market_open"] = state.market_open
    output["evaluation_active"] = persist
    # MATRIX_DECISION_SOURCE=levels (docs/matrix_spec.md (Level Engine) §3.4): the legacy
    # engine is a data service only. Nothing reads its bias_decisions rows in
    # levels mode (grading, outcomes, coverage and the email all come from the
    # level engine), so none are written — no DuckDB growth in levels mode.
    levels = level_view.levels_mode(settings)
    if persist:
        if not levels:
            try:
                await asyncio.to_thread(_persist_snapshot, db, symbol, chosen_exp, spot, output)
            except Exception as e:
                log.warning("persist failed for %s: %s", symbol, e)

        # Matrix -> postiz chips for the signals the POLL owns: the pick
        # changing, the day's first walls, the periodic grid digest. Gated on
        # `persist` so a display-only off-hours poll never fires one. Imported
        # here (like the engine above) to keep module import order simple;
        # on_snapshot swallows its own errors, so this can never cost a poll.
        from . import matrix_signals
        # Levels mode: signals follow the level pick / grid — a level-view COPY
        # (the cached `output` is never mutated). The level engine ticks on the
        # feed of the PREVIOUS poll (this output isn't cached yet), so the level
        # decision seen here lags one poll (~POLL_INTERVAL_SEC) — acceptable.
        if levels:
            try:
                snap_view = await level_view.level_snapshot(settings, output)
            except Exception as e:      # never cost the poll its snapshot
                log.warning("level view failed for %s: %s", symbol, e)
                # Still a level view (no pick, empty grid) — never the legacy pick.
                snap_view = {**output, "engine_pick": None, "strategies": {},
                             "level_decision": {"status": "unavailable"}}
            await matrix_signals.on_snapshot(snap_view, settings)
        else:
            await matrix_signals.on_snapshot(output, settings)

    return output


def _persist_snapshot(db, symbol: str, expiration: str, spot: float, output: dict,
                      gradable: bool = True) -> None:
    """Write a bias_decisions row (engine mode only). Best-effort.

    `gradable=False` writes the bias / walls with no pick (pick_legs /
    pick_entry_mid / pick_spread_type / pick_strategy NULL), so the legacy
    evaluator has nothing to grade. The per-strike gex_snapshots rows and the
    provider-extension writes were retired 2026-12 (never read / no feed)."""
    bias = output.get("bias") or {}
    now = datetime.now(timezone.utc)

    # Engine-pick capture (spread-outcome eval). Null when no pick → not graded.
    pick = (output.get("engine_pick") or {}) if gradable else {}
    pick_legs = pick.get("legs")
    pick_legs_json = json.dumps(pick_legs) if pick_legs else None

    # Bias decision row
    try:
        decision_id = db.insert_bias_decision({
            "ts": now,
            "symbol": symbol,
            "expiration": expiration,
            "spot_at_decision": spot,
            "score": bias.get("directional_score"),
            "label": bias.get("bias_label"),
            "confidence": bias.get("confidence"),
            "put_wall_strike": bias.get("put_wall_strike"),
            "put_wall_strength": bias.get("put_wall_strength"),
            "put_wall_net_gex": bias.get("put_wall_net_gex"),
            "call_wall_strike": bias.get("call_wall_strike"),
            "call_wall_strength": bias.get("call_wall_strength"),
            "call_wall_net_gex": bias.get("call_wall_net_gex"),
            "recommended_strategies": ",".join(bias.get("recommended_strategies") or []),
            "pick_legs": pick_legs_json,
            "pick_entry_mid": pick.get("net_premium") if pick_legs_json else None,
            "pick_spread_type": pick.get("spread_type") if pick_legs_json else None,
            "pick_strategy": pick.get("strategy") if pick_legs_json else None,
        })
        # attach decision_id back into the engine output so the UI can reference it
        if gradable and output.get("engine_pick"):
            output["engine_pick"]["decision_id"] = decision_id
    except Exception as e:
        log.warning("bias_decision insert failed: %s", e)


_MODE_DESCRIPTIONS = {
    "live":        "live (market hours only)",
    "live_dev":    "live (dev: poll anytime)",
    "live_forced": "live (FORCE override)",
    "mock":        "mock (synthetic data)",
}


async def poll_loop(tradier_client, db, settings) -> None:
    """Main loop. Sleeps when market closed (unless mode permits off-hours
    polling); polls each symbol on cadence when open. Cancellation-safe —
    clears is_polling on exit.

    The decision "should we poll right now if the market is closed?" is
    resolved upstream into `settings.should_poll_when_closed` (a bool); the
    poller no longer second-guesses it.
    """
    state.is_polling = True
    tz_name = getattr(settings, "market_hours_tz", "America/New_York")
    interval = max(5, int(getattr(settings, "poll_interval_sec", 20)))
    symbols: list[str] = list(getattr(settings, "symbols", []) or [])
    # MATRIX_DECISION_SOURCE=levels polls SPX only (docs/matrix_spec.md (Level Engine) §3.4).
    symbols = level_view.level_symbols(settings, symbols)
    # Prefer the new name, fall back to the legacy name for older settings views.
    poll_when_closed = bool(getattr(settings, "should_poll_when_market_closed",
                                    getattr(settings, "force_poll_when_closed", False)))
    display_when_closed = bool(getattr(settings, "display_when_closed", True))
    mode = getattr(settings, "tradier_mode", "unknown")
    mode_label = _MODE_DESCRIPTIONS.get(mode, mode)
    log.info("poll loop started — mode=%s symbols=%s interval=%ss tz=%s closed_policy=%s",
             mode_label, symbols, interval,
             tz_name, "poll-anytime" if poll_when_closed else "skip-off-hours")

    prev_open: bool | None = None   # tracks the open->closed edge, for the Torque signal/watcher purge below
    tz = ZoneInfo(tz_name)
    seeded = False
    try:
        while True:
            try:
                state.last_loop_at = _utc_iso()
                now_et = datetime.now(tz)
                open_, reason = matrix_market_state(
                    await matrix_session(tradier_client, now_et.date()), now_et)
                state.market_open = open_
                state.market_reason = reason

                # Piggyback Torque's Reflex/order/watcher purge (Supabase
                # — see app/supabase_admin.py) on this loop's own open->closed
                # edge, rather than a second standalone scheduler — this loop
                # already runs independent of any browser being open, and
                # already recomputes market state every cycle. See
                # docs/torque_spec.md "Multi-user order persistence".
                if prev_open is True and open_ is False:
                    save_last_snapshots(settings)      # the session's last read, for the UI
                    try:
                        await supabase_admin.purge_stale_torque_records()
                    except Exception as e:
                        log.warning("torque signal/watcher purge failed: %s", e)
                prev_open = open_
                engine_off = not poll_when_closed and level_engine_off(settings)
                if engine_off != state.engine_off:
                    log.info("level engine %s", "off — Matrix fetches nothing" if engine_off
                             else "on — polling again")
                state.engine_off = engine_off

                if open_ and engine_off:
                    state.evaluation_active = False
                    if not seeded and display_when_closed:
                        seeded = True
                        load_last_snapshots(settings)
                    await asyncio.sleep(5)          # no network; notice the engine quickly
                    continue

                if not open_:
                    if poll_when_closed:
                        # Mock/dev/forced: keep polling + persisting regardless
                        # of clock (eval runs against synthetic/forced data).
                        state.evaluation_active = True
                        await _poll_all(symbols, tradier_client, db, settings, persist=True)
                        await asyncio.sleep(interval)
                    else:
                        # Live, outside the regular session (after hours,
                        # overnight, pre-market, weekend, holiday): nothing is
                        # fetched from Tradier (owner, 2026-12-20). The UI keeps
                        # the last session's snapshot (DISPLAY_WHEN_CLOSED),
                        # loaded from disk after a restart. Re-check each minute.
                        state.evaluation_active = False
                        if not seeded and display_when_closed:
                            seeded = True
                            if load_last_snapshots(settings):
                                log.info("market closed (%s) — showing the last session's snapshot", reason)
                            elif engine_off:
                                seeded = False      # nobody to read for; look again next minute
                            elif not state.latest_by_symbol:
                                # nothing saved yet (first boot / new volume): ONE
                                # display-only read per boot so the UI and the
                                # level feed (admin prior-close check) aren't empty
                                # until the open; saved, so a later restart loads it
                                log.info("market closed (%s), no saved snapshot — one display-only read", reason)
                                await _poll_all(symbols, tradier_client, db, settings, persist=False)
                                save_last_snapshots(settings)
                        await asyncio.sleep(60)
                    continue

                state.evaluation_active = True
                await _poll_all(symbols, tradier_client, db, settings, persist=True)
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("poll_loop outer error — sleeping 10s then retrying")
                await asyncio.sleep(10)
    finally:
        state.is_polling = False
        save_last_snapshots(settings)
        log.info("poll loop stopped")


async def _poll_all(symbols: list[str], tradier_client, db, settings, persist: bool = True) -> None:
    for sym in symbols:
        try:
            out = await poll_symbol(sym, tradier_client, db, settings, persist=persist)
            now = _utc_iso(float(out.pop("_data_age", 0.0) or 0.0))
            out["ts"] = now  # capture time, for anything rendering "as of" (matrix_snap.py)
            state.latest_by_symbol[sym] = out
            feed = state._pending_feed.pop(sym, None)
            if feed is not None:
                state.latest_contracts_by_symbol[sym] = feed["contracts"]
                state.latest_quote_by_symbol.update(feed["quotes"])
                if feed["spy_fetched"]:
                    # Clear on a miss so a stale SPY never pairs with a fresh ts.
                    state.latest_spy_spot = feed["spy_spot"]
                    if feed["spy_spot"] is None:
                        state.latest_quote_by_symbol.pop("SPY", None)
            state.last_poll_at[sym] = now
            state.last_error.pop(sym, None)
            state.last_tradier_success_at = now
            pick = out.get("engine_pick")
            log.info(
                "poll OK %s spot=%.2f bias=%s score=%.1f pick=%s",
                sym, out.get("spot") or 0,
                (out.get("bias") or {}).get("bias_label"),
                (out.get("bias") or {}).get("directional_score") or 0,
                pick.get("strategy") if pick else "-",
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            state._pending_feed.pop(sym, None)
            log.exception("poll failed for %s", sym)
            msg = f"{type(e).__name__}: {e}"
            state.last_error[sym] = msg
            # Surface Tradier-specific failures so /status can highlight them
            # separately from generic per-symbol errors.
            if type(e).__name__.startswith("Tradier"):
                state.last_tradier_error = msg
                state.last_tradier_error_at = _utc_iso()
