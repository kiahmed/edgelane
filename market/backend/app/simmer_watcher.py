"""Simmer watcher — the 5-minute union-of-watchlists sweep (docs/simmer_path_a_spec.md).

Shape follows `poller.py` exactly: a module-level `state = SimmerState()`
singleton that routes import directly, a `try: while True:` loop with
`except asyncio.CancelledError: raise`, per-symbol error swallowing (one bad
ticker never kills the sweep), and every DuckDB write via `asyncio.to_thread`.

Per sweep:
  1. Fetch the DISTINCT active (symbol, expiration) union across ALL users'
     watchlists from Supabase (service-role read). Twenty users watching NVDA
     cost one computation; per-user thresholds apply at READ/ALERT time.
     Supabase unconfigured → fall back to `simmer_config.tickers()` (dev mode).
  2. Compute the MARKET REGIME once, at the index level (VIX/VIX3M term
     structure; SPY/QQQ quotes carried as context). VIX3M unavailable →
     degrade gracefully to "calm" with a data_quality note.
  3. Per symbol: tier-1 research from `simmer_research_cache` honouring the
     per-field TTLs in `simmer_config.TTL`, refreshing only expired groups —
     EXCEPT when a mandatory invalidator fires (hard-block filing landed,
     velocity burst, earnings date changed), which voids every TTL at once.
  4. Per (symbol, expiration): fetch the chain, normalize it with the poller's
     own normalizer, call `simmer_engine.evaluate_readiness` (the SAME function
     `/simmer/analyze` calls — the paths can never diverge), persist a
     `simmer_readiness` row, update `state.latest_by_key`.
  5. Cross-sectional dispersion: many names spiking IV together while the index
     regime reads calm is ONE sector shock, not many opportunities — suppress
     the affected cluster (sector tag from `ticker_rule`).
  6. Alert state machine with hysteresis: fire ONCE per transition into
     `ready`, re-arm only after the score has dwelt below
     threshold − HYSTERESIS_MARGIN. Alerts fan out per watching user with THAT
     user's own `simmer_settings` applied at write time; the persisted
     readiness/outcome rows always record the ENGINE's verdict.

Market data flows through the `SimmerDataProvider` abstraction
(`simmer_data_provider.py`): the shared real-time Tradier reader by default, or
Yahoo (delayed option quotes) for the 5-minute sweep only via
SIMMER_DATA_PROVIDER=yahoo. The overnight engine, paper and live always use Tradier. Every entry point still accepts a raw TradierClient (coerced via
`as_provider`), so pre-abstraction call sites and tests are unchanged.

Slower loops piggybacked on the sweep cadence:
  * paper-outcome evaluator (~30 min): expired readiness rows → did the short
    strike hold at expiry? Settlement spot = previous close via the provider
    quote. `touched` needs daily high/low history: filled when the provider's
    `daily_bars` covers the tenor (Yahoo); with Tradier (no history endpoint)
    it stays NULL and is flagged in the row, exactly as before.
  * daily IV-history job (last sweep before the close): one `simmer_iv_history`
    row per symbol. With provider `daily_bars` the row carries real OHLC and
    Yang-Zhang RV; without (Tradier), the old fallback: OHLC legs NULL,
    `close_px` approximates with the sweep spot, RV falls back to
    close-to-close over the cached closes (noted per row).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import date, datetime, time as time_of_day, timezone
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from . import emailer
from . import simmer_config
from . import simmer_email
from . import simmer_engine
from . import simmer_events
from . import simmer_hours
from . import simmer_ledger
from . import simmer_overnight as overnight
from . import simmer_overnight_catalyst as catalyst
from . import simmer_overnight_combiner as combiner
from . import simmer_market_direction as direction
from . import simmer_live
from . import simmer_paper
from . import simmer_quotes
from . import supabase_admin
from .config import get_settings
from .dealer_exposures import compute_dealer_exposures
from .simmer_data_provider import as_provider, get_simmer_provider, trading_provider
from .simmer_calendar import load_macro_calendar
from .simmer_catalysts import fetch_recent_catalysts, sweep_current_filings
from .walls import find_gex_walls_bilateral

log = logging.getLogger("edgelane.simmer.watcher")


class DataGap(RuntimeError):
    """The data provider had nothing to price this ticker with (no spot / empty chain) —
    normal before the open or on a provider blip. The sweep skips the ticker quietly:
    one warning per ticker per day, no traceback, no alarm."""


_gap_warned: set[tuple[str, str]] = set()     # (day, symbol) already warned
_all_gap_days: set[str] = set()               # days the "no data for any ticker" error fired


def _all_gaps_check(gaps: int, swept: int, market_open: bool, now_et: datetime | None = None) -> bool:
    """A quiet skip per ticker is right for a blip — but if the provider gave nothing for
    EVERY ticker in the regular session, that is an outage: one ERROR per day, and
    state.last_error so /status shows it. Returns True when it fired."""
    now_et = now_et or datetime.now(ZoneInfo("America/New_York"))
    if not (market_open and swept and gaps == swept):
        return False
    if (now_et.hour, now_et.minute) < (9, 35):
        return False
    day = now_et.date().isoformat()
    if day in _all_gap_days:
        return False
    _all_gap_days.add(day)
    log.error("simmer sweep: the data provider returned no data for all %d tickers — provider outage?", swept)
    state.last_error = f"provider returned no data for all {swept} tickers"
    return True

# ── Alert hysteresis + slow-loop cadence (module-level so tests can shrink) ──
HYSTERESIS_MARGIN = 5.0        # re-arm requires score < threshold − this ...
READY_DWELL_SEC = 900.0        # ... sustained for this long (dwell in cooling)
CAPTURE_MIN = 10               # the day's IV row is taken this close to the close
NO_TERM_STRUCTURE = "no_term_structure_degraded_to_calm"
LLM_STOP_MIN = 15              # no overnight LLM pass starts later (its budget is 8 minutes)
IV_TRIES = 3                   # passes in the closing window that wait for a ticker's analysis
LAST_SWEEP_MIN = 2             # no sweep starts later than this: it would read past the close
OUTCOME_INTERVAL_SEC = 1800.0  # paper-outcome sweep cadence
IV_SPIKE_PERCENTILE = 80.0     # effective IVP at/above this counts as a spike
CATALYST_LOOKBACK_DAYS = 30    # how far back tier-1 reads simmer_catalysts

_EASTERN = ZoneInfo("America/New_York")


class SimmerState:
    """In-memory readiness cache + watcher status. Single instance per process
    (mirrors poller.PollerState). Routes import this directly."""

    def __init__(self) -> None:
        self.latest_by_key: dict[str, dict] = {}      # "SYM|YYYY-MM-DD" -> envelope
        self.last_sweep_at: str | None = None
        self.last_error: str | None = None
        self.last_error_by_symbol: dict[str, str] = {}
        self.is_running: bool = False
        self.watched_count: int = 0
        self.regime: dict | None = None
        self.market_open: bool = False
        # symbol → the key ("SYM|expiry") its AUTO row last read. The prune keeps exactly
        # this key for an auto row; "the newest key of the symbol" is not it when the
        # same symbol is also pinned (review 2026-12-29).
        self.auto_key: dict[str, str] = {}
        self.market_reason: str = "startup"
        self.sweep_count: int = 0
        self.watchlist_source: str = "unknown"        # supabase | config_fallback
        self.dispersion: dict | None = None
        # Alert machine: key -> {"state": cold|ready|cooling|vetoed, "since": epoch}
        self.alert_states: dict[str, dict] = {}
        self.alerts_fired: int = 0
        # Upstream-event band per key: cold|watch|ready. Tracks the last band an
        # (symbol, expiration) occupied so `event_transitions` can fire a Pub/Sub
        # event only on an UPWARD crossing (watch_entered / ready). Separate from
        # `alert_states` on purpose — the user-facing alert has hysteresis/dwell;
        # the upstream event is a plain edge detector deduped downstream by a
        # per-UTC-day event_id.
        self.event_bands: dict[str, str] = {}
        # Transient per-sweep chains, key -> contracts, populated by analyze_symbol
        # on the persisted sweep path and cleared at the top of each sweep. Lets the
        # erosion pass reprice an alert's FROZEN legs against the live book without
        # bloating the persisted envelope or the alert payload with the chain.
        self.chain_by_key: dict[str, list] = {}
        # Erosion confirm-state per alert id: {"since": epoch|None, "level": str}.
        # `since` is when cost-to-close first crossed the warn ratio and HAS stayed
        # there; it resets to None the moment the position recovers below the clear
        # ratio — so "eroding" needs a sustained window and self-clears on recovery.
        self.erosion_by_alert: dict[str, dict] = {}
        # Slow loops
        self.last_outcome_run_at: str | None = None
        self.last_outcome_run_ts: float | None = None
        self.outcomes_recorded: int = 0
        self.last_iv_history_date: str | None = None
        self.iv_written: set[tuple[str, str]] = set()   # (day, symbol) rows done today
        self.iv_tries: tuple[str, int] = ("", 0)        # (day, passes that only lacked a ticker)
        # Cross-sectional VRP bootstrap (docs/simmer_path_a_spec.md "cold start"): each
        # symbol's live IV/RV ratio, harvested from the previous sweep. iv_rv is
        # a per-(symbol,expiration) quantity known only AFTER analyze runs the
        # chain, so it can't come from tier-1 research — this persistent cache is
        # how peers reach the next sweep and the cross-sectional percentile fills
        # in when there's no time-series IV history yet (day one / weekend).
        self.peer_iv_rv: dict[str, float] = {}
        # The sweep's data provider (set by simmer_loop) — routes reuse it so
        # /simmer/analyze runs on the same source as the sweep.
        self.provider = None


# Module-level singleton — routes import this directly.
state = SimmerState()


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _now_naive_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _key(symbol: str, expiration: Any) -> str:
    return f"{str(symbol).upper()}|{expiration}"


def _num(v: Any) -> float | None:
    return simmer_engine._num(v)


def _first_price(quote: dict | None) -> float | None:
    """Spot from a Tradier quote — same key order as poller.poll_symbol."""
    for k in ("last", "close", "prevclose"):
        v = (quote or {}).get(k)
        f = _num(v)
        if f and f > 0:
            return f
    return None


def _prev_close(quote: dict | None) -> float | None:
    """Settlement proxy: PREVIOUS close first (the expiry-session close when
    the outcome sweep runs the next session), then close/last."""
    for k in ("prevclose", "close", "last"):
        f = _num((quote or {}).get(k))
        if f and f > 0:
            return f
    return None


def _is_capture_window(now: datetime | None = None) -> bool:
    """Is it the right moment to snapshot IV history for the day?

    IV Rank is an END-OF-DAY quantity, so it is taken once, from the session's last quotes:
    in the last 10 minutes before the real close (half days included; the loop makes sure a
    sweep lands there). Never after it: nothing is read from Tradier then (owner,
    2026-12-25). Never on a closed day either: that only repeated the last session."""
    left = simmer_hours.minutes_to_close(now)
    return left is not None and 0 < left <= CAPTURE_MIN


def _iso_date(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, date) and not isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, datetime):
        return v.date().isoformat()
    s = str(v).strip()
    return s[:10] if s else None


# ─────────────────────────────────────────────────────────────────────────────
# Watchlist union
# ─────────────────────────────────────────────────────────────────────────────
async def watchlist_union() -> list[tuple[str, str | None]]:
    """DISTINCT active (symbol, expiration) across all users' watchlists.

    Reads `simmer_watchlist` via the service-role REST helper. `expiration` is
    None when the user left it to the engine (auto-pick). When Supabase is not
    configured (dev) the union falls back to `simmer_config.tickers()` so the
    watcher still runs end-to-end without credentials.

    Rows the overnight engine owns today are left out: it alone evaluates and alerts
    on those. The moment it can't serve one, or the overlay is stripped, the row is back.
    """
    rows = await supabase_admin.select_many(
        "simmer_watchlist", "symbol,expiration,active,overrides", {"active": "eq.true"})
    if rows is None:
        state.watchlist_source = "config_fallback"
        return [(t.upper(), None) for t in simmer_config.tickers()]
    state.watchlist_source = "supabase"
    seen: set[tuple[str, str | None]] = set()
    out: list[tuple[str, str | None]] = []
    rq_owns = await overnight.owner_check(rows)
    for r in rows:
        if rq_owns(r):
            continue
        sym = str(r.get("symbol") or "").strip().upper()
        # Same format rule as the validate route. The watchlist write model is
        # client-RLS (the backend never writes rows), so a hostile client CAN
        # insert arbitrary strings straight into Supabase — this boundary is
        # where the sweep union must refuse them, or garbage "symbols" ride
        # into provider requests and waste sweep budget every 5 minutes.
        if not sym or not re.fullmatch(r"[A-Z.\-]{1,10}", sym):
            if sym:
                log.warning("watchlist row skipped: malformed symbol %r", sym)
            continue
        exp = _iso_date(r.get("expiration"))
        pair = (sym, exp)
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


async def roll_expired_watchlist(provider) -> int:
    """Bump any PINNED watchlist expiration that has already passed to the next
    available listed expiration, so the engine NEVER runs on an expired date and
    a pinned ticker keeps rolling forward on its own until the user removes it.

    Deduplicates: if the rolled-to date already exists for that user+symbol, the
    expired row is DELETED instead of creating a duplicate. Auto-pick rows
    (expiration NULL) never expire and are left alone. Returns rows changed.
    Runs at the top of each sweep, before watchlist_union re-reads the corrected
    list. Best-effort — a provider/Supabase hiccup just leaves rows as-is."""
    rows = await supabase_admin.select_many(
        "simmer_watchlist", "id,user_id,symbol,expiration,active",
        {"active": "eq.true"})
    if not rows:
        return 0
    today = date.today()

    def _passed(exp: str | None) -> bool:
        if not exp:
            return False
        try:
            return date.fromisoformat(exp) < today
        except ValueError:
            return False

    # (user, symbol) → set of active expirations, for dedupe.
    existing: dict[tuple[str, str], set[str]] = {}
    for r in rows:
        existing.setdefault(
            (str(r.get("user_id")), str(r.get("symbol")).upper()), set()
        ).add(_iso_date(r.get("expiration")) or "")

    exp_cache: dict[str, list[str]] = {}
    changed = 0
    for r in rows:
        exp = _iso_date(r.get("expiration"))
        if not _passed(exp):
            continue
        sym = str(r.get("symbol") or "").strip().upper()
        # Same guard the union applies — the roll runs BEFORE watchlist_union, so
        # without it a crafted watchlist row would inject path/query into the
        # outbound provider request (fixed host + JSON-only, but still injection).
        if not re.fullmatch(r"[A-Z.\-]{1,10}", sym):
            log.warning("roll: skipped malformed symbol %r", r.get("symbol"))
            continue
        uid = str(r.get("user_id"))
        if sym not in exp_cache:
            try:
                lst = await provider.expirations(sym)
            except Exception as e:
                log.warning("roll: expirations fetch failed for %s: %s", sym, e)
                lst = []
            exp_cache[sym] = sorted({str(x)[:10] for x in (lst or []) if x
                                     if not _passed(str(x)[:10])})
        nxt = exp_cache[sym][0] if exp_cache[sym] else None
        if not nxt:
            continue                         # nothing listed to roll to; sweep skips it
        rid = f"eq.{r['id']}"
        if nxt in existing.get((uid, sym), set()):
            await supabase_admin.delete_rows("simmer_watchlist", {"id": rid})
            log.info("roll: %s %s expired → %s already present, removed dup", sym, exp, nxt)
        else:
            await supabase_admin.update_rows("simmer_watchlist", {"id": rid},
                                             {"expiration": nxt})
            existing.setdefault((uid, sym), set()).add(nxt)
            log.info("roll: %s expired %s → %s", sym, exp, nxt)
        changed += 1
    return changed


# ─────────────────────────────────────────────────────────────────────────────
# Market regime — once per open sweep, index level
# ─────────────────────────────────────────────────────────────────────────────
async def regime_now(provider) -> dict:
    """For an on-demand analysis: the last sweep's regime. After a restart with the market
    closed there is none yet, and an unknown one would switch the guards off: read it once."""
    if state.regime is not None:
        return state.regime
    regime = await compute_regime(provider)
    if NO_TERM_STRUCTURE not in (regime.get("data_quality") or []):
        state.regime = regime                  # a "calm" that is only a failed read isn't kept
    return regime


async def compute_regime(tradier) -> dict:
    """VIX/VIX3M term structure via the existing Tradier client, mapped through
    `simmer_engine.market_regime`'s bands. SPY/QQQ quotes are fetched as index
    context (the regime gate needs index DATA even though index TRADING is
    excluded). Any missing leg degrades gracefully — no VIX3M means no term
    structure, which reads as "calm" with an explicit data_quality note rather
    than an invisible default.

    `tradier` may be a raw TradierClient (pre-abstraction call sites/tests) or
    any SimmerDataProvider — `as_provider` coerces either."""
    provider = as_provider(tradier)
    notes: list[str] = []
    quotes: dict[str, float | None] = {}
    for sym in ("VIX", "VIX3M", "SPY", "QQQ"):
        try:
            quotes[sym] = _first_price(await provider.quote(sym))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if simmer_quotes.is_limit_error(e) and sym in ("VIX", "VIX3M") and state.regime \
                    and str(state.regime.get("computed_at") or "")[:10] == _utc_iso()[:10]:
                # Tradier's limit says nothing about the market: today's guard stays as it was.
                return {**state.regime, "data_quality": [
                    *(n for n in state.regime.get("data_quality") or [] if n != "kept_previous_regime"),
                    "kept_previous_regime"]}
            quotes[sym] = None
            notes.append(f"{sym.lower()}_quote_failed:{type(e).__name__}")
    vix, vix3m = quotes.get("VIX"), quotes.get("VIX3M")
    ratio = (vix / vix3m) if (vix and vix3m and vix3m > 0) else None
    if ratio is None:
        notes.append(NO_TERM_STRUCTURE)
        return {"state": "calm", "calm": True, "vix_ts": None,
                "vix": vix, "vix3m": vix3m,
                "spy": quotes.get("SPY"), "qqq": quotes.get("QQQ"),
                "multiplier": 1.0, "suppress": [], "data_quality": notes,
                "computed_at": _utc_iso()}
    reg = simmer_engine.market_regime({"vix_ts": ratio}, simmer_config.regime())
    reg.update({
        "calm": reg.get("state") == "contango",
        "vix": vix, "vix3m": vix3m,
        "spy": quotes.get("SPY"), "qqq": quotes.get("QQQ"),
        "data_quality": notes,
        "computed_at": _utc_iso(),
    })
    return reg


# ─────────────────────────────────────────────────────────────────────────────
# Tier-1 research cache (per-field TTLs + mandatory invalidation)
# ─────────────────────────────────────────────────────────────────────────────
def _as_naive(ts: Any) -> datetime | None:
    if isinstance(ts, datetime):
        return ts.replace(tzinfo=None) if ts.tzinfo else ts
    if isinstance(ts, str):
        try:
            return datetime.fromisoformat(ts.replace("Z", "")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _et_to_naive_utc(ts: Any) -> datetime | None:
    """Naive-ET timestamp (the simmer_catalysts storage convention) → naive
    UTC, the clock the tier-1 cache stamps use."""
    dt = _as_naive(ts)
    if dt is None:
        return None
    return dt.replace(tzinfo=_EASTERN).astimezone(timezone.utc).replace(tzinfo=None)


def _group_expired(row: dict | None, field: str, ttl_sec: int,
                   now: datetime | None = None) -> bool:
    """True when the field group needs a refresh. TTL ≤ 0 = every sweep;
    TTL < 0 (permanent) never expires once stamped."""
    ts = _as_naive((row or {}).get(field))
    if ttl_sec < 0:
        return ts is None
    if ttl_sec == 0:
        return True
    if ts is None:
        return True
    now = now or _now_naive_utc()
    return (now - ts).total_seconds() > ttl_sec


async def _mandatory_invalidation(db, symbol: str, row: dict | None) -> list[str]:
    """TTL expiry is not the only trigger — a stale "no catalyst" is precisely
    the dangerous value. Returns the invalidator names that fired (subset of
    simmer_config.CACHE_INVALIDATORS); any hit voids every tier-1 TTL."""
    if not row:
        return []
    reasons: list[str] = []
    catalyst_at = _as_naive(row.get("catalyst_at"))
    try:
        blocking = await asyncio.to_thread(
            fetch_recent_catalysts, db, symbol, 5, True)
    except Exception as e:  # DB hiccup: don't invalidate on noise
        log.warning("invalidation check failed for %s: %s", symbol, e)
        blocking = []
    for c in blocking:
        # Catalyst rows store naive-ET acceptance timestamps (simmer_catalysts
        # convention); the cache stamps are naive-UTC. Convert before comparing
        # or a filing accepted seconds ago reads ~4-5 h "older" than the cache
        # and the invalidator silently never fires.
        acc = _et_to_naive_utc(c.get("acceptance_at"))
        if catalyst_at is None or (acc is not None and acc > catalyst_at):
            reasons.append("hard_block_filing")
            break
    if str(row.get("velocity_tier") or "").lower() == "alert":
        reasons.append("velocity_burst")
    # Earnings date changed: compare the cached flag against the newest
    # earnings-type catalyst row in the DB.
    try:
        flags = json.loads(row.get("catalyst_flags") or "{}")
    except (TypeError, ValueError):
        flags = {}
    cached_ern = flags.get("earnings_date")
    if cached_ern:
        try:
            cats = await asyncio.to_thread(
                fetch_recent_catalysts, db, symbol, CATALYST_LOOKBACK_DAYS)
        except Exception:
            cats = []
        latest_ern = _latest_earnings_date(cats)
        if latest_ern and latest_ern != cached_ern:
            reasons.append("earnings_date_changed")
    return reasons


def _latest_earnings_date(cats: Sequence[dict]) -> str | None:
    dates = []
    for c in cats or []:
        if str(c.get("event_type") or "") != "earnings":
            continue
        d = _iso_date(c.get("event_date"))
        if d:
            dates.append(d)
    return max(dates) if dates else None


_NEWS_FIELDS = ("sentiment_score", "sentiment_n", "sentiment_horizon_days",
                "velocity_p", "velocity_tier")


def _keep_todays_news(row: dict | None, now: datetime | None = None) -> dict:
    """The listener read failed: today's last news values stay (the row is left
    alone, with a note); values from an earlier ET day become None. A kept "alert"
    already fired its invalidation, so it reads "warn" (velocity_p unchanged)."""
    row = row or {}
    prev = _as_naive(row.get("news_at"))
    now = now or _now_naive_utc()

    def et_day(ts: datetime):
        return ts.replace(tzinfo=timezone.utc).astimezone(_EASTERN).date()
    if prev is not None and et_day(prev) == et_day(now):
        out: dict[str, Any] = {"_news_notes": ["news:listener_read_failed",
                                               "news:kept_todays_last_read"]}
        if str(row.get("velocity_tier") or "").lower() == "alert":
            out["velocity_tier"] = "warn"
        return out
    return {**{k: None for k in _NEWS_FIELDS},
            "sentiment_horizon_days": 999,
            "_news_notes": ["news:listener_read_failed"]}


async def _refresh_news(db, symbol: str, row: dict) -> dict:
    """News group: the news listeners' day signal for this ticker (spec §18.17).

    Readiness no longer ingests or scores headlines itself (the old
    Alpaca/Finnhub/RSS ingest + per-headline Gemini scoring + 31-day trailing
    aggregate via `simmer_news.refresh_news` is retired, owner 2026-12-22). The
    listeners already judge every item for the watched tickers; this reads
    TODAY's material items for the ticker and maps them onto the same research
    fields the engine consumes (`listen.readiness_feed` documents the mapping):
    sentiment_score / sentiment_n / sentiment_horizon_days / velocity_p /
    velocity_tier. A newly confirmed move reads as `velocity_tier` "alert" ONCE
    (the first read after it), so the `velocity_burst` invalidator voids every
    tier-1 TTL once per move; the fired item id is persisted
    (`velocity_alert_id`) and the rest of the hour reads "warn" (the burst
    suppression, velocity_p 0.0, lasts the whole hour). Before the listeners have
    listened today the fields are None ("no news data"). A failed read keeps
    today's last values (an earlier day's become None).

    Runs on the `ticker_sentiment` TTL (simmer_config.TTL). Read only, no LLM;
    any failure is swallowed (None fields = "no news data") so a news problem
    NEVER kills the sweep. news_at is always stamped so the TTL keeps cycling."""
    from .path_a.listen import readiness_feed
    try:
        sig = await readiness_feed.signal_for(symbol)
        if sig.get("state") == "unknown":
            # A failed read must never lift a veto (review batch 9 MED 1): keep the
            # row's last values when they are from today ET; an earlier day's are
            # stale → None ("no news data"), as before.
            updates = _keep_todays_news(row)
        else:
            updates = readiness_feed.research_updates(
                sig, fired_id=(row or {}).get("velocity_alert_id"))
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.warning("listener news read failed for %s: %s", symbol, e)
        updates = {"_news_notes": [f"news:refresh_failed:{type(e).__name__}"]}
    updates.setdefault("news_at", _now_naive_utc())
    return updates


async def _fetch_next_earnings(symbol: str, provider) -> dict | None:
    """The NEXT earnings as {date, days, confirmed}, from the configured
    SIMMER_EARNINGS_PROVIDER (yahoo). None when off / unavailable / not upcoming
    within a sane horizon. The SEC feed only confirms PAST earnings — this is
    what surfaces the upcoming event."""
    from .config import get_settings
    if getattr(get_settings(), "simmer_earnings_provider", "off") != "yahoo":
        return None
    fn = getattr(provider, "next_earnings", None)
    if fn is None:
        return None
    try:
        r = await fn(symbol)
    except Exception as e:
        log.debug("next_earnings failed for %s: %s", symbol, e)
        return None
    if not r or not r.get("date"):
        return None
    try:
        days = (date.fromisoformat(str(r["date"])) - date.today()).days
    except ValueError:
        return None
    if days < 0 or days > 120:          # only upcoming, within ~4 months
        return None
    return {"date": str(r["date"]), "days": days, "confirmed": bool(r.get("confirmed"))}


async def _refresh_catalysts(db, symbol: str, row: dict, provider=None) -> dict:
    """Catalyst group: read `simmer_catalysts` (populated by the EDGAR sweep)
    and derive the flags the engine consumes. Rows carry ET acceptance
    timestamps; the engine wants days-from-now, computed here because the
    engine deliberately owns no clock."""
    try:
        cats = await asyncio.to_thread(
            fetch_recent_catalysts, db, symbol, CATALYST_LOOKBACK_DAYS)
    except Exception as e:
        log.warning("catalyst refresh failed for %s: %s", symbol, e)
        cats = []
    today = date.today()
    engine_cats: list[dict] = []
    blocking_any = False
    for c in cats:
        try:
            detail = json.loads(c.get("detail") or "{}")
        except (TypeError, ValueError):
            detail = {}
        impact = _iso_date(detail.get("impact_date")) or _iso_date(c.get("event_date"))
        days = None
        if impact:
            try:
                days = (date.fromisoformat(impact) - today).days
            except ValueError:
                days = None
        is_blocking = bool(c.get("blocking"))
        is_earnings = (str(c.get("event_type")) == "earnings"
                       or detail.get("earnings_ground_truth"))
        if not (is_blocking or is_earnings):
            continue   # info-tier filings never gate; keep the list small
        blocking_any = blocking_any or is_blocking
        engine_cats.append({
            "type": ("earnings" if is_earnings and not is_blocking
                     else str(c.get("event_type") or "sec_filing")),
            "days": days,
            "confirmed": bool(c.get("confirmed", True)),
        })
    # Next earnings DATE from the configured provider (Yahoo). The SEC feed above
    # only confirms PAST earnings; this makes the upcoming event visible to the
    # gate, the earnings window, and the card toggle.
    earnings_date = _latest_earnings_date(cats)
    fut = await _fetch_next_earnings(symbol, provider)
    if fut:
        engine_cats.append({"type": "earnings", "days": fut["days"],
                            "confirmed": fut["confirmed"]})
        earnings_date = fut["date"]      # prefer the upcoming date for the UI
    return {
        "catalyst_flags": json.dumps({
            "events": engine_cats,
            "earnings_date": earnings_date,
        }, default=str),
        "catalyst_blocking": blocking_any,
        "catalyst_at": _now_naive_utc(),
        "_catalysts": engine_cats,
    }


async def _refresh_daily(db, symbol: str, row: dict, provider=None) -> dict:
    """Daily group: IV rank/percentile + RV off `simmer_iv_history`. It is a
    rank over DAILY history — recomputing it intraday is meaningless, hence
    the until-next-close TTL.

    COLD START (the day-one path from docs/simmer_path_a_spec.md): the history table only
    accrues one row per session, so on a fresh deploy RV would be None for ~20
    sessions and every candidate would veto `vrp_unavailable`. When the table
    can't supply RV and the provider has real daily bars (Yahoo), compute
    Yang-Zhang + close-to-close DIRECTLY from the bars — the cross-sectional
    VRP percentile then works from the very first sweep. Found live: the first
    sweep also ran before the IV-history job wrote its row, then the
    until-next-close TTL hid that row all day, so the veto never lifted.
    Hence: `daily_at` is only stamped when the group actually produced
    something — an empty result retries next sweep instead of going blind
    for 24h."""
    v = simmer_config.vol()
    try:
        hist = await asyncio.to_thread(
            db.fetch_simmer_iv_history, symbol, int(v["iv_history_days"]))
    except Exception as e:
        log.warning("iv-history read failed for %s: %s", symbol, e)
        hist = []
    ivs = [x for x in ((_num(r.get("atm_iv_xern")) or _num(r.get("atm_iv")))
                       for r in hist) if x is not None]
    yz = next((_num(r.get("rv20_yz")) for r in reversed(hist)
               if _num(r.get("rv20_yz")) is not None), None)
    cc = next((_num(r.get("rv20_cc")) for r in reversed(hist)
               if _num(r.get("rv20_cc")) is not None), None)
    ohlc = [{"open": r.get("open_px"), "high": r.get("high_px"),
             "low": r.get("low_px"), "close": r.get("close_px")}
            for r in hist if r.get("close_px") is not None]
    closes = [r.get("close_px") for r in hist]
    # A bare Tradier-shaped client without the history endpoint (tests, mock) has no bars.
    _bars_capable = (provider is not None and hasattr(provider, "daily_bars")
                     and getattr(provider, "has_bars", True))
    if yz is None and _bars_capable:
        try:
            bars = await provider.daily_bars(symbol, 30)
        except Exception as e:
            log.warning("cold-start daily_bars failed for %s: %s", symbol, e)
            bars = []
        if bars:
            yz = simmer_engine.yang_zhang_rv(bars)
            cc = cc if cc is not None else simmer_engine.close_to_close_rv(bars)
            ohlc = [{"open": b.get("open"), "high": b.get("high"),
                     "low": b.get("low"), "close": b.get("close")} for b in bars]
            closes = [b.get("close") for b in bars]
    out: dict[str, Any] = {"_iv_history": ivs, "_rv_yz": yz, "_rv_cc": cc,
                           "_ohlc": ohlc, "_closes": closes,
                           # Persisted twins of the transients: underscore keys
                           # are stripped before the cache upsert, so without
                           # these every CACHE-HIT sweep would feed the engine
                           # an empty vol block and veto vrp_unavailable
                           # (found live). Hydrated back in load_research.
                           "rv20_yz": yz, "rv20_cc": cc,
                           "iv_history_json": json.dumps(ivs) if ivs else None,
                           "ohlc_json": json.dumps(ohlc) if ohlc else None,
                           "closes_json": json.dumps([c for c in closes if c is not None]) if closes else None}
    if ivs or yz is not None:
        out["daily_at"] = _now_naive_utc()
    if ivs:
        out["iv_rank"] = simmer_engine.iv_rank(ivs[-1], min(ivs), max(ivs))
        out["iv_percentile"] = simmer_engine.iv_percentile(ivs[-1], ivs[:-1] or ivs)
    return out


def _persistable(row: dict) -> dict:
    """Strip transient (underscore) keys before the cache upsert."""
    return {k: v for k, v in row.items() if not str(k).startswith("_")}


async def load_research(db, symbol: str, provider=None, force: bool = False,
                        market_data: bool = True) -> dict:
    """The single tier-1 accessor: cache read + per-group TTL refresh +
    mandatory invalidation, enforced in ONE place rather than at call sites.
    `force` refreshes every group regardless of TTL (operator re-pull).
    `market_data=False` (market closed) leaves the daily group, which may need
    price history from the provider, for the next open sweep."""
    symbol = symbol.upper()
    if db is None:
        return {"symbol": symbol}
    row = await asyncio.to_thread(db.get_simmer_research, symbol) or {}
    ttls = simmer_config.ttls()
    now = _now_naive_utc()
    invalidated = await _mandatory_invalidation(db, symbol, row)
    if force:
        invalidated = list(invalidated or []) + ["forced"]
    if invalidated:
        log.info("tier-1 cache for %s invalidated (%s) — refreshing all groups",
                 symbol, ",".join(invalidated))
    updates: dict[str, Any] = {}
    if invalidated or _group_expired(row, "news_at", int(ttls.get("ticker_sentiment", 900)), now):
        updates.update(await _refresh_news(db, symbol, row))
    if invalidated or _group_expired(row, "catalyst_at", int(ttls.get("catalysts", 86_400)), now):
        updates.update(await _refresh_catalysts(db, symbol, row, provider))
    _pre_upgrade_row = (row.get("daily_at") is not None
                        and row.get("rv20_yz") is None
                        and row.get("iv_history_json") is None)
    if market_data and (invalidated or _pre_upgrade_row or _group_expired(
            row, "daily_at", int(ttls.get("iv_rank", 86_400)), now)):
        updates.update(await _refresh_daily(db, symbol, row, provider))
    else:
        # Cache hit: rebuild the engine-facing transients from their persisted
        # twins (underscore keys never survive the DB round-trip).
        try:
            hyd: dict[str, Any] = {
                "_rv_yz": _num(row.get("rv20_yz")),
                "_rv_cc": _num(row.get("rv20_cc")),
                "_iv_history": json.loads(row["iv_history_json"]) if row.get("iv_history_json") else [],
                "_ohlc": json.loads(row["ohlc_json"]) if row.get("ohlc_json") else [],
                "_closes": json.loads(row["closes_json"]) if row.get("closes_json") else [],
            }
            updates.update(hyd)
        except (ValueError, TypeError) as e:
            log.warning("research hydrate failed for %s: %s — refreshing", symbol, e)
            updates.update(await _refresh_daily(db, symbol, row, provider if market_data else None))
    if updates:
        merged = {**row, **updates, "symbol": symbol}
        try:
            await asyncio.to_thread(db.upsert_simmer_research, _persistable(merged))
        except Exception as e:
            log.warning("research cache upsert failed for %s: %s", symbol, e)
        row = merged
    else:
        row = dict(row)
    if "_catalysts" not in row:
        # Cache hit: rebuild the engine-shaped catalyst list from the stored flags.
        try:
            row["_catalysts"] = (json.loads(row.get("catalyst_flags") or "{}")
                                 .get("events") or [])
        except (TypeError, ValueError):
            row["_catalysts"] = []
    row["symbol"] = symbol
    row["_invalidated"] = invalidated
    return row


# ─────────────────────────────────────────────────────────────────────────────
# Chain → engine inputs
# ─────────────────────────────────────────────────────────────────────────────
def _dte_days(exp_iso: str) -> float:
    try:
        return float((date.fromisoformat(str(exp_iso)[:10]) - date.today()).days)
    except (TypeError, ValueError):
        return 0.0


def _expired(exp: Any, today: date | None = None) -> bool:
    """A contract whose expiration day has passed (today's own still counts)."""
    if not exp:
        return False
    try:
        return date.fromisoformat(str(exp)[:10]) < (today or date.today())
    except ValueError:
        return False


def choose_expiration(exps: Sequence[str], requested: str | None,
                      gates: dict | None = None) -> str:
    """`requested` must be listed (ValueError otherwise). Auto-pick: the NEXT
    AVAILABLE expiration — the nearest listed one that has not passed and that the
    DTE window allows (owner, 2026-12-29: "it should automatically pick the next
    expiry that it has by default"; it used to pick the one closest to 30 days).
    Today's own expiration counts until the day is over, the same as a pinned one.
    When the window allows none, the nearest one not yet passed (the engine's DTE
    gate will say why it scored badly)."""
    listed = sorted({str(e)[:10] for e in exps or [] if e})
    if not listed:
        raise ValueError("no expirations listed")
    if requested:
        req = str(requested)[:10]
        if req not in listed:
            raise ValueError(f"expiration {req} is not listed "
                             f"(available: {', '.join(listed[:8])}…)")
        return req
    g = gates or simmer_config.gates()
    lo, hi = float(g["dte_min"]), float(g["dte_max"])
    future = [e for e in listed if _dte_days(e) >= 0]          # sorted: nearest first
    in_window = [e for e in future if lo <= _dte_days(e) <= hi]
    if in_window:
        return in_window[0]
    return future[0] if future else listed[-1]


def _compute_walls(contracts: list[dict], spot: float, expiration: str) -> dict:
    """Bilateral GEX walls off the chain, reusing the parity-locked dealer
    aggregator + wall finder (reuse, not new math)."""
    try:
        de = compute_dealer_exposures(contracts, spot)
        buckets = de.get("exposures_by_date") or {}
        expos = buckets.get(expiration)
        if expos is None and buckets:
            expos = next(iter(buckets.values()))
        bw = find_gex_walls_bilateral(None, expos)
    except Exception as e:
        log.warning("wall computation failed: %s", e)
        return {}
    pw, cw = bw.get("put_wall"), bw.get("call_wall")
    return {
        "put_wall": pw.get("strike") if pw else None,
        "call_wall": cw.get("strike") if cw else None,
        "put_wall_strength": pw.get("strength") if pw else None,
        "call_wall_strength": cw.get("strength") if cw else None,
        "zero_gamma": None,   # index gamma-flip level: not derived per-name yet
    }


def _flow_aggregates(contracts: list[dict]) -> dict:
    call_vol = sum(int(c.get("volume") or 0) for c in contracts if c.get("side") == "call")
    put_vol = sum(int(c.get("volume") or 0) for c in contracts if c.get("side") == "put")
    total_oi = sum(int(c.get("open_interest") or 0) for c in contracts)
    total_vol = call_vol + put_vol
    return {
        "pcr_volume": (put_vol / call_vol) if call_vol else None,
        "vol_oi_ratio": (total_vol / total_oi) if total_oi else None,
    }


def _macro_valid_dte() -> float | None:
    try:
        cal = load_macro_calendar()
        return float((cal.valid_through - date.today()).days)
    except Exception as e:
        log.warning("macro calendar unavailable: %s", e)
        return None      # engine turns this into a visible macro veto


def _earnings_date_from_research(research: dict) -> str | None:
    """The resolved earnings ISO date, from the persisted catalyst_flags blob."""
    cf = (research or {}).get("catalyst_flags")
    if isinstance(cf, str):
        try:
            cf = json.loads(cf)
        except Exception:
            cf = None
    if isinstance(cf, dict) and cf.get("earnings_date"):
        return str(cf["earnings_date"])
    return None


def _earnings_inside_tenor(research: dict, dte: float) -> bool:
    return _earnings_within_days(research, dte)


def _earnings_within_days(research: dict, days: float | None) -> bool:
    """Any confirmed earnings catalyst falling within `days` from now."""
    if days is None:
        return False
    for c in research.get("_catalysts") or []:
        if str(c.get("type")) == "earnings":
            d = _num(c.get("days"))
            if d is not None and 0 <= d <= days:
                return True
    return False


# ── Per-ticker term structure (single-name ~30d vs ~90d slope) ──────────────
TERM_FAR_DTE_TARGET = 90.0      # sample the listed expiry nearest this DTE ...
TERM_FAR_DTE_MIN = 60.0         # ... but never nearer than this (else no signal)


def _nearest_dte(exps: Sequence[str], target: float,
                 min_dte: float | None = None) -> str | None:
    """Listed expiration whose DTE is closest to `target`, optionally floored at
    `min_dte`. Returns None when nothing qualifies (→ term_slope stays None)."""
    listed = sorted({str(e)[:10] for e in exps or [] if e})
    cands = [e for e in listed
             if _dte_days(e) >= (min_dte if min_dte is not None else 0.0)]
    if not cands:
        return None
    return min(cands, key=lambda e: abs(_dte_days(e) - target))


async def _term_structure_inputs(provider, symbol: str, exps: Sequence[str],
                                  near_exp: str, spot: float,
                                  iv_near: float | None) -> dict:
    """Fetch a far (~90 DTE) chain and derive the single-name term slope plus the
    far-expiry ATM IV/tenor the earnings-VRP decomposition reuses. One extra
    provider.chain call per symbol per sweep; skips gracefully (term_slope stays
    None, with a note) when no listed expiry ≥ ~60 DTE exists or the fetch fails.

    Returns a dict to merge into the engine's `research` block:
    term_slope / term_slope_pp / iv_far / t_far, plus `_term_note` when skipped."""
    near_dte = _dte_days(near_exp)
    far_exp = _nearest_dte(exps, TERM_FAR_DTE_TARGET, TERM_FAR_DTE_MIN)
    if far_exp is None or far_exp == near_exp:
        return {"_term_note": "no_far_expiry_ge_60dte"}
    try:
        far_chain = await provider.chain(symbol, far_exp)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.warning("term-structure far chain failed for %s@%s: %s",
                    symbol, far_exp, e)
        return {"_term_note": f"far_chain_failed:{type(e).__name__}"}
    iv_far = simmer_engine.atm_iv(far_chain or [], spot)
    if iv_near is None or iv_far is None:
        return {"_term_note": "far_atm_iv_unavailable"}
    ts = simmer_engine.term_structure(iv_near, iv_far)
    t_far = _dte_days(far_exp) / 365.0
    return {"term_slope": ts["term_slope"], "term_slope_pp": ts["term_slope_pp"],
            "iv_far": iv_far, "t_far": t_far, "far_expiration": far_exp,
            "_near_dte": near_dte}


def _persist_readiness(db, env: dict) -> int:
    """Envelope → simmer_readiness row (sync; call via to_thread). The condor's
    full four legs live inside the components JSON; short/long columns carry
    the put vertical so the outcome evaluator always has a primary short."""
    strikes = env.get("strikes") or {}
    if "put" in strikes:            # iron condor legs dict
        short_k, long_k = strikes["put"].get("short"), strikes["put"].get("long")
        width = None
    else:
        short_k, long_k = strikes.get("short"), strikes.get("long")
        width = strikes.get("width")
    vetoed = bool(env.get("veto_reasons"))
    components_json = json.dumps({
        "components": env.get("components") or {},
        "strikes": strikes,
        "avoid_if": env.get("avoid_if") or [],
        "data_quality": env.get("data_quality") or {},
        "metrics": {k: env.get("metrics", {}).get(k) for k in
                    ("iv_rank", "iv_percentile", "iv_percentile_effective",
                     "vrp", "em_1sd", "atm_iv",
                     "term_slope", "term_slope_pp", "max_pain",
                     "vrp_total_pp", "vrp_earnings_pp", "vrp_ex_earnings_pp")},
    }, default=str)
    return db.insert_simmer_readiness({
        "ts": _now_naive_utc(),
        "symbol": env.get("symbol"),
        "expiration": env.get("expiration"),
        "spot": env.get("spot"),
        "score": None if vetoed else env.get("score"),
        "vetoed": vetoed,
        "veto_reasons": json.dumps(env.get("veto_reasons") or []),
        "components": components_json,
        "regime": (env.get("regime") or {}).get("state"),
        "structure": env.get("structure"),
        "short_strike": short_k,
        "long_strike": long_k,
        "width": width,
        "credit_mid": env.get("credit_mid"),
        "credit_fill": env.get("credit_fill"),
        "max_loss": env.get("max_loss"),
        "pop_breakeven": env.get("pop_breakeven"),
        "expected_value": env.get("expected_value"),
        "alpha": env.get("alpha"),
        "engine_version": env.get("engine_version"),
        "settings_fingerprint": env.get("settings_fingerprint"),
    })


def _iv_change_from_snaps(snaps: Sequence[dict], icfg: dict) -> float | None:
    """iv_change from today's ATM-IV snapshots (oldest→newest). Needs ≥ 2
    snapshots; >0 means IV richened since the session's first snapshot. Baseline
    per config: normalized fractional change (default) or absolute vol points."""
    vals = [v for v in (_num(s.get("atm_iv")) for s in snaps or [])
            if v is not None and v > 0]
    if len(vals) < 2:
        return None
    first, latest = vals[0], vals[-1]
    if str(icfg.get("iv_change_baseline", "session_first")) == "vol_points":
        return latest - first
    return (latest - first) / first


async def _intraday_signals(db, provider, symbol: str, atm_iv: float | None,
                            session_date: str, persist: bool) -> dict:
    """Live short-tier inputs (docs/simmer_path_a_spec.md "DTE-tiered rules + debit handoff" Section 1), computed only during
    market hours by the caller. Returns {"rv_intraday", "iv_change"} — either may
    be None, which the engine reads as "absent" and falls back to the daily vol
    reference. NEVER raises and NEVER fabricates: every fetch/DB failure leaves
    the field None.

    `rv_intraday` = annualized realized vol of today's intraday OHLC.
    `iv_change`   = change vs the session's first ATM-IV snapshot; this sweep
                    APPENDS the current snapshot first (only when `persist`, so
                    the on-demand route never writes), then reads the session."""
    icfg = simmer_config.intraday()
    out: dict[str, Any] = {"rv_intraday": None, "iv_change": None}

    if hasattr(provider, "intraday_ohlc"):
        try:
            bars = await provider.intraday_ohlc(symbol)
        except Exception as e:                      # defensive — provider owns soft-fail
            log.warning("intraday_ohlc failed for %s: %s", symbol, e)
            bars = []
        if bars:
            out["rv_intraday"] = simmer_engine.intraday_realized_vol(
                bars, bars_per_day=int(icfg.get("bars_per_day", 78)),
                annualization=int(simmer_config.vol()["annualization_days"]),
                min_bars=int(icfg.get("min_bars", 4)))

    if db is not None and atm_iv is not None:
        snaps: list[dict] = []
        try:
            if persist:
                await asyncio.to_thread(db.insert_simmer_iv_intraday, symbol,
                                        _now_naive_utc(), atm_iv)
            snaps = await asyncio.to_thread(
                db.fetch_simmer_iv_intraday_today, symbol, session_date)
        except Exception as e:
            log.warning("intraday IV snapshot failed for %s: %s", symbol, e)
            snaps = []
        out["iv_change"] = _iv_change_from_snaps(snaps, icfg)
    return out


LIVE_CHAIN_MIN_SHARE = 0.5      # in session: score a chain once this much of it is re-quoted


async def analyze_symbol(tradier, db, symbol: str, expiration: str | None = None,
                         user_settings: dict | None = None,
                         regime: dict | None = None,
                         research: dict | None = None,
                         peer_vrp: Sequence[float] | None = None,
                         earnings_view: str = "consider",
                         persist: bool = True, keep_book: bool = False) -> dict:
    """THE single evaluation path. The sweep calls it per (symbol, expiration)
    with persist=True; `/simmer/analyze/{symbol}` calls it with persist=False.
    Same function, so on-demand and scheduled results can never diverge —
    mirroring how `engine.compute_engine_output` serves both the poller and
    `/snapshot`.

    Persisted rows are always the ENGINE's verdict: `user_settings` (route-side
    personalization) forces persist off, so calibration stays comparable across
    configurations.

    Market data flows through the SimmerDataProvider abstraction
    (simmer_data_provider.py): `tradier` may be a raw TradierClient — coerced
    into a TradierDataProvider, the identical pre-abstraction data path — or a
    configured provider (e.g. Yahoo) handed down by the sweep. Both return
    contracts already normalized to the poller's contract shape."""
    symbol = str(symbol).upper()
    provider = as_provider(tradier)
    cfg = simmer_config.resolved(symbol)
    if research is None:
        research = await load_research(db, symbol, provider)
    if regime is None:
        regime = state.regime or {}

    quote = await provider.quote(symbol)
    spot = _first_price(quote)
    if not spot:
        raise DataGap(f"no spot price for {symbol}")
    exps = await provider.expirations(symbol)
    chosen_exp = choose_expiration(exps, expiration, cfg["gates"])
    contracts = await provider.chain(symbol, chosen_exp)
    if not contracts:
        raise DataGap(f"empty chain for {symbol}@{chosen_exp}")
    if state.market_open and hasattr(provider, "live_chain"):
        # In session, only quotes from this session count (docs/simmer_path_b_spec.md §C3b).
        # In the first seconds only part of the chain is re-quoted: scoring that part would
        # misread the walls, so wait for the next pass until most of it is live.
        live = await provider.live_chain(symbol, chosen_exp)
        if len(live) < LIVE_CHAIN_MIN_SHARE * len(contracts):
            raise DataGap(f"{symbol}@{chosen_exp} not quoting live yet "
                          f"({len(live)}/{len(contracts)} contracts)")
        contracts = live
    if persist or keep_book:
        # Keep this sweep's live book around so the erosion pass can reprice open
        # alerts' frozen legs (transient; cleared at the top of every sweep).
        # `keep_book`: a contract read only because an open alert is still on it.
        state.chain_by_key[_key(symbol, chosen_exp)] = contracts
    dte = _dte_days(chosen_exp)
    walls = _compute_walls(contracts, spot, chosen_exp)
    flow = _flow_aggregates(contracts)

    # Per-ticker term structure + earnings-VRP inputs: sample a far (~90 DTE)
    # chain for the single-name slope, replacing the market-only VIX slope for
    # this signal. The far-expiry ATM IV feeds the earnings VRP decomposition.
    iv_near = simmer_engine.atm_iv(contracts, spot)
    term = await _term_structure_inputs(provider, symbol, exps, chosen_exp,
                                        spot, iv_near)
    # Earnings inside the ~90d window (but the catalyst gate hard-vetoes those
    # inside the trade tenor) makes the front IV carry event premium — flag it
    # so the decomposition attributes it and the soft avoid_if can fire.
    far_window = _num(term.get("t_far"))
    earnings_vrp_event = _earnings_within_days(
        research, far_window * 365.0 if far_window else None)

    # Short-tier intraday feed (docs/simmer_path_a_spec.md "DTE-tiered rules + debit handoff" Section 1) — ONLY during market
    # hours. Off-hours we do NOT fetch intraday (the closed-hours freeze stays
    # intact and short tiers fall back to the daily vol reference). A snapshot is
    # appended only on the persisted sweep path (persist=True), never on-demand.
    intraday_sig: dict[str, Any] = {"rv_intraday": None, "iv_change": None}
    if state.market_open and simmer_config.intraday().get("intraday_feed_enabled", True):
        # Session keyed on the UTC calendar day: snapshots are stored with a UTC
        # ts, and US regular trading hours (13:30–20:00 UTC) never span a UTC
        # midnight, so the whole session shares one UTC date — the filter and the
        # stored ts can never disagree at a timezone boundary.
        intraday_sig = await _intraday_signals(
            db, provider, symbol, iv_near,
            datetime.now(timezone.utc).date().isoformat(), persist)

    inputs: dict[str, Any] = {
        "symbol": symbol,
        "spot": spot,
        "expiration": chosen_exp,
        "dte": dte,
        "chain": contracts,
        "research": {
            "iv_history": research.get("_iv_history") or [],
            "iv_history_days": len(research.get("_iv_history") or []),
            "iv_rank": research.get("iv_rank"),
            "iv_percentile": research.get("iv_percentile"),
            "rv_yang_zhang": research.get("_rv_yz"),
            "rv_close_to_close": research.get("_rv_cc"),
            "ohlc": research.get("_ohlc") or [],
            # Short-tier live vol inputs — None off-hours / on any failure, which
            # the engine reads as absent and falls back to the daily reference.
            "rv_intraday": intraday_sig.get("rv_intraday"),
            "iv_change": intraday_sig.get("iv_change"),
            "peer_vrp_ratios": list(peer_vrp or []),
            # Per-ticker term structure (real single-name slope, not the index
            # VIX/VIX3M overlay) + the far-expiry legs the earnings-VRP
            # decomposition reuses. Absent keys → term_slope stays None.
            "term_slope": term.get("term_slope"),
            "term_slope_pp": term.get("term_slope_pp"),
            "iv_far": term.get("iv_far"),
            "t_far": term.get("t_far"),
            "earnings_vrp_event": earnings_vrp_event,
            "walls": walls,
            "catalysts": research.get("_catalysts") or [],
            "macro_valid_through_dte": _macro_valid_dte(),
            # horizon_days: soonest expected impact across the scored window
            # (simmer_news aggregates MIN). The engine gates sentiment OUT when
            # this exceeds the tenor — undated worries must not move a 2-DTE
            # verdict. Missing => undated => inert, which fails closed.
            "sentiment": {"score": research.get("sentiment_score"),
                          "horizon_days": research.get("sentiment_horizon_days"),
                          "velocity_p": research.get("velocity_p")},
            "days_to_cover": research.get("days_to_cover"),
            "earnings_inside_tenor": _earnings_inside_tenor(research, dte),
            "index": {"vix_ts": (regime or {}).get("vix_ts"),
                      "dispersion": (state.dispersion or {}).get("share")
                      if state.dispersion else None},
        },
    }
    if user_settings:
        inputs["settings"] = user_settings

    # Earnings mode: when the chosen expiry sits in an earnings window, pass the
    # CACHED bias (computed on demand by /simmer/earnings) into the engine so it
    # skips the hard earnings veto and folds the cached bias into the score. The
    # sweep never calls Gemini here — it reads the cache only.
    #
    # The card DISPLAYS the "consider" verdict by default (earnings folded, a
    # no-go held back — never a hard catalyst veto). We ALSO compute the "ignore"
    # verdict (pure ex-earnings) and attach it as `earnings_alt`, so the card's
    # toggle switches views with ZERO re-analysis — pure display swap. Alerts key
    # off the consider view (a no-go can't be "ready", so nothing auto-fires a
    # sell-through-earnings alert).
    _in_earnings = bool(inputs["research"].get("earnings_inside_tenor"))
    if _in_earnings:
        _erow = None
        _edate = _earnings_date_from_research(research)
        if _edate and db is not None:
            try:
                _erow = await asyncio.to_thread(
                    db.get_simmer_earnings_bias, symbol, _edate)
            except Exception as e:
                log.debug("earnings bias read failed for %s: %s", symbol, e)
        _ebase = {
            "in_window": True,
            "earnings_date": _edate,
            "direction": (_erow or {}).get("direction"),
            "confidence": (_erow or {}).get("confidence"),
            "go": bool((_erow or {}).get("go")) if _erow else False,
            "rationale": (_erow or {}).get("rationale"),
        }
        inputs["earnings"] = {**_ebase, "view": earnings_view}

    env = simmer_engine.evaluate_readiness(inputs, cfg)
    if _in_earnings:
        # Compute the OTHER view once (cheap pure math; same inputs) so the UI can
        # switch consider↔ignore instantly without another analyze.
        _alt_view = "ignore" if earnings_view != "ignore" else "consider"
        _alt_inputs = {**inputs, "earnings": {**inputs["earnings"], "view": _alt_view}}
        _alt = simmer_engine.evaluate_readiness(_alt_inputs, cfg)
        env["earnings_alt"] = {
            "view": _alt_view,
            "decision": _alt.get("decision"),
            "score": _alt.get("score"),
            "structure": _alt.get("structure"),
            "strikes": _alt.get("strikes"),
            "veto_reasons": _alt.get("veto_reasons"),
            "credit_fill": _alt.get("credit_fill"),
            "pop_breakeven": _alt.get("pop_breakeven"),
            "expected_value": _alt.get("expected_value"),
            "alpha": _alt.get("alpha"),
        }
    env["computed_at"] = _utc_iso()
    # Market state at compute time — lets the UI stamp a closed-hours result
    # "as of last session" and show a check-back hint that clears when live.
    env["market_open"] = bool(state.market_open)
    env["market_reason"] = state.market_reason
    env["flow"] = flow
    # Surface WHY the single-name term slope is absent (no far expiry, fetch
    # failure) rather than leaving a silent None. Attached only when skipped, so
    # the healthy path's envelope shape is unchanged.
    if term.get("_term_note"):
        dq0 = env.get("data_quality")
        if not isinstance(dq0, dict):
            dq0 = env["data_quality"] = {}
        dq0["term_structure"] = term["_term_note"]
    # Provider-level data-quality notes (Yahoo chain rejects, crumb failures,
    # …) ride the engine's own data_quality dict so they persist with the row.
    # Attached only when non-empty: the default Tradier path emits none, so
    # pre-abstraction envelope shapes are byte-identical.
    provider_notes = provider.take_data_quality_notes()
    if provider_notes:
        dq = env.get("data_quality")
        if not isinstance(dq, dict):
            dq = env["data_quality"] = {}
        dq["provider"] = {"name": provider.provider_name, "notes": provider_notes}
    if persist and db is not None and not user_settings:
        try:
            env["readiness_id"] = await asyncio.to_thread(_persist_readiness, db, env)
        except Exception as e:
            log.warning("readiness persist failed for %s@%s: %s", symbol, chosen_exp, e)
    return env


async def _writeback_flow(db, symbol: str, research: dict, env: dict) -> None:
    """Per-sweep flow/VRP write-back into tier-1 so next sweep's cross-sectional
    percentile has fresh peers. Best-effort."""
    if db is None:
        return
    m = env.get("metrics") or {}
    merged = {**_persistable(research),
              "symbol": symbol,
              "iv_rv_ratio": m.get("vrp"),
              "vrp_xsect_pct": m.get("iv_percentile_cross_sectional"),
              "vol_oi_ratio": (env.get("flow") or {}).get("vol_oi_ratio"),
              "pcr_volume": (env.get("flow") or {}).get("pcr_volume"),
              "flow_at": _now_naive_utc()}
    try:
        await asyncio.to_thread(db.upsert_simmer_research, merged)
    except Exception as e:
        log.warning("flow write-back failed for %s: %s", symbol, e)


# ─────────────────────────────────────────────────────────────────────────────
# Cross-sectional dispersion
# ─────────────────────────────────────────────────────────────────────────────
def apply_dispersion(results: dict[str, dict], regime: dict | None) -> dict | None:
    """Many names spiking IV together while the index reads calm is ONE sector
    shock, not many opportunities — the case none of the index fingerprints can
    see, because on the name itself the shock looks like opportunity (rich
    premium, no red flags). Suppress the affected sector cluster(s)."""
    symbols = {str(env.get("symbol")) for env in results.values()}
    if not symbols:
        state.dispersion = None
        return None
    spiking: set[str] = set()
    for env in results.values():
        ivp = (env.get("metrics") or {}).get("iv_percentile_effective")
        if ivp is not None and float(ivp) >= IV_SPIKE_PERCENTILE:
            spiking.add(str(env.get("symbol")))
    share = len(spiking) / len(symbols)
    threshold = float(simmer_config.regime().get("dispersion_threshold", 0.35))
    calm = bool((regime or {}).get("calm"))
    triggered = share > threshold and calm and len(spiking) >= 2
    clusters: set[str] = set()
    if triggered:
        for sym in spiking:
            clusters.add(str(simmer_config.ticker_rule(sym).get("sector") or "unknown"))
        for env in results.values():
            sym = str(env.get("symbol"))
            sector = str(simmer_config.ticker_rule(sym).get("sector") or "unknown")
            if sector in clusters:
                env["sector_dispersion_suppressed"] = True
                if "sector_dispersion" not in (env.get("avoid_if") or []):
                    env.setdefault("avoid_if", []).append("sector_dispersion")
        log.warning("sector dislocation: %.0f%% of watched names spiking IV in a "
                    "calm regime — suppressing cluster(s) %s",
                    share * 100, sorted(clusters))
    disp = {"share": round(share, 4), "spiking": sorted(spiking),
            "threshold": threshold, "regime_calm": calm,
            "triggered": triggered, "clusters": sorted(clusters)}
    state.dispersion = disp
    return disp


# ─────────────────────────────────────────────────────────────────────────────
# Alert state machine (hysteresis) + per-user fan-out
# ─────────────────────────────────────────────────────────────────────────────
def update_alert_state(key: str, env: dict, threshold: float,
                       now: float | None = None) -> bool:
    """Advance one (symbol, expiration) through cold/ready/cooling/vetoed.
    Returns True exactly when an alert should FIRE (a transition into `ready`
    from an armed state). Re-arms only after the score has stayed below
    threshold − HYSTERESIS_MARGIN for READY_DWELL_SEC — without that, a score
    oscillating around the threshold would emit an alert every sweep."""
    now = time.time() if now is None else now
    st = state.alert_states.get(key) or {"state": "cold", "since": now}
    cur = st["state"]
    vetoed = bool(env.get("veto_reasons"))
    suppressed = bool(env.get("sector_dispersion_suppressed"))
    score = float(env.get("score") or 0.0)
    ready_cond = (not vetoed) and (not suppressed) and score >= threshold
    fire = False

    if vetoed:
        st = {"state": "vetoed", "since": now}
    elif cur in ("cold", "vetoed"):
        if ready_cond:
            st = {"state": "ready", "since": now}
            fire = True
    elif cur == "ready":
        if score < threshold - HYSTERESIS_MARGIN or suppressed:
            st = {"state": "cooling", "since": now}
        # inside [threshold − margin, ∞): stay ready, no re-fire
    elif cur == "cooling":
        if ready_cond:
            st = {"state": "ready", "since": now}     # resumed — NOT a new alert
        elif score >= threshold - HYSTERESIS_MARGIN:
            st = {"state": "cooling", "since": now}   # dwell clock resets
        elif now - float(st.get("since") or now) >= READY_DWELL_SEC:
            st = {"state": "cold", "since": now}      # re-armed
    state.alert_states[key] = st
    return fire


_EVENT_BAND_RANK = {"cold": 0, "watch": 1, "ready": 2}
_EVENT_FOR_RANK = {1: "watch_entered", 2: "ready"}


def event_transitions(key: str, env: dict, watch_threshold: float,
                      ready_threshold: float) -> list[str]:
    """Upstream Pub/Sub edge detector (docs/simmer_path_a_spec.md "DTE-tiered rules + debit handoff" sibling contract).

    Returns the state(s) to publish for THIS sweep of one (symbol, expiration):
    a `watch_entered` when the score first crosses the watch threshold upward and
    a `ready` when it crosses the ready threshold upward. A jump that skips the
    watch band (cold→ready in one sweep) still crossed the watch threshold, so it
    emits BOTH — each boundary crossed upward yields its event. Downward moves and
    a vetoed/suppressed verdict update the band silently (no event). Distinct from
    `update_alert_state`: no hysteresis here — same-day re-crossings are collapsed
    downstream by the per-UTC-day `event_id`, so a plain edge detector is right."""
    vetoed = bool(env.get("veto_reasons"))
    suppressed = bool(env.get("sector_dispersion_suppressed"))
    score = float(env.get("score") or 0.0)
    if vetoed or suppressed:
        new_band = "cold"
    elif score >= ready_threshold:
        new_band = "ready"
    elif score >= watch_threshold:
        new_band = "watch"
    else:
        new_band = "cold"
    prev_rank = _EVENT_BAND_RANK.get(state.event_bands.get(key, "cold"), 0)
    new_rank = _EVENT_BAND_RANK[new_band]
    state.event_bands[key] = new_band
    return [_EVENT_FOR_RANK[r] for r in range(prev_rank + 1, new_rank + 1)]


def _passes_user_filters(env: dict, user_settings: dict, regime: dict | None) -> bool:
    """EACH user's ALERT bar over the shared verdict, applied at WRITE time.

    Only `min_score` is user-controlled now — the alert-strictness preset. The
    old per-user `structures_enabled` / `regime_strictness` filters were removed
    from the UI (engine behavior is admin-global), so they are NOT applied here:
    a leftover value in a row must not silently filter alerts a user can no
    longer see or clear. `regime` is kept in the signature for callers."""
    score = float(env.get("score") or 0.0)
    ms = _num(user_settings.get("min_score"))
    if ms is not None and score < simmer_config.clamp_setting("min_score", ms):
        return False
    return True


def _json_safe(obj: Any) -> Any:
    return json.loads(json.dumps(obj, default=str))


# Writes that failed and are finished on the next check. In memory: after a restart the
# persisted `replaces` link still keeps a replaced alert out of the feed.
_unmarked_alerts: set[str] = set()                  # replaced alerts not yet marked so
_unsent_ready: dict[str, set[str]] = {}             # unfinished fan-out: key -> users already handled


async def _place_alert(row: dict, replacing: Sequence[str] = ()) -> bool | None:
    """Every alert gets its own id. Placing one that takes over from earlier alerts records
    the id it replaces and marks those as replaced; nothing is deleted. Returns True when a
    NEW alert was created, False when it was already there (or this one row was refused),
    None when the database is unavailable.

    One alert can be replaced exactly once (unique `replaces`), so if a write fails half
    way the next check finds the replacement already there and only finishes the marking."""
    ids = [str(i) for i in replacing]
    supabase_admin.last_write_error = ""            # the notice must carry THIS failure
    refused = False
    try:
        created = await supabase_admin.insert_unique(
            "simmer_alerts", {**row, "replaces": ids[0]} if ids else row)
    except supabase_admin.RowRefused:
        created, refused = False, True
    marked = not refused
    if created is not None and ids and not refused:
        marked = await _mark_replaced({"id": f"in.({','.join(ids)})"})
        if not marked:
            _unmarked_alerts.update(ids)
    if (created is None or not marked) and supabase_admin.last_write_error:
        await emailer.notify_admin(
            f"Simmer alert write failed ({row.get('symbol')})",
            f"{supabase_admin.last_write_error}\n"
            + ("The database refused this one alert; the other users are not affected."
               if refused else "Retried on the next check."),
            from_email=get_settings().simmer_alert_from_email)
    return created


def _db_configured() -> bool:
    cfg = get_settings()
    return bool(cfg.supabase_url and cfg.supabase_service_key)


async def _finish_marking() -> None:
    """Mark the replaced alerts whose marking failed on an earlier check."""
    ids = sorted(_unmarked_alerts)
    if ids and await _mark_replaced({"id": f"in.({','.join(ids)})"}):
        _unmarked_alerts.difference_update(ids)


async def _mark_replaced(filters: dict) -> bool:
    return await supabase_admin.update_rows(
        "simmer_alerts", {**filters, "replaced_at": "is.null"},
        {"replaced_at": datetime.now(timezone.utc).isoformat()})


async def _has_open_alert(user_id: str, symbol: str, expiration: str | None,
                          alert_state: str = "ready") -> bool:
    """True if this user already has an UNACKNOWLEDGED alert of `alert_state` for
    symbol+expiry. Persistent dedup so a watcher restart (which clears in-memory
    hysteresis) can't stack a duplicate alert / re-send its email. Scoped to the
    state so an open `exit` (downgrade) alert does NOT block a genuine re-entry
    `ready` — a recovered name supersedes its exit (see fanout_alert). On a Supabase
    read error returns False (fail-open: better a rare duplicate than a silently
    dropped alert)."""
    filters = {"user_id": f"eq.{user_id}", "symbol": f"eq.{symbol}",
               "acknowledged": "eq.false", "state": f"eq.{alert_state}",
               "replaced_at": "is.null"}
    if expiration:
        filters["expiration"] = f"eq.{expiration}"
    rows = await supabase_admin.select_many("simmer_alerts", "id", filters, limit=1)
    return bool(rows)


async def _email_readiness_alert(user_id: str, env: dict) -> bool:
    """Best-effort readiness email to one opted-in user. Never raises — an email
    outage must not break the alert fan-out. Returns True only if actually sent."""
    try:
        email = await supabase_admin.get_user_email(user_id)
        if not email:
            log.info("[alert-email] no email for user %s — skipping", user_id)
            return False
        settings = get_settings()
        subject, html = simmer_email.render_readiness_email(
            env, app_url=settings.simmer_app_url)
        sent = await emailer.send_email(
            email, subject, html, from_email=settings.simmer_alert_from_email)
        if sent:
            log.info("[alert-email] sent %s readiness to %s", env.get("symbol"), user_id)
        return sent
    except Exception:
        log.exception("[alert-email] failed for user %s", user_id)
        return False


async def fanout_alert(env: dict, regime: dict | None,
                       done: set[str] | None = None) -> int | None:
    """Write `simmer_alerts` rows via the service-role key (deliberately no RLS
    insert policy for users — only the backend writes alerts), one row per user
    watching this symbol whose own settings pass. Payload = the full engine
    envelope, so the UI can show WHY without recomputing and calibration can
    later ask which components predicted outcomes.

    Stops when the watchlist, the user's current alert or a write fails, and returns None:
    call it again with the same `done` set, which holds the users already handled, to resume with the rest. Otherwise
    returns the number of alerts written."""
    done = set() if done is None else done
    symbol = str(env.get("symbol") or "").upper()
    expiration = _iso_date(env.get("expiration"))
    rows = await supabase_admin.select_many(
        "simmer_watchlist", "user_id,symbol,expiration,overrides",
        {"symbol": f"eq.{symbol}", "active": "eq.true"})
    if rows is None and _db_configured():
        log.warning("alert: watchlist read failed for %s@%s — retrying next sweep", symbol, expiration)
        return None
    if rows is None:
        log.info("alert (supabase unconfigured, not fanned out): %s@%s score=%.1f %s",
                 symbol, expiration, float(env.get("score") or 0.0), env.get("structure"))
        state.alerts_fired += 1
        return 0
    written = 0
    payload = _json_safe(env)
    rq_owns = await overnight.owner_check(rows)
    for r in rows:
        if rq_owns(r):
            continue     # the overnight engine owns it for this user today
        wexp = _iso_date(r.get("expiration"))
        if wexp and wexp != expiration:
            continue     # user pinned a different expiry for this name
        uid = r.get("user_id")
        if not uid or str(uid) in done:
            continue
        settings_row = await supabase_admin._select_one(
            "simmer_settings", "user_id", str(uid),
            "min_score,structures_enabled,regime_strictness,gate_overrides,notify_email") or {}
        if not _passes_user_filters(env, settings_row, regime):
            continue
        # Durable one-per-open-alert dedup. update_alert_state's hysteresis fires
        # once per transition, but it's IN-MEMORY: a watcher restart resets it and
        # the next ready sweep would re-fire. So skip if this user already has an
        # UNACKNOWLEDGED alert for this symbol+expiry — no duplicate row, no repeat
        # email, until they acknowledge (which re-arms the next genuine transition).
        if await _has_open_alert(str(uid), symbol, expiration):
            done.add(str(uid))
            continue
        # A genuine re-entry takes over from whatever is current for this pick (an `exit`,
        # or an acknowledged `ready`), so the feed never shows two states side by side.
        current = await supabase_admin.select_many(
            "simmer_alerts", "id",
            {"user_id": f"eq.{uid}", "symbol": f"eq.{symbol}", "expiration": f"eq.{expiration}",
             "state": "in.(ready,exit)", "replaced_at": "is.null"}, order="created_at.desc")
        if current is None:
            return None
        ok = await _place_alert({
            "user_id": uid,
            "symbol": symbol,
            "expiration": expiration,
            "score": round(float(env.get("score") or 0.0), 2),
            "state": "ready",
            "structure": env.get("structure"),
            "payload": payload,
        }, [a["id"] for a in current])
        if ok is None:
            return None
        written += 1 if ok else 0
        done.add(str(uid))
        # Opt-in per user (notify_email), best-effort — never let it break fanout.
        # Dedup is inherited from the open-alert guard above: exactly one email per
        # outstanding alert, even if the user never acknowledges.
        if ok and settings_row.get("notify_email"):
            await _email_readiness_alert(str(uid), env)
    state.alerts_fired += 1
    return written


# ── Regular-readiness exit alert (A) + erosion chip (B) ─────────────────────
# The short side of a credit spread, by structure. bull_put is short the put
# (bullish); bear_call is short the call (bearish). Used to reprice the alert's
# frozen legs and to decide a short-strike breach.
_SPREAD_SIDE = {"bull_put": "put", "bear_call": "call"}
# Directional sign of a structure. A flip only matters for an EXIT when the sign
# REVERSES (bull_put↔bear_call → product < 0): your credit spread is now wrong-way.
# iron_condor is neutral (0), so a bull_put→iron_condor re-pick — which still
# contains your put side and leaves the name tradable — never reads as a reversal.
_STRUCT_DIR = {"bull_put": 1, "bear_call": -1, "iron_condor": 0}


def _reprice_close_cost(chain: list, structure: str | None,
                        strikes: dict | None) -> float | None:
    """Current mid cost to CLOSE the exact frozen legs, from the live book.
    For a credit spread this rises as the position moves against you (the thing
    the user sees as "the ask getting higher"). None if the legs aren't on the
    book. Reuses the engine's own package-quote so it stays consistent with how
    the credit was priced at entry."""
    from . import simmer_engine as se
    if not chain or not structure or not strikes:
        return None
    try:
        if structure in _SPREAD_SIDE:
            pq = se._package_quote(chain, _SPREAD_SIDE[structure],
                                   float(strikes["short"]), float(strikes["long"]))
            return pq["credit_mid"] if pq.get("ok") else None
        if structure == "iron_condor":
            put, call = strikes.get("put") or {}, strikes.get("call") or {}
            pqp = se._package_quote(chain, "put", float(put["short"]), float(put["long"]))
            pqc = se._package_quote(chain, "call", float(call["short"]), float(call["long"]))
            if pqp.get("ok") and pqc.get("ok"):
                return pqp["credit_mid"] + pqc["credit_mid"]
    except (KeyError, TypeError, ValueError):
        return None
    return None


def _short_strike_breached(structure: str | None, strikes: dict | None,
                           spot: float | None) -> bool:
    """True when spot has crossed the short strike — the position is in the money
    on the side you're short (the "deep ITM" red state)."""
    if not structure or not strikes or spot is None:
        return False
    try:
        if structure == "bull_put":
            return spot <= float(strikes["short"])
        if structure == "bear_call":
            return spot >= float(strikes["short"])
        if structure == "iron_condor":
            put, call = strikes.get("put") or {}, strikes.get("call") or {}
            return spot <= float(put["short"]) or spot >= float(call["short"])
    except (KeyError, TypeError, ValueError):
        return False
    return False


async def fanout_exit_alert(env: dict, exit_band: float) -> int | None:
    """Feature A — when a fired readiness pick LOSES ready, replace its alert.

    A pick is 'lost' when the engine no longer offers the SAME structure as a
    ready call: it flips structure, drops clearly below the band (score <
    exit_band, with ready-hysteresis built into exit_band so a dip inside the band
    does NOT fire), or is vetoed. For every user holding a `ready` alert on this
    symbol+expiry — acknowledged or not — the stale alert is marked replaced and a new
    `exit`-state alert takes its place, carrying the from→to in its payload so the
    card and modal can say "manage it". No min-score gate: an exit is about a
    position the user already took, not a fresh entry.

    Stops at the first failed read or write and returns None; the `ready` rows not handled
    yet are still there, so the next sweep resumes with them."""
    symbol = str(env.get("symbol") or "").upper()
    expiration = _iso_date(env.get("expiration"))
    score = float(env.get("score") or 0.0)
    cur_structure = env.get("structure")
    cur_decision = env.get("decision")
    vetoed = bool(env.get("veto_reasons"))
    rows = await supabase_admin.select_many(
        "simmer_alerts", "id,user_id,structure",
        {"symbol": f"eq.{symbol}", "expiration": f"eq.{expiration}", "state": "eq.ready",
         "replaced_at": "is.null"})
    if rows is None and _db_configured():
        return None
    if not rows:
        return 0
    watch = await supabase_admin.select_many(
        "simmer_watchlist", "user_id,symbol,overrides",
        {"symbol": f"eq.{symbol}", "active": "eq.true"})
    if watch is None:
        # Can't tell whose name this is. Nothing is lost by waiting: the `ready` row stays
        # put, so the next sweep retries the exit.
        log.warning("[exit] watchlist read failed for %s — retrying next sweep", symbol)
        return None
    rq_owns = await overnight.owner_check(watch)
    rq_users = {w.get("user_id") for w in watch if rq_owns(w)}
    written = 0
    for row in rows:
        if row.get("user_id") in rq_users:
            continue     # overnight_alert_fanout corrects this alert for them
        prev_structure = row.get("structure")
        # A still-ready flip is an EXIT only on a DIRECTIONAL reversal (your spread
        # is now wrong-way). A same-side re-pick (bull_put→iron_condor) is not — the
        # engine still rates the held position tradable, so nagging a close would be
        # a false positive.
        reversed_dir = _STRUCT_DIR.get(cur_structure, 0) * _STRUCT_DIR.get(prev_structure, 0) < 0
        dropped = (cur_decision != "ready" or vetoed) and score < exit_band
        if not (reversed_dir or dropped):
            continue
        if vetoed:
            reason = f"Vetoed — {(env.get('veto_reasons') or ['no longer tradable'])[0]}"
        elif reversed_dir and cur_decision == "ready":
            reason = f"Direction reversed — engine now prefers {cur_structure} (was {prev_structure})"
        elif cur_structure:
            reason = f"Dropped from ready to {cur_decision} ({prev_structure} → {cur_structure}, score {score:.0f})"
        else:
            reason = f"No longer a ready setup — dropped to {cur_decision} (score {score:.0f})"
        payload = _json_safe({**env, "exit": {
            "from_structure": prev_structure, "to_structure": cur_structure,
            "to_decision": cur_decision, "reason": reason, "score": round(score, 2)}})
        ok = await _place_alert({
            "user_id": row.get("user_id"), "symbol": symbol, "expiration": expiration,
            "score": round(score, 2), "state": "exit",
            "structure": cur_structure or prev_structure, "payload": payload}, [row["id"]])
        if ok is None:
            return None
        written += 1 if ok else 0
    if written:
        log.info("[exit] replaced %d ready alert(s) for %s@%s (now %s)",
                 written, symbol, expiration, cur_decision)
    return written


async def update_erosion_chips(results: dict[str, dict]) -> None:
    """Feature B — the inline erosion indicator (NOT an alert, no new row, no beep).

    Each sweep, reprice every open `ready`/`exit` alert's OWN frozen legs against
    the live book. The chip reads from `payload.erosion.level`:
      · "eroding"  — cost-to-close has stayed ≥ warn_ratio× the entry credit for a
                     sustained window (~10 min); clears the moment it recovers below
                     clear_ratio× (self-clearing, never sticky).
      · "deep_itm" — the short strike is breached right now (a position fact, shown
                     immediately regardless of the window).
    The alert payload is written ONLY when the level actually changes, so a quietly
    deteriorating position costs at most a handful of writes a day."""
    cfg = simmer_config.readiness_drift()
    if not cfg.get("erosion_enabled", True):
        return
    window = float(cfg.get("erosion_window_sec", 600))
    warn = float(cfg.get("erosion_warn_ratio", 1.20))
    clear = float(cfg.get("erosion_clear_ratio", 1.05))
    now = time.time()
    seen_ids: set[str] = set()
    for key, env in results.items():
        symbol = str(env.get("symbol") or "").upper()
        expiration = _iso_date(env.get("expiration"))
        chain = state.chain_by_key.get(key)
        spot = _num(env.get("spot"))
        if not chain or spot is None:
            continue
        rows = await supabase_admin.select_many(
            "simmer_alerts", "id,payload",
            {"symbol": f"eq.{symbol}", "expiration": f"eq.{expiration}",
             "state": "in.(ready,exit)", "replaced_at": "is.null"})
        for row in rows or []:
            payload = dict(row.get("payload") or {})
            structure = payload.get("structure")
            strikes = payload.get("strikes") or {}
            entry_credit = _num(payload.get("credit_mid"))
            if not structure or entry_credit is None or entry_credit <= 0:
                continue
            cost_now = _reprice_close_cost(chain, structure, strikes)
            if cost_now is None:
                continue
            aid = str(row.get("id"))
            seen_ids.add(aid)
            ratio = cost_now / entry_credit
            breached = _short_strike_breached(structure, strikes, spot)
            st = state.erosion_by_alert.get(aid)
            if st is None:
                # First time we see this alert this process (fresh, or after a
                # restart). Seed from whatever the stored payload already shows so a
                # stale chip is corrected: without this, a restart recomputes "none"
                # on an alert whose payload says "eroding", and since that equals the
                # in-memory default nothing is written and the stale chip lingers.
                prior = payload.get("erosion")
                prior_level = prior.get("level") if isinstance(prior, dict) else None
                st = {"since": None, "level": prior_level or "none"}
                if prior_level == "eroding":
                    # It was already past the window before the restart — keep it
                    # flagged while still elevated; a recovery below clear resets it.
                    st["since"] = now - window - 1.0
            if ratio >= warn and st.get("since") is None:
                st["since"] = now                 # started staying elevated
            elif ratio < clear:
                st["since"] = None                # recovered — reset the clock
            eroding = st.get("since") is not None and (now - st["since"]) >= window
            level = "deep_itm" if breached else ("eroding" if eroding else "none")
            if level != st.get("level"):
                st["level"] = level
                erosion = None if level == "none" else {
                    "level": level, "cost_now": round(cost_now, 4),
                    "entry_credit": round(entry_credit, 4), "ratio": round(ratio, 3),
                    "breached": bool(breached), "as_of": _utc_iso()}
                await supabase_admin.update_rows(
                    "simmer_alerts", {"id": f"eq.{aid}"},
                    {"payload": _json_safe({**payload, "erosion": erosion})})
            state.erosion_by_alert[aid] = st
    # Drop confirm-state for alerts that are gone (acked/deleted) so the dict can't grow.
    for gone in set(state.erosion_by_alert) - seen_ids:
        state.erosion_by_alert.pop(gone, None)


# ── Overnight catalyst alerts (docs/simmer_path_b_spec.md) ────────────
OVERNIGHT_ALERT_MIN = 70        # fallback; live value from simmer_config.overnight_alert()

_SELL_CALLS = ("sell_bear_call", "sell_bull_put")
_STRUCT_CALL = {"bull_put": "sell_bull_put", "bear_call": "sell_bear_call"}
_CALL_NAME = {"sell_bull_put": "bull put", "sell_bear_call": "bear call",
              "iron_condor": "iron condor", "wait": "wait", "skip": "skip"}


def _overnight_alert_action(call: str, conf: float, shown: dict | None, cfg: dict) -> str | None:
    """What to do with one user's overnight alert for one name this tick. Pure.

    The alert only reports. WHEN a call changes is decided, and confirmed, by the engine
    (combiner.advance); there is no second wait and no daily limit here.

    `call`/`conf` = the engine's current decision. `shown` = the last overnight alert this
    user got today ({call, state, acknowledged, score}), or None.

      "enter"  — tell them about a (new) sell call; replaces whatever was shown.
      "exit"   — the sell call they were shown is off; replaces it with a warning.
      "update" — same call, conviction moved: refresh the number in place, no sound.
      None     — nothing changed.

    `min_conf` gates the FIRST alert on a name. After that every change gets through,
    acknowledged or not; an unchanged call never re-pops."""
    sell = call in _SELL_CALLS
    strong = sell and conf >= float(cfg.get("min_conf", OVERNIGHT_ALERT_MIN))
    if shown is None:
        return "enter" if strong else None
    if shown["state"] == "exit":                  # last told "it's off"
        return "enter" if strong or (sell and call != shown["call"]) else None
    if shown["call"] == call:
        moved = abs(conf - float(shown.get("score") or 0)) >= float(cfg.get("rise", 5))
        return "update" if moved and not shown.get("acknowledged") else None
    return "enter" if strong else "exit"


# What a day starts with until the user changes it (owner, 2026-12-22).
BIAS_DEFAULT = {"enabled": True, "mode": "auto", "source": "rq_breadth"}


def resolve_bias(row: dict | None) -> dict | None:
    """A user's bias row for today → what applies now (spec §9.2), or None for no bias.
    Manual: the label picked (none picked = no bias). Auto: the settled reading of the
    chosen source (RQ breadth by default, or Matrix). `early_close` is manual only."""
    if not row or not row.get("enabled"):
        return None
    mode = row.get("mode") or "manual"
    source = row.get("source") or "rq_breadth"
    if mode == "auto":
        label, changes = direction.settled(source), direction.changes(source)
    else:
        label, changes, source = row.get("bias"), None, None
    if label not in combiner.BIAS_LABELS:
        return None
    return {"label": label, "mode": mode, "source": source, "changes": changes,
            "early_close": mode == "manual"}


async def market_biases(session_day: str, users: set[str]) -> dict[str, dict] | None:
    """{user_id: bias} for users with a market bias on today. No row = the default (on,
    Auto). Turned off, or manual with nothing picked, means no bias. None on a failed read."""
    if not users:
        return {}
    rows = await supabase_admin.select_many(
        "simmer_market_bias", "user_id,enabled,mode,bias,source",
        {"session_date": f"eq.{session_day}", "user_id": f"in.({','.join(sorted(users))})"})
    if rows is None:
        return None
    saved = {str(r["user_id"]): r for r in rows}
    out = {u: resolve_bias(saved.get(u) or BIAS_DEFAULT) for u in users}
    return {u: b for u, b in out.items() if b}


def _contradicts(structure: str, call: str) -> bool:
    """Does the overnight call take back a regular pick? The other side does, and so does
    wait/skip. An iron condor already holds both sides, so a sell call never reverses it
    (same rule as fanout_exit_alert)."""
    if call not in _SELL_CALLS:
        return True
    return structure in _STRUCT_CALL and _STRUCT_CALL[structure] != call


def _plain_calls(text: str) -> str:
    for token, word in (("sell_bull_put", "bull put"), ("sell_bear_call", "bear call")):
        text = text.replace(token, word)
    return text


async def overnight_alert_fanout(session: str) -> int:
    """Turn Path B's running decision into in-app alerts, per user.

    Every RQ name with a live decision is checked. A user is told when a sell call first
    qualifies, and again on EVERY confirmed change after that — acknowledged or not — by
    replacing the old alert: `state=exit` when the call is off, a fresh `overnight` one
    when it turned into the other side. It reads the same decision the card shows.

    Who: users whose watchlist row carries the RQ overlay (the others stay with the
    regular sweep), plus anyone already holding an overnight alert. Opt-out via
    notify_overnight.

    Open regular `ready` alerts on these names are this engine's job too, since the sweep
    has let go of the name. Each is judged on its own and turned into an exit that keeps
    its own expiry and legs — for notify_overnight opt-outs as well: they declined
    overnight picks, not warnings on a regular one. The overnight engine must have an
    actual opinion, not just an undecided open, and have confirmed it (`live.confirmed`).

    Any failed read skips the tick rather than acting blind. A failed write stops it there:
    the next tick compares with the stored alerts, so it resumes with the users not served
    yet. Returns alerts placed."""
    ov_rows = await supabase_admin.list_simmer_overnight(session) or []
    now = datetime.now(timezone.utc)
    alert_cfg = simmer_config.overnight_alert()
    max_gap = float(simmer_config.overnight_drift().get("max_gap_sec", 900))
    live_rows: dict[str, dict] = {}
    for r in ov_rows:
        live = (r.get("verdict") or {}).get("live") or {}
        # No decision yet, or the read behind it went stale → nothing to say.
        if live.get("call") and combiner.seconds_since(live.get("read_at"), now) <= max_gap:
            live_rows[str(r.get("symbol") or "").upper()] = r
    if not live_rows:
        return 0
    session_day = str(session)[:10]
    in_syms = f"in.({','.join(sorted(live_rows))})"
    await _finish_marking()

    watch = await supabase_admin.select_many(
        "simmer_watchlist", "user_id,symbol,overrides", {"symbol": in_syms, "active": "eq.true"})
    todays = await supabase_admin.select_many(
        "simmer_alerts", "id,user_id,symbol,score,state,structure,acknowledged,replaces,"
        "path:payload->>path",
        {"state": "in.(overnight,exit)", "symbol": in_syms, "created_at": f"gte.{session_day}",
         "replaced_at": "is.null"},
        order="created_at.desc")
    ready = await supabase_admin.select_many(
        "simmer_alerts", "id,user_id,symbol,expiration,structure,payload",
        {"state": "eq.ready", "symbol": in_syms, "expiration": f"gte.{session_day}",
         "replaced_at": "is.null"})
    if watch is None or todays is None or ready is None:
        log.warning("[overnight] watchlist/alert read failed — skipping fan-out this tick")
        return 0

    # An alert whose replacement is already there is history, even if marking it failed
    # last time: finish the marking and don't look at it again.
    done = {str(a["replaces"]) for a in todays if a.get("replaces")}
    unmarked = [str(a["id"]) for a in [*todays, *ready] if str(a["id"]) in done]
    if unmarked:
        await _mark_replaced({"id": f"in.({','.join(unmarked)})"})
        todays, ready = ([a for a in rows if str(a["id"]) not in done] for rows in (todays, ready))

    Key = tuple[str, str]
    owners: set[Key] = {(str(w["user_id"]), str(w.get("symbol") or "").upper())
                        for w in watch if w.get("user_id") and supabase_admin.has_rq_overlay(w)}
    held: dict[Key, list[dict]] = {}            # today's overnight alerts, newest first
    for al in [a for a in todays if a.get("state") == "overnight" or a.get("path") == "overnight"]:
        held.setdefault((str(al.get("user_id") or ""), str(al.get("symbol") or "").upper()), []).append(al)
    people = {k for k in owners | set(held) if k[0]}
    if not people:
        return 0

    srows = await supabase_admin.select_many(
        "simmer_settings", "user_id,notify_overnight",
        {"user_id": f"in.({','.join(sorted({u for u, _ in people}))})"})
    if srows is None:
        log.warning("[overnight] notify_overnight read failed — skipping fan-out this tick")
        return 0
    opted_out = {str(r["user_id"]) for r in srows
                 if r.get("user_id") and r.get("notify_overnight") is False}
    biases = await market_biases(session_day, {u for u, _ in people})
    if biases is None:          # never hold back alerts (exits included) over a bias read
        log.warning("[overnight] market-bias read failed — alerting the engine's call this tick")
        biases = {}
    now_et = datetime.now(_EASTERN)
    an_by = {str(a.get("symbol") or "").upper(): a
             for a in await supabase_admin.list_simmer_overnight_analysis(session) or []}

    entered = exited = 0
    for al in ready:
        uid, symbol = str(al.get("user_id") or ""), str(al.get("symbol") or "").upper()
        if (uid, symbol) not in owners:
            continue
        live = live_rows[symbol]["verdict"]["live"]
        call, was = str(live["call"]), str(al.get("structure") or "")
        has_view = bool((live.get("side") or {}).get("call")
                        or (((an_by.get(symbol) or {}).get("combiner") or {}).get("final") or {}).get("call"))
        if not (has_view and live.get("confirmed", True) and _contradicts(was, call)):
            continue
        conf = round(float(live.get("confidence") or 0), 2)
        why = _plain_calls(str((live.get("reasons") or [""])[0]))
        reason = (f"Was {_CALL_NAME.get(was, was)}, the overnight engine now says "
                  f"{_CALL_NAME.get(call, call)}" + (f": {why}" if why else ""))
        # No `path`: this is the exit of a regular pick, so it lives by the regular rules
        # (kept past today, cleared by a re-entry) and the overnight alert never replaces it.
        placed = await _place_alert({
                "user_id": uid, "symbol": symbol, "expiration": al.get("expiration"),
                "score": conf, "state": "exit", "structure": call,
                "payload": _json_safe({**(al.get("payload") or {}), "exit": {
                    "from_structure": was, "to_structure": call, "to_decision": call,
                    "reason": reason, "score": conf}})}, [al["id"]])
        if placed is None:
            return entered + exited
        exited += 1 if placed else 0

    for uid, symbol in sorted(people):
        if uid in opted_out:
            continue
        row = live_rows[symbol]
        live = row["verdict"]["live"]
        mine = held.get((uid, symbol)) or []
        shown = None
        if mine:
            shown = {**mine[0], "call": str(mine[0].get("structure") or "")}
        # The user's market bias for today, if they set one (spec §9.2); none → the call.
        holding = shown["call"] if shown and shown.get("state") != "exit" else None
        b = biases.get(uid) or {}
        call, conf, bias_why = combiner.biased_call(live, b.get("label"), now_et, holding,
                                                    b.get("early_close", False))
        action = _overnight_alert_action(call, conf, shown, alert_cfg)
        if action is None:
            continue
        llm = (an_by.get(symbol) or {}).get("llm") or {}
        payload: dict[str, Any] = {
            "path": "overnight",
            "why_moved": llm.get("why_moved"), "one_liner": llm.get("one_liner"),
            "catalyst_type": llm.get("catalyst_type"), "deserved": llm.get("deserved"),
            "sentiment": llm.get("web_social_sentiment"), "sustain": llm.get("sustain"),
            "call": call, "confidence": round(conf, 2), "source": live.get("source"),
            "dir": row.get("dir"), "gap": row.get("gap"),
            "grade": live.get("grade"), "bias": b.get("label"),
            "bias_mode": b.get("mode"), "bias_source": b.get("source"),
        }
        if action == "update":
            await supabase_admin.update_rows(
                "simmer_alerts", {"id": f"eq.{mine[0]['id']}"},
                {"score": round(conf, 2), "payload": _json_safe(payload)})
            continue
        if shown and shown["call"] != call:
            was, is_ = _CALL_NAME.get(shown["call"], shown["call"]), _CALL_NAME.get(call, call)
            why = bias_why or _plain_calls(str((live.get("reasons") or [""])[0]))
            payload["exit" if action == "exit" else "changed"] = {
                "from_structure": shown["call"], "to_structure": call, "to_decision": call,
                "reason": f"Was {was}, now {is_}" + (f": {why}" if why else ""),
                "score": round(conf, 2)}
        placed = await _place_alert({
                "user_id": uid, "symbol": symbol,
                "expiration": row.get("expiration") or session_day,   # NOT NULL column
                "score": round(conf, 2), "state": "exit" if action == "exit" else "overnight",
                "structure": call, "payload": _json_safe(payload)}, [al["id"] for al in mine])
        if placed is None:
            break
        if not placed:
            continue
        if action == "exit":
            exited += 1
        else:
            entered += 1
    if entered or exited:
        log.info("[overnight] alerts: %d new call(s), %d exit(s)", entered, exited)
    return entered + exited


async def _fire_ready(key: str, env: dict, regime: dict | None, threshold: float,
                      db_down: bool = False) -> bool:
    """Alert on the transition into `ready`. It fires once, so a fan-out that could not
    finish stays pending and resumes on the next check while the pick is still ready.
    Returns False when the database failed (or already had, `db_down`)."""
    if update_alert_state(key, env, threshold):
        _unsent_ready[key] = set()
    st = (state.alert_states.get(key) or {}).get("state")
    if st in ("cold", "vetoed"):
        _unsent_ready.pop(key, None)                # the next transition alerts everyone
    if key not in _unsent_ready or st == "cooling" or float(env.get("score") or 0.0) < threshold:
        return not db_down
    if db_down or await fanout_alert(env, regime, _unsent_ready[key]) is None:
        return False
    _unsent_ready.pop(key, None)
    return True


async def process_alerts(results: dict[str, dict], regime: dict | None,
                         db=None, followed: dict[str, dict] | None = None) -> None:
    """`followed`: contracts that are no row's pick any more but still carry an open
    alert (`_follow_open_alerts`). They get the exit check and the erosion chip — never
    a new `ready` alert and never an event."""
    bands = simmer_config.decision_bands()
    threshold = float(bands["ready"])
    watch_threshold = float(bands.get("watch", 50.0))
    drift = simmer_config.readiness_drift()
    exit_band = threshold - float(drift.get("exit_margin", HYSTERESIS_MARGIN))
    await _finish_marking()
    db_down = False          # first failure stops alert writes for this sweep; the next resumes
    for key, env in results.items():
        try:
            # Feature A: a fired pick that LOST ready → replace its alert with an
            # `exit` so the user is told to manage it (acked or not). Runs before
            # the ready path so a same-sweep flip can't both exit and re-fire.
            if drift.get("exit_enabled", True) and not db_down:
                db_down = await fanout_exit_alert(env, exit_band) is None
            # Fire on a genuine transition into "ready". Earnings-window names
            # ARE alerted (per product decision): an earnings "ready" is only ever
            # a consider+go run-up play — a no-go / cold-cache read is capped below
            # the ready band by the engine (held_back), so it can't reach here.
            # The alert + email carry the "close before the print" label so a
            # run-up play is never mistaken for a hold-through (see the earnings
            # banner in simmer_email and the earnings block in the payload).
            db_down = not await _fire_ready(key, env, regime, threshold, db_down)
            # Upstream posting pipeline: publish watch_entered / ready transitions
            # (best-effort, dark until provisioned; same market-hours gating as
            # alerts since process_alerts only runs when open).
            for st in event_transitions(key, env, watch_threshold, threshold):
                # Freeze the envelope into the ledger, then publish only if the
                # row was new (exactly-once); hand-off is non-blocking so the
                # sweep never waits on Supabase/Pub-Sub.
                simmer_ledger.fire(
                    env.get("symbol"), st, env.get("expiration"), env=env, db=db,
                    takeaways={
                        "symbol": str(env.get("symbol") or "").upper(),
                        "expiry": env.get("expiration"),
                        "state": st,
                        "score": env.get("score"),
                        "structure": env.get("structure"),
                        "decision": env.get("decision"),
                        "engine_version": env.get("engine_version"),
                        "settings_fingerprint": env.get("settings_fingerprint"),
                    })
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("alert processing failed for %s", key)
    for key, env in (followed or {}).items():
        if db_down or not drift.get("exit_enabled", True):
            break
        try:
            db_down = await fanout_exit_alert(env, exit_band) is None
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("exit check failed for followed %s", key)
    if db_down:
        log.warning("alerts: database unavailable — stopped, resuming on the next sweep")
        return
    # Feature B: refresh the inline erosion chip on every open alert (not an alert).
    # One call over both sets: it forgets the alerts it did not see in the call.
    try:
        await update_erosion_chips({**(followed or {}), **results})
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("erosion chip update failed")


def _off_hours_catalyst(env: dict) -> bool:
    """True when an off-hours ready/watch name carries a catalyst worth posting.

    An earnings run-up in the window is the ONE catalyst that can reach ready/
    watch off-hours: confirmed material catalysts (8-K, macro) hard-veto the name
    so they never surface here, and news sentiment never *promotes* a score to
    ready. So the earnings block is the honest, engine-set signal — the same
    detector the in-hours path uses, read the other direction
    (docs/simmer_path_a_spec.md "Events to Postiz — the off-hours catalyst exception" §1).

    But `in_window` alone is not enough: a NO-GO read (or a cold cache with no
    analyzer read at all) is `held_back`, capped by the engine at ready−0.01 =
    69.99 — which still clears the WATCH band. Posting that publicly as a catalyst
    would broadcast a name the analyzer explicitly REJECTED (or never judged). So
    require an affirmative `go` read and exclude `held_back`. The engine is the
    only thing that can make this call; the poster never decides it itself."""
    earn = env.get("earnings") or {}
    return bool(earn.get("in_window") and earn.get("go") and not earn.get("held_back"))


async def process_off_hours_catalyst_events(results: dict[str, dict],
                                            regime: dict | None, db=None) -> None:
    """Off-hours counterpart to `process_alerts` — the catalyst exception only.

    Publishes a `ready` / `watch_entered` event with `off_hours_catalyst="true"`
    for a name that is in the ready/watch band AND has a live catalyst, so the
    postiz poster (which skips un-flagged off-hours events) posts it with the
    closed-market disclaimer. Deliberately minimal: NO email, NO `update_alert_state`,
    and it does NOT call `event_transitions` (mutating `state.event_bands` off-hours
    would swallow the next genuine in-hours transition). Band membership is read
    from the score; the per-UTC-day `event_id` collapses re-publishes across
    closed-hours sweeps."""
    bands = simmer_config.decision_bands()
    ready = float(bands["ready"])
    watch = float(bands.get("watch", 50.0))
    for key, env in results.items():
        try:
            if env.get("veto_reasons") or env.get("sector_dispersion_suppressed"):
                continue
            if not _off_hours_catalyst(env):
                continue
            score = float(env.get("score") or 0.0)
            if score >= ready:
                st = "ready"
            elif score >= watch:
                st = "watch_entered"
            else:
                continue
            simmer_ledger.fire(
                env.get("symbol"), st, env.get("expiration"), env=env, db=db,
                extra_attributes={"off_hours_catalyst": "true"},
                takeaways={
                    "symbol": str(env.get("symbol") or "").upper(),
                    "expiry": env.get("expiration"),
                    "state": st,
                    "score": env.get("score"),
                    "structure": env.get("structure"),
                    "decision": env.get("decision"),
                    "engine_version": env.get("engine_version"),
                    "settings_fingerprint": env.get("settings_fingerprint"),
                    "off_hours_catalyst": True,
                })
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("off-hours catalyst processing failed for %s", key)


# ─────────────────────────────────────────────────────────────────────────────
# Daily IV-history job
# ─────────────────────────────────────────────────────────────────────────────
async def _bar_so_far(provider, sym: str, day: str) -> dict | None:
    """Today's daily bar from the stock quote (its open / high / low / last)."""
    try:
        q = await provider.quote(sym) or {}
        o, h, l, c = (_num(q.get(k)) for k in ("open", "high", "low", "last"))
        return {"date": day, "open": o, "high": h, "low": l, "close": c} if o and h and l and c else None
    except asyncio.CancelledError:
        raise
    except Exception as e:                                 # noqa: BLE001
        if simmer_quotes.is_limit_error(e):
            raise
        log.warning("no quote for %s's bar today: %s", sym, e)
        return None


async def record_iv_history(db, results: dict[str, dict], provider=None,
                            watched: Sequence[str] = ()) -> int:
    """Once per day, just before the close (`_is_capture_window`): append one
    `simmer_iv_history` row per symbol — IV Rank is an end-of-day quantity.

    When the sweep's data provider supplies real daily OHLC (`daily_bars`,
    e.g. Yahoo), the row gets genuine open/high/low/close and a real
    Yang-Zhang RV — closing the long-noted history gap. When it does not
    (Tradier: `TradierClient` exposes no history endpoint, `daily_bars`
    returns []), the pre-provider fallback is preserved verbatim: OHL columns
    NULL, `close_px` approximates with the sweep spot, `rv20_yz` NULL, and RV
    falls back to zero-mean close-to-close over the cached closes (the
    engine's `rv_agreement` cross-check simply has one estimator).
    `watched` = every symbol that should get a row: while one is missing the day
    isn't done, and the closing window's next sweep (a minute later) tries again.
    `atm_iv_xern` mirrors `atm_iv` until the earnings-hump removal ships with
    the Phase 3 calendar work."""
    if db is None:
        return 0
    today = datetime.now(_EASTERN).date().isoformat()     # the session's date, not UTC's
    if state.last_iv_history_date == today:
        return 0
    # Outside the window this returns without stamping the guard, so the capture still
    # happens when the session is about to end.
    if not _is_capture_window():
        return 0
    ann = int(simmer_config.vol()["annualization_days"])
    written = 0
    seen: set[str] = set()
    state.iv_written = {k for k in state.iv_written if k[0] == today}
    held = False                       # not everything is in yet: finish on the next pass
    for env in results.values():
        sym = str(env.get("symbol") or "").upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        if (today, sym) in state.iv_written:
            continue
        m = env.get("metrics") or {}
        complete = True
        try:
            bars: list[dict] = []
            if provider is not None:
                try:
                    # 21 trading days for rv20 + slack for holidays.
                    bars = await provider.daily_bars(sym, 30)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if simmer_quotes.is_limit_error(e):
                        held = True
                        continue
                    log.warning("daily_bars failed for %s (%s) — using "
                                "close-to-close fallback: %s",
                                sym, getattr(provider, "provider_name", "?"), e)
                    bars = []
            if bars and str(bars[-1].get("date") or today)[:10] < today:
                # The daily history may not list the session that is still running.
                now_bar = await _bar_so_far(provider, sym, today)
                # Without it, yesterday's bar must not pass for today's: the spot-only row
                # below stands until a later pass this window gets the bar.
                bars = [*bars, now_bar] if now_bar else []
                complete = bool(now_bar)
            if bars:
                last_bar = bars[-1]
                rv_yz = simmer_engine.yang_zhang_rv(bars[-21:], ann)
                closes = [_num(b.get("close")) for b in bars[-21:]]
                closes = [c for c in closes if c]
                rv_cc = simmer_engine.close_to_close_rv(closes, ann) \
                    if len(closes) >= 4 else None
                row = {
                    "rv20_yz": rv_yz,
                    "rv20_cc": rv_cc,
                    "open_px": last_bar.get("open"),
                    "high_px": last_bar.get("high"),
                    "low_px": last_bar.get("low"),
                    "close_px": last_bar.get("close"),
                }
            else:
                prior = await asyncio.to_thread(db.fetch_simmer_iv_history, sym, 21)
                closes = [_num(r.get("close_px")) for r in prior]
                closes = [c for c in closes if c] + [env.get("spot")]
                rv_cc = simmer_engine.close_to_close_rv(closes, ann) \
                    if len(closes) >= 4 else None
                row = {
                    "rv20_yz": None,              # needs OHLC history (gap noted)
                    "rv20_cc": rv_cc,
                    "close_px": env.get("spot"),  # sweep spot ≈ close (gap noted)
                }
            await asyncio.to_thread(db.insert_simmer_iv_history, {
                "session_date": today,
                "symbol": sym,
                "atm_iv": m.get("atm_iv"),
                "atm_iv_xern": m.get("atm_iv"),   # ex-earnings removal: Phase 3
                "skew_25d": m.get("rr25_put_minus_call"),
                **row,
            })
            written += 1
            if complete:
                state.iv_written.add((today, sym))
            else:
                held = True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            held = True
            log.warning("iv-history append failed for %s: %s", sym, e)
    if seen and not held and not {str(s).upper() for s in watched} <= seen:
        # A ticker with no analysis: a few more passes, not one a minute until the close.
        tries = state.iv_tries[1] + 1 if state.iv_tries[0] == today else 1
        state.iv_tries, held = (today, tries), tries < IV_TRIES
    if seen and not held:
        state.last_iv_history_date = today
    return written


# ─────────────────────────────────────────────────────────────────────────────
# Paper-outcome evaluator
# ─────────────────────────────────────────────────────────────────────────────
def _outcome_held(structure: str | None, short_strike: float | None,
                  components_json: str | None, spot: float) -> bool | None:
    """Did the short strike(s) hold at expiry? Keyed on the ENGINE's persisted
    verdict — never on any user's filtered view."""
    legs = None
    try:
        legs = (json.loads(components_json or "{}").get("strikes") or {})
    except (TypeError, ValueError):
        legs = {}
    if structure == "iron_condor" and isinstance(legs.get("put"), dict) \
            and isinstance(legs.get("call"), dict):
        ps = _num(legs["put"].get("short"))
        cs = _num(legs["call"].get("short"))
        if ps is None or cs is None:
            return None
        return spot > ps and spot < cs
    if short_strike is None:
        return None
    if structure == "bear_call":
        return spot < float(short_strike)
    # bull_put (default: the persisted short column is the put short)
    return spot > float(short_strike)


def _outcome_touched(structure: str | None, short_strike: float | None,
                     components_json: str | None, bars: Sequence[dict],
                     entry_ts: Any, expiration: Any) -> bool | None:
    """Was the short strike breached INTRADAY at any point during the tenor
    (entry date → expiration)? Determinable only when the provider supplies
    daily high/low bars covering the whole tenor; anything less returns None
    (recorded, never guessed — the same posture `held` takes on a missing
    settlement read)."""
    if not bars:
        return None
    try:
        exp_d = date.fromisoformat(str(_iso_date(expiration)))
    except (TypeError, ValueError):
        return None
    start_d = None
    if isinstance(entry_ts, datetime):
        start_d = entry_ts.date()
    else:
        s = _iso_date(entry_ts)
        if s:
            try:
                start_d = date.fromisoformat(s)
            except ValueError:
                start_d = None
    if start_d is None or start_d > exp_d:
        return None
    window: list[dict] = []
    max_d: date | None = None
    for b in bars:
        try:
            bd = date.fromisoformat(str(b.get("date"))[:10])
        except (TypeError, ValueError):
            continue
        max_d = bd if (max_d is None or bd > max_d) else max_d
        if start_d <= bd <= exp_d:
            window.append(b)
    if not window or max_d is None or max_d < exp_d:
        return None      # bars don't (yet) cover the tenor — leave NULL
    highs = [h for h in (_num(b.get("high")) for b in window) if h is not None]
    lows = [lo for lo in (_num(b.get("low")) for b in window) if lo is not None]
    if not highs or not lows:
        return None
    if structure == "iron_condor":
        try:
            legs = json.loads(components_json or "{}").get("strikes") or {}
        except (TypeError, ValueError):
            legs = {}
        ps = _num((legs.get("put") or {}).get("short")) \
            if isinstance(legs.get("put"), dict) else None
        cs = _num((legs.get("call") or {}).get("short")) \
            if isinstance(legs.get("call"), dict) else None
        if ps is None or cs is None:
            return None
        return min(lows) <= ps or max(highs) >= cs
    if short_strike is None:
        return None
    if structure == "bear_call":
        return max(highs) >= float(short_strike)
    # bull_put (default: the persisted short column is the put short)
    return min(lows) <= float(short_strike)


async def evaluate_paper_outcomes(tradier, db, as_of: date | None = None) -> int:
    """Expired readiness rows without outcomes → one `simmer_outcomes` row each.

    Settlement spot = previous close via the provider quote (the loop runs
    every ~30 min, so the first post-expiry session grades the expiry-session
    close). `touched` (did the short strike get breached intraday during the
    tenor?) is filled when the provider's `daily_bars` covers the tenor
    (Yahoo); with the Tradier provider `daily_bars` is [] (no history
    endpoint) and `touched` stays NULL exactly as before. Snapshot columns
    (score_at_entry, components, engine_version) freeze the engine's verdict
    at emission time."""
    if db is None:
        return 0
    provider = as_provider(tradier)
    as_of = as_of or date.today()
    pending = await asyncio.to_thread(db.fetch_pending_simmer_outcomes, as_of)
    n = 0
    bars_by_sym: dict[str, list[dict]] = {}
    for row in pending:
        sym = str(row.get("symbol") or "").upper()
        try:
            quote = await provider.quote(sym)
            spot = _prev_close(quote)
            if not spot:
                continue     # no settlement read — retry next run
            held = _outcome_held(row.get("structure"), _num(row.get("short_strike")),
                                 row.get("components"), spot)
            adverse = None
            ks = _num(row.get("short_strike"))
            if held is False and ks:
                adverse = round(abs(spot - ks) / ks * 100.0, 4)
            if sym not in bars_by_sym:
                try:
                    bars_by_sym[sym] = await provider.daily_bars(sym, 60)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if simmer_quotes.is_limit_error(e):
                        log.info("paper outcome %s: held by Tradier's limit — next run", sym)
                        continue
                    log.warning("daily_bars failed for %s — touched stays NULL: %s",
                                sym, e)
                    bars_by_sym[sym] = []
            touched = _outcome_touched(
                row.get("structure"), ks, row.get("components"),
                bars_by_sym[sym], row.get("ts"), row.get("expiration"))
            await asyncio.to_thread(db.insert_simmer_outcome, {
                "readiness_id": int(row["id"]),
                "symbol": sym,
                "expiration": row.get("expiration"),
                "evaluated_at": _now_naive_utc(),
                "spot_at_expiry": spot,
                "short_strike": ks,
                "held": held,
                "touched": touched,
                "max_adverse_pct": adverse,
                "score_at_entry": row.get("score"),
                "components": row.get("components"),
                "engine_version": row.get("engine_version"),
                "settings_fingerprint": row.get("settings_fingerprint"),
            })
            n += 1
            log.info("paper outcome %s@%s: spot=%.2f short=%s held=%s",
                     sym, row.get("expiration"), spot, ks, held)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("paper outcome failed for %s@%s", sym, row.get("expiration"))
    state.last_outcome_run_at = _utc_iso()
    state.last_outcome_run_ts = time.time()
    state.outcomes_recorded += n
    return n


# ─────────────────────────────────────────────────────────────────────────────
# The sweep + loop
# ─────────────────────────────────────────────────────────────────────────────
def _readiness_too_old(env: dict | None, max_age_hours: float) -> bool:
    """True if `env`'s timestamp is older than the freeze age bound. An
    unknown/unparseable timestamp is treated as NOT too old (serve it) — the
    bound targets clearly-dated stale rows, not missing ones.

    Reads `computed_at` OR `ts`: in-memory cache envelopes carry `computed_at`,
    but DuckDB-rehydrated rows (`db.latest_simmer_readiness`) carry only `ts`.
    The DB path is precisely the resurrection case — after a restart the cache
    is empty, so the month-old verdict comes back FROM DUCKDB — so it must be
    age-checked too. Both are `_utc_iso` ('...Z') strings the parse below handles."""
    if not env:
        return False
    ts = env.get("computed_at") or env.get("ts")
    if ts is None:
        return False
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return False
    if not isinstance(ts, datetime):
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds() > max_age_hours * 3600.0


def _frozen_readiness(db, sym: str, exp: str | None) -> dict | None:
    """The last STORED readiness for (sym, exp) — cache first, then DuckDB.
    exp None (auto-pick) → the newest cached entry for the symbol. Returns None
    when nothing is stored (a freshly rolled / newly added name) OR when the
    stored value is STALE beyond `freeze_max_age_hours` — both cases make the
    caller recompute off the last chain rather than serve a weeks-old verdict
    (a pin rolling onto a previously-seen expiry resurrects the old row). Used by
    the market-closed freeze so an existing card never recomputes off dead
    after-hours quotes, but also never shows a month-old one."""
    sym_u = sym.upper()
    max_age = float(simmer_config.cadence().get("freeze_max_age_hours", 96))

    def _fresh(env: dict | None) -> dict | None:
        return None if _readiness_too_old(env, max_age) else env

    if exp:
        env = state.latest_by_key.get(_key(sym, exp))
        if env is not None:
            return _fresh(env)
        if db is not None:
            try:
                return _fresh(db.latest_simmer_readiness(sym_u, exp))
            except Exception:
                return None
        return None
    best = None
    for k, e in state.latest_by_key.items():
        if k.startswith(f"{sym_u}|") and (
                best is None or str(e.get("computed_at")) > str(best.get("computed_at"))):
            best = e
    return _fresh(best)


async def sweep(tradier, db, edgar=None) -> dict[str, dict]:
    """One full pass. Returns the {key: envelope} it computed (tests read it
    directly; production reads state.latest_by_key).

    `tradier` is coerced once, sweep-level, through `as_provider` — a raw
    TradierClient becomes a TradierDataProvider (identical data path), while
    `simmer_loop` hands in whatever `get_simmer_provider` chose from config."""
    provider = as_provider(tradier)
    started = _utc_iso()               # readings made from here on are never pruned below
    # 0. Live EDGAR pass (2 requests max; ticker map cached 24 h) so the
    #    mandatory-invalidation check sees fresh hard-block filings.
    if edgar is not None and db is not None:
        try:
            await sweep_current_filings(edgar, db)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("EDGAR sweep failed (continuing): %s", e)

    # Closed market: nothing is read from the market-data provider (owner, 2026-12-25). The
    # pass still picks up SEC filings and news, and serves every card as it was at the close.
    live = state.market_open
    # Roll any expired pinned expirations forward FIRST, so the union below reads
    # the corrected list and the engine never runs on a dead date.
    try:
        if live:
            await roll_expired_watchlist(provider)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.warning("watchlist roll failed (continuing): %s", e)

    pairs = await watchlist_union()
    # Belt-and-suspenders: drop any pair still pinned to a passed date (e.g. the
    # roll found no listed expirations) — never analyze an expired contract.
    _today = date.today()

    def _still_expired(exp: str | None) -> bool:
        return _expired(exp, _today)
    if live:             # closed: an expired pin keeps its card and news until the open rolls it
        pairs = [(s, e) for s, e in pairs if not _still_expired(e)]
    # Engine-level pause (DB-held `sweep.enabled`): freeze the regular sweep for
    # everyone. RQ tickers are not in `pairs` at all — overnight_loop owns them.
    if not simmer_config.sweep_enabled():
        log.info("sweep paused (engine switch off) — %d pair(s) skipped", len(pairs))
        pairs = []
    symbols = sorted({s for s, _ in pairs})
    state.watched_count = len(symbols)

    if live:
        state.regime = await compute_regime(provider)
    regime = state.regime

    # Tier-1 pass, once per SYMBOL (both expirations of a ticker share it).
    # RQ tickers get this pass too (it is what feeds their news page), but nothing below.
    research_by_sym: dict[str, dict] = {}
    for sym in sorted(set(symbols) | await supabase_admin.rq_symbols_active()):
        try:
            research_by_sym[sym] = await load_research(db, sym, provider, market_data=live)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("tier-1 research failed for %s", sym)
            state.last_error_by_symbol[sym] = f"{type(e).__name__}: {e}"
            research_by_sym[sym] = {"symbol": sym}

    # Cross-sectional peers: each symbol's live IV/RV from the PREVIOUS sweep
    # (see SimmerState.peer_iv_rv). Empty only on the very first sweep of a
    # fresh deploy; converges the sweep after.
    peer_vrp = [v for v in state.peer_iv_rv.values() if _num(v) is not None]

    results: dict[str, dict] = {}
    shown: set[str] = set()      # closed market: the stored readings the cards show
    state.chain_by_key.clear()   # transient per-sweep books for the erosion pass
    gaps = 0
    cut = False                        # stopped at the close: part of the list, nothing to alert on
    for sym, exp in pairs:
        try:
            # Market-closed freeze: everything stays exactly as it was at the
            # close, so no card flickers across the ready band on dead after-hours
            # quotes. A name with nothing stored (added while closed) gets its first
            # reading at the next open. Reopens to live recompute at the next open.
            if not live:
                frozen = _frozen_readiness(db, sym, exp)
                if frozen is not None:
                    fkey = _key(sym, frozen.get("expiration") or exp)
                    if not _still_expired(frozen.get("expiration") or exp):   # shown, never published
                        results[fkey] = frozen
                    state.latest_by_key.setdefault(fkey, frozen)
                    shown.add(fkey)
                    if not exp:
                        state.auto_key.setdefault(sym.upper(), fkey)
                continue
            if not simmer_hours.status()[0]:       # the close came mid-sweep: read nothing more
                log.info("sweep stopped at the close; the rest keep their last reading")
                cut = True
                break
            env = await analyze_symbol(
                provider, db, sym, exp, regime=regime,
                research=research_by_sym.get(sym), peer_vrp=peer_vrp,
                persist=True)
            _ivrv = _num((env.get("metrics") or {}).get("vrp"))
            if _ivrv is not None:
                state.peer_iv_rv[sym.upper()] = _ivrv
            key = _key(sym, env.get("expiration"))
            results[key] = env
            state.latest_by_key[key] = env
            if not exp:
                state.auto_key[sym.upper()] = key
            state.last_error_by_symbol.pop(sym, None)
            await _writeback_flow(db, sym, research_by_sym.get(sym) or {}, env)
        except asyncio.CancelledError:
            raise
        except DataGap as e:
            gaps += 1
            day = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
            if (day, sym) not in _gap_warned:
                if len(_gap_warned) > 5000:
                    _gap_warned.clear()
                _gap_warned.add((day, sym))
                log.warning("simmer sweep skipped %s: %s (provider had no data; retried next sweep)", sym, e)
            state.last_error_by_symbol[sym] = f"DataGap: {e}"
        except Exception as e:
            log.exception("simmer evaluation failed for %s@%s", sym, exp)
            msg = f"{type(e).__name__}: {e}"
            state.last_error_by_symbol[sym] = msg
            state.last_error = f"{sym}: {msg}"
    _all_gaps_check(gaps, len(pairs), state.market_open)

    # Daily IV-history append (first sweep of a session; idempotent per day).
    try:
        await record_iv_history(db, results, provider, symbols)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("iv-history job failed")

    # Sector-dispersion check, then alerts over the (possibly suppressed) set.
    # Alerts fire only during market hours: a closed sweep serves frozen verdicts
    # (plus at most a one-time rolled/added compute off after-hours data), and an
    # alert you can't act on — or one manufactured from stale quotes — is noise.
    # The next open sweep recomputes live and fires any genuine new transition.
    if not cut:
        apply_dispersion(results, regime)
    if cut:
        pass
    elif state.market_open:
        followed = await _follow_open_alerts(provider, db, pairs, results, regime,
                                             research_by_sym, peer_vrp) if live else {}
        await process_alerts(results, regime, db, followed=followed)
    else:
        # Off-hours exception (docs/simmer_path_a_spec.md "Events to Postiz — the off-hours catalyst exception"): the market is
        # closed, so the normal alert/event path is silent — EXCEPT a ready/watch
        # name with a live catalyst (an earnings run-up), which publishes with the
        # `off_hours_catalyst=true` attribute so the postiz poster posts it with a
        # "generated while markets were closed" disclaimer. No email, no alert
        # state change, no event-band mutation — just the flagged topic event.
        await process_off_hours_catalyst_events(results, regime, db)

    # Prune per-key state — without this, latest_by_key / alert_states / the error map
    # grow forever as users add and remove tickers (slow leak flagged in security
    # review), and a contract that is no row's pick any more stays `ready` in
    # `/simmer/ready` (review 2026-12-29: an auto row now moves to the next expiry at
    # every roll). What is KEPT for a watched symbol:
    #   · every key read this pass, and every pinned pair (a pin that merely FAILED
    #     keeps its last card, its error record and its alert state; while closed an
    #     expired pin keeps its card until the open rolls it);
    #   · closed market: the stored reading each card shows (`shown`);
    #   · an AUTO row's own last key (`state.auto_key`), unless that contract has
    #     expired in a live pass — so a pass in which its read failed (provider gap,
    #     error, the close came mid-pass) keeps its card and its alert state, also
    #     when the same symbol is pinned by someone else and that read succeeded. After
    #     a restart nothing is remembered yet: then the newest unexpired key of the
    #     symbol that is no pinned pair's;
    #   · a reading made since this pass began (`first_reading` of a row added meanwhile).
    # Everything else goes — the replaced contract of an auto row, an expired one, and
    # every key of a symbol nobody watches. Alert hysteresis for a re-added pair
    # restarts from cold — the conservative behavior anyway.
    watched_syms = set(symbols)
    pinned_keys = {_key(s, e) for s, e in pairs if e}
    keep = pinned_keys | set(results.keys()) | shown
    auto_syms = {s.upper() for s, e in pairs if not e}
    for sym in [s for s in state.auto_key if s not in auto_syms]:
        state.auto_key.pop(sym, None)
    for sym in auto_syms:
        k = state.auto_key.get(sym)
        if k is None or k not in state.latest_by_key:
            mine = [(str(env.get("computed_at") or ""), key) for key, env in state.latest_by_key.items()
                    if key.startswith(f"{sym}|") and key not in pinned_keys]
            mine = [m for m in mine if not _expired(m[1].split("|", 1)[1], _today)]
            k = max(mine)[1] if mine else None
        if k is not None and not (live and _expired(k.split("|", 1)[1], _today)):
            keep.add(k)
    keep |= {k for k, env in state.latest_by_key.items()
             if str(env.get("computed_at") or "") >= started}
    for m in (state.latest_by_key, state.alert_states, _unsent_ready):
        for k in [k for k in m if "|" in k and k not in keep]:
            m.pop(k, None)
    for s in [s for s in state.last_error_by_symbol if s not in watched_syms]:
        state.last_error_by_symbol.pop(s, None)

    state.last_sweep_at = _utc_iso()
    state.sweep_count += 1
    return results


# ── Contracts that still carry an open alert ───────────────────────────────────
# Review 2026-12-29: the exit check and the erosion chip only look at the contracts
# read in the pass. When an auto row moves to another expiry while the old one is
# still alive (the day the auto-pick rule changed; a nearer expiry newly listed; a
# minimum-days setting above 0), a user who acted on a `ready` alert for the old one
# would get no exit and no erosion chip. So an open alert keeps its contract read —
# for the exit check and the erosion chip only: `persist=False`, never in
# `latest_by_key` (so never a card, never in `/simmer/ready`), never a new `ready`
# alert, never an event. It ends when the alert is replaced by its exit and
# acknowledged away, or the contract expires. The overnight engine's own alerts and
# rows are not touched: it corrects those itself.
FOLLOW_MAX = 40                  # contracts followed per pass at most (provider load)


async def _follow_open_alerts(provider, db, pairs, results: dict[str, dict], regime,
                              research_by_sym: dict, peer_vrp) -> dict[str, dict]:
    symbols = {s for s, _ in pairs}
    if not symbols:
        return {}
    today = date.today()
    rows = await supabase_admin.select_many(
        "simmer_alerts", "symbol,expiration,path:payload->>path",
        {"state": "in.(ready,exit)", "replaced_at": "is.null",
         "expiration": f"gte.{today.isoformat()}"})
    if rows is None:
        if _db_configured():
            log.warning("[follow] open alerts not read — retrying next sweep")
        return {}
    pinned = {(s, e) for s, e in pairs if e}
    want: set[tuple[str, str]] = set()
    for r in rows:
        sym, exp = str(r.get("symbol") or "").upper(), _iso_date(r.get("expiration"))
        if (sym in symbols and exp and not _expired(exp, today) and r.get("path") != "overnight"
                and (sym, exp) not in pinned and _key(sym, exp) not in results):
            want.add((sym, exp))
    todo = sorted(want, key=lambda p: (p[1], p[0]))   # nearest expiry first: those end soonest,
    if len(todo) > FOLLOW_MAX:                        # so the followed set moves on by itself
        log.warning("[follow] %d contracts carry an open alert; following the first %d",
                    len(todo), FOLLOW_MAX)
    out: dict[str, dict] = {}
    for sym, exp in todo[:FOLLOW_MAX]:
        if not simmer_hours.status()[0]:
            break                                     # the close came: read nothing more
        try:
            env = await analyze_symbol(provider, db, sym, exp, regime=regime,
                                       research=research_by_sym.get(sym), peer_vrp=peer_vrp,
                                       persist=False, keep_book=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:                        # tried again on the next sweep
            log.warning("[follow] %s@%s not read: %s: %s", sym, exp, type(e).__name__, e)
            continue
        out[_key(sym, env.get("expiration"))] = env
    return out


# ── First reading for a ticker just added or re-pinned ─────────────────────────
# Owner, 2026-12-29: a ticker added in the session sat on "pending" until the next
# sweep (up to five minutes). It now gets its reading at once.
#
# What keeps this from being a second sweep:
# - it reads ONLY a pair the next sweep would read (`watchlist_union`: active, not
#   owned by the overnight engine), only with the market open and the setup loaded,
#   never while the sweep is switched off, and never before the opening read;
# - it is the on-demand analysis (`persist=False`): nothing is written to the
#   readiness or calibration tables, no alert, no event. The sweep stays the only
#   writer and the only alerter — its next pass reads the pair again as usual;
# - it only FILLS an empty slot (`setdefault`): a reading the sweep made meanwhile wins.
FIRST_READING_WAIT_S = 5.0          # the add/pin request waits this long for it, no longer
FIRST_READING_MAX_S = 45.0          # then it is dropped; the next sweep reads the pair
_first_readings: dict[str, asyncio.Task] = {}


def read_state() -> str:
    """Is a watched pair being read right now, and if not, why — one answer for the
    first reading and for the row's label (`/simmer/status` → `readiness_reads`):
    "closed" (read at the open) · "opening" (read at the opening read, `OPENING_READ`)
    · "setup" (the engine's setup has not loaded) · "paused" (the sweep is switched
    off) · "now"."""
    if state.provider is None or not state.market_open or not simmer_hours.status()[0]:
        return "closed"
    now_et = datetime.now(_EASTERN)
    if (now_et.hour, now_et.minute) < OPENING_READ:
        return "opening"
    if not simmer_config.setup_loaded():
        return "setup"
    if not simmer_config.sweep_enabled():
        return "paused"
    return "now"


async def first_reading(db, symbol: str, expiration: str | None) -> dict | None:
    """Read one newly added / newly pinned pair now. Returns the envelope, or None when
    there is nothing to do (closed, already read, not the sweep's to read)."""
    sym = str(symbol or "").strip().upper()
    exp = _iso_date(expiration) if expiration else None
    if not sym or read_state() != "now":
        return None                # closed / before the opening read / paused: the sweep reads it
    if exp and _key(sym, exp) in state.latest_by_key:
        return None
    if (sym, exp) not in await watchlist_union():
        return None                                   # not a pair the sweep reads
    try:
        if not exp:
            # An auto row: which contract is its pick now? Another key of the symbol
            # (a pin just cleared, a replaced contract) is not its reading.
            pick = choose_expiration(await as_provider(state.provider).expirations(sym), None,
                                     simmer_config.resolved(sym)["gates"])
            if _key(sym, pick) in state.latest_by_key:
                return None
        env = await analyze_symbol(
            state.provider, db, sym, exp, regime=await regime_now(state.provider),
            peer_vrp=[v for v in state.peer_iv_rv.values() if _num(v) is not None],
            persist=False)
    except asyncio.CancelledError:
        raise
    except Exception as e:                            # shown on the row, as the sweep does
        state.last_error_by_symbol[sym] = f"{type(e).__name__}: {e}"
        raise
    key = _key(sym, env.get("expiration"))
    state.latest_by_key.setdefault(key, env)
    if not exp:
        state.auto_key.setdefault(sym, key)           # the sweep's own reading overwrites it
    state.last_error_by_symbol.pop(sym, None)
    return env


def start_first_reading(db, symbol: str, expiration: str | None) -> asyncio.Task | None:
    """Start (or join) the first reading of a pair as a background task. None when the
    market is closed — the cheap check, so a closed-market add starts nothing."""
    if not state.market_open or state.provider is None:
        return None
    sym = str(symbol or "").strip().upper()
    name = f"{sym}|{_iso_date(expiration) if expiration else ''}"
    task = _first_readings.get(name)
    if task is not None and not task.done():
        return task

    async def _run() -> dict | None:
        try:
            return await asyncio.wait_for(first_reading(db, sym, expiration), FIRST_READING_MAX_S)
        except asyncio.TimeoutError:                  # shown on the row, like any failed read
            state.last_error_by_symbol[sym] = (
                f"TimeoutError: the first reading took longer than {FIRST_READING_MAX_S:.0f}s")
            raise

    task = asyncio.create_task(_run(), name=f"edgelane.simmer_first_reading.{name}")
    _first_readings[name] = task

    def _done(t: asyncio.Task) -> None:
        if _first_readings.get(name) is t:
            _first_readings.pop(name, None)
        if t.cancelled():
            return
        e = t.exception()
        if e is not None:
            log.warning("first reading of %s failed (the next sweep reads it): %s: %s",
                        name, type(e).__name__, e)
    task.add_done_callback(_done)
    return task


def _row_to_envelope(row: dict) -> dict:
    """Reconstruct a serviceable envelope from a persisted `simmer_readiness`
    row, for startup rehydration and DB-fallback reads. Not byte-identical to a
    live envelope (the full candidate set isn't persisted), but carries
    everything the UI renders — decision, score, veto reasons, components,
    strikes, credits, POP/EV/alpha — and is marked `rehydrated` so the client
    can show its age instead of implying a fresh sweep."""
    bands = simmer_config.decision_bands()
    score = _num(row.get("score"))
    if row.get("vetoed"):
        decision = "vetoed"
    elif score is None:
        decision = "unknown"
    elif score >= float(bands.get("ready", 70)):
        decision = "ready"
    elif score >= float(bands.get("watch", 50)):
        decision = "watch"
    else:
        decision = "avoid"

    def _j(key):
        v = row.get(key)
        if not v:
            return [] if key == "veto_reasons" else {}
        try:
            return json.loads(v) if isinstance(v, str) else v
        except (ValueError, TypeError):
            return [] if key == "veto_reasons" else {}

    env = {
        "symbol": row.get("symbol"),
        "expiration": _iso_date(row.get("expiration")),
        "computed_at": row.get("ts"),
        "rehydrated": True,
        "market_open": False,   # rehydrated rows are by definition not from this instant

        "decision": decision,
        "score": score,
        "vetoed": bool(row.get("vetoed")),
        "veto_reasons": _j("veto_reasons"),
        "components": _j("components"),
        "regime": row.get("regime"),
        "structure": row.get("structure"),
        "spot": _num(row.get("spot")),
        "strikes": ({"short": _num(row.get("short_strike")),
                     "long": _num(row.get("long_strike")),
                     "width": _num(row.get("width"))}
                    if row.get("short_strike") is not None else None),
        "credit_mid": _num(row.get("credit_mid")),
        "credit_fill": _num(row.get("credit_fill")),
        "max_loss": _num(row.get("max_loss")),
        "pop_breakeven": _num(row.get("pop_breakeven")),
        "expected_value": _num(row.get("expected_value")),
        "alpha": _num(row.get("alpha")),
        "engine_version": row.get("engine_version"),
        "settings_fingerprint": row.get("settings_fingerprint"),
    }
    return env


def rehydrate_readiness(db) -> int:
    """Load the newest persisted readiness per (symbol, expiration) into
    `state.latest_by_key` BEFORE the loop's first sweep. A restart or a
    market-closed idle period must never hide results sitting on disk — a
    signed-in user sees their tickers' last analysis immediately, stamped
    `rehydrated` with its original timestamp. Mirrors evaluator's
    rehydrate_regime precedent."""
    if db is None:
        return 0
    try:
        rows = db.latest_simmer_readiness_all()
    except Exception as e:
        log.warning("readiness rehydrate failed: %s", e)
        return 0
    n = 0
    for row in rows:
        env = _row_to_envelope(row)
        key = _key(env["symbol"], env["expiration"])
        state.latest_by_key.setdefault(key, env)
        n += 1
    if n:
        log.info("rehydrated %d readiness entries from DuckDB", n)
    return n


async def _resolve_sweep_seconds() -> int:
    """Open-market sweep cadence in seconds.

    A UI/CLI-set simmer_settings.sweep_interval (MINUTES, migration 0011) drives
    it — the sweep is ONE global loop, so the MIN across all rows wins (the
    tightest cadence any user asked for) — falling back to the config default
    (simmer_config CADENCE.sweep_seconds) when Supabase is unconfigured or no row
    sets it. Read straight from Supabase (no DuckDB mirror), so a change applies
    on the next sweep and a container restart picks it up on the first cycle."""
    cfg_default = max(30, int(simmer_config.cadence().get("sweep_seconds", 300)))
    rows = await supabase_admin.select_many("simmer_settings", "sweep_interval")
    if not rows:                       # None = Supabase off; [] = no rows
        return cfg_default
    mins = [int(r["sweep_interval"]) for r in rows
            if r.get("sweep_interval") is not None]
    return max(60, min(mins) * 60) if mins else cfg_default


def _seconds_until(now, hh: int, mm: int) -> float:
    """Seconds from `now` (tz-aware) to the next hh:mm, same day or tomorrow."""
    from datetime import timedelta
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target = target + timedelta(days=1)
    return (target - now).total_seconds()


# ── Overnight scheduler: pure timing predicates (unit-tested) ────────────────
# Extracted from overnight_loop so the "when does X fire" logic is testable with a
# faked clock, independent of the live while-loop. Each is a pure function of the
# ET `now` + the per-day flags. See tests/simmer/test_overnight_schedule.py.
def _should_import(now, imported_today: bool) -> bool:
    """07:00 pre-open import, trading days, until the close. Capturing the baseline + RQ
    crowd early (quotes are the prior close pre-open) front-loads everything so the
    board is ready well before the open; the LLM is deferred to 09:25 separately.
    A late start (backend down, comes up after 07:00) still imports. `imported_today`
    is True once the FULL board has landed, so a partial capture keeps retrying."""
    return not imported_today and simmer_hours.before_close(now)


CATALYST_FROM = time_of_day(9, 25)


def _should_catalyst(now, rows_captured: bool, catalyst_done: bool) -> bool:
    """Catalyst LLM pass: runs only from 09:25 (an LLM read before the open is
    pointless — no market reaction yet) through market hours, once AT LEAST ONE
    overnight row has been captured. NOT capped at 10:30: a late start (backend up
    after 09:25, even mid-session) must still analyze directly rather than skip the
    day. run_catalyst is idempotent (skips analyzed names) and attempt-capped, and
    the loop stops calling it once run_catalyst reports the board complete. Trading
    days only (defence-in-depth: it already depends on the import's own gate)."""
    return rows_captured and not catalyst_done and simmer_hours.before_close(now, CATALYST_FROM)


def _new_day_reset_action(today_rows) -> tuple[bool, bool]:
    """Decide the new-day RQ reset from the simmer_overnight read for today, as
    (do_reset, mark_done). `today_rows` is `select_many`'s result:
      * None  → READ ERROR: do nothing, DON'T mark done (re-check next tick). Never
                wipe on an error — `not None` would delete a live board.
      * []    → confirmed empty → genuine first import: reset yesterday's RQ rows + mark done.
      * rows  → a board already exists today (e.g. a mid-day restart): skip the reset,
                mark done so we don't re-check."""
    if today_rows is None:
        return (False, False)
    if not today_rows:
        return (True, True)
    return (False, True)


def _import_window_closed(now) -> bool:
    """After 10:30 ET, accept whatever imported and stop retrying the IMPORT — so a
    mover that never captures (no listed options / a persistently empty chain) can't
    hold the done-flag open and make the loop re-fetch RelativeQs every 60s all day.
    (The catalyst is NOT closed here; it stops on its own 'complete' signal.)"""
    return (now.hour, now.minute) >= (10, 30)


def _combiner_lock(now) -> bool:
    """Past the 10:00 ET decision cutoff → freeze the scored combiner call."""
    return (now.hour, now.minute) >= (10, 0)


def _reactive_lock(now) -> bool:
    """Past the noon ET checkpoint → freeze the SCORED reactive call. Later than the
    combiner cutoff so the reactive overlay gets the morning to react, but still well
    before the close so its grade carries no lookahead."""
    return (now.hour, now.minute) >= (12, 0)


def _captures_due(now, *, open_: bool, readings_done) -> list[str]:
    """Which forward-test readings are due now, market open only: 10:00, and the
    closing one (label "16:00") in the last 5 minutes before the real close, when the
    loop ticks every minute (two or more tries). 09:25 is handled in the catalyst step, not here."""
    if not open_:
        return []
    due = []
    if (now.hour, now.minute) >= (10, 0) and "10:00" not in readings_done:
        due.append("10:00")
    left = simmer_hours.minutes_to_close(now)
    if left is not None and 0 < left <= 5 and "16:00" not in readings_done:
        due.append("16:00")
    return due


OPENING_READ = (9, 33)          # option data counts from here: 3 min for the chains to re-quote (owner)


def _opening_window(now) -> bool:
    """When a name's baseline may be read from live quotes: 09:33–10:30 ET. Later it would
    measure the gap play from the middle of the session."""
    return simmer_hours.before_close(now) and OPENING_READ <= (now.hour, now.minute) < (10, 30)


def _overnight_sleep(now, open_: bool, import_pending: bool = False) -> float:
    """Loop cadence: 60s in the first 30 min and the last 15 (so ticks land in the
    closing window), else 180s while open; pre-07:00 wake near the 07:00 import;
    otherwise 600s, when nothing is read.

    `import_pending` (the full board hasn't landed yet though we're in the
    07:00–close window) forces a brisk 60s retry — so an at-open empty-chain that
    left some movers uncaptured is retried promptly, not stranded behind a 600s
    sleep."""
    if import_pending:
        return 60.0
    hm = (now.hour, now.minute)
    if open_:
        if hm < OPENING_READ:
            return min(60.0, _seconds_until(now, *OPENING_READ))
        mins_since_open = (now.hour - 9) * 60 + (now.minute - 30)
        left = simmer_hours.minutes_to_close(now)
        near_close = left is not None and left <= 15
        return 60.0 if (0 <= mins_since_open < 30 or near_close) else 180.0
    if hm < (7, 0):
        return min(_seconds_until(now, 7, 0), 600.0)
    if hm < (9, 30) and simmer_hours.before_close(now):
        # pre-market: re-fetch the RQ board every ~5 min, and be awake for the opening read
        return min(300.0, _seconds_until(now, *OPENING_READ))
    return 600.0


async def _trade_pass(provider, today: str, tz, open_: bool) -> None:
    """The paper pass, then the live one. Each reads the clock itself: the analysis before it
    can take a minute, and the entry cut-offs (15:30 same-day, 15:55) go by the real time."""
    try:
        with simmer_quotes.reads(provider, priority="trade"):
            await simmer_paper.run(provider, today, datetime.now(tz), open_)
    except Exception:
        log.exception("paper account pass failed")
    # Live account (spec §10): the same credit spreads, for real, on a tested account.
    try:
        with simmer_quotes.reads(provider, priority="trade"):
            await simmer_live.run(provider, today, datetime.now(tz), open_)
    except Exception:
        log.exception("live account pass failed")


async def overnight_loop(provider, tz_name: str) -> None:
    """Dedicated overnight scheduler (docs/simmer_path_b_spec.md §C).

    Wakes near **07:00 ET** for the RelativeQs import + frozen baseline + RQ crowd
    (quotes are the prior close pre-open); the LLM catalyst is deferred to 09:25.
    Once open it refreshes the premium verdicts every ~3 min (tighter, ~1 min, for
    the first 30 min) until close. The day's first import also clears yesterday's RQ
    list (analysis preserved). Best-effort; only cancellation propagates."""
    # The paper and live passes come after the analysis in each tick, so its reads never
    # queue for the call budget.
    with simmer_quotes.reads(provider, priority="confirm"):
        await _overnight_ticks(provider, tz_name)


async def _overnight_ticks(provider, tz_name: str) -> None:
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(tz_name) if tz_name else ZoneInfo("America/New_York")
    imported_date: str | None = None     # full board captured for this session
    captured_date: str | None = None     # ≥1 overnight row landed for this session
    catalyst_date: str | None = None     # catalyst pass done for this session
    reset_date: str | None = None        # new-day RQ reset done for this session
    premarket_refresh_at: float = 0.0    # monotonic deadline for the next pre-open RQ re-fetch
    readings_done: set[str] = set()      # reading labels captured today (reset per day)
    readings_day: str | None = None
    while True:
        try:
            if not simmer_config.setup_loaded():
                await asyncio.sleep(30.0)
                continue
            await simmer_hours.load(getattr(provider, "_tradier", None))
            now = datetime.now(tz)
            today = now.date().isoformat()
            if readings_day != today:        # new session → reset the per-day reading flags
                readings_done = set(); readings_day = today
            # Restart-safe freeze: if the market is already OPEN and today's snapshot rows
            # exist, the pre-open import window has passed — freeze the roster (set the
            # flag so neither _should_import nor the pre-market refresh re-runs run_import,
            # and prune never fires against RQ's now-live API). A genuine late start with
            # NO rows yet falls through and still imports once to seed the snapshot.
            if imported_date != today:
                if simmer_hours.status(now)[0]:
                    try:
                        if await supabase_admin.list_simmer_overnight(today):
                            imported_date = today
                            log.info("overnight restart-freeze: today's roster exists and "
                                     "market is open — holding the snapshot, no re-import/prune")
                    except Exception:
                        log.exception("overnight restart-freeze probe failed")
            # 07:00 import. fetch_movers already retries until it has the COMPLETE
            # RelativeQs board, so a short board is never silently accepted. Mark the
            # session done only when every mover's baseline has landed (rows >=
            # movers) — a partial capture (an at-open empty Tradier chain on some
            # names) leaves the flag unset so a later tick retries just the stragglers
            # (import_pending → 60s). Idempotent: already-captured names are skipped.
            if _should_import(now, imported_date == today):
                # New-day reset, BEFORE the day's first import: clear yesterday's RQ
                # watchlist rows + overlays (analysis is preserved), then import today's
                # board. Gated on "no overnight rows exist for today yet" so a mid-day
                # RESTART (today's rows already present) never re-deletes a live board.
                if reset_date != today:
                    try:
                        today_rows = await supabase_admin.list_simmer_overnight(today)
                        do_reset, mark_done = _new_day_reset_action(today_rows)
                        if do_reset:
                            # Paper account keeps 90 days of trades; older ones fold into
                            # the balance as they go (one statement, nothing is lost). On
                            # its own, so a failure below can't skip it.
                            try:
                                await simmer_paper.roll_off()
                            except Exception:
                                log.exception("paper roll-off failed")
                            rres = await overnight.reset_rq_end_of_day()
                            log.info("overnight new-day RQ reset: %s", rres)
                            # Clear every user's PRIOR-day overnight alerts so they don't
                            # linger / bloat the table — the new day re-fires its own. The
                            # created_at < today bound is defence-in-depth: today's gate
                            # already guarantees no rows yet, but this makes it impossible
                            # to ever delete a live alert created today.
                            # Overnight exits go too; a regular sweep exit stays.
                            for old in ({"state": "eq.overnight"},
                                        {"state": "eq.exit", "payload->>path": "eq.overnight"}):
                                await supabase_admin.delete_rows(
                                    "simmer_alerts", {**old, "created_at": f"lt.{today}"})
                        elif today_rows is None:
                            log.warning("overnight new-day reset: today-row read failed, skipping")
                        if mark_done:
                            reset_date = today
                    except Exception:
                        log.exception("overnight new-day RQ reset failed")
                try:
                    res = await overnight.run_import(provider)
                    log.info("overnight import: %s", res)
                    movers = res.get("movers", 0)
                    # Any row landing this pass is enough to start the catalyst; the
                    # full board gates only the import retry.
                    if res.get("rows", 0) > 0:
                        captured_date = today
                    # Snapshot complete once every mover has a ROW — captured OR pending.
                    # A pending row (empty pre-open weekly chain) used to NOT count, so the
                    # flag never set and _should_import kept firing past 9:30, re-pruning
                    # the roster against RQ's live API (which sheds the pre-market names its
                    # dashboard still shows). Counting pending freezes the roster at the open;
                    # the pending→captured upgrade then runs in refresh_analysis post-open.
                    if movers > 0 and res.get("placed", 0) >= movers:
                        imported_date = today
                        premarket_refresh_at = time.monotonic() + 300.0   # first refresh in 5 min
                except Exception:
                    log.exception("overnight import failed")
            # Pre-open the RQ board keeps moving — gaps change, names drop on/off — so
            # re-fetch every ~5 min from 07:00 until the open, keeping the list + gaps
            # current (run_import adds new movers and refreshes gap/dir/crowd on captured
            # ones; the frozen baseline is untouched). After the open the overnight refresh
            # reads the live market directly, so this stops. Supersedes the old 09:20 pass.
            if (imported_date == today and simmer_hours.before_close(now)
                    and (now.hour, now.minute) < (9, 30)
                    and time.monotonic() >= premarket_refresh_at):
                try:
                    res = await overnight.run_import(provider)
                    log.info("overnight pre-market refresh: %s", res)
                    if res.get("rows", 0) > 0:
                        captured_date = today
                except Exception:
                    log.exception("overnight pre-market refresh failed")
                premarket_refresh_at = time.monotonic() + 300.0   # next refresh in ~5 min
            # Restart-safe: run_import's later passes return rows=0 (nothing new to
            # import), so after a mid-morning restart the in-memory capture flag would
            # stay unset and strand the catalyst. While still in the catalyst window
            # and nothing is confirmed captured yet, probe the DB once.
            if (captured_date != today and catalyst_date != today
                    and simmer_hours.before_close(now, CATALYST_FROM)):
                try:
                    if await supabase_admin.list_simmer_overnight(today):
                        captured_date = today
                except Exception:
                    log.exception("overnight capture-state probe failed")
            # Catalyst analyzer: once ≥1 row has landed, until 10:30. Gated by
            # overnight_llm.enabled inside run_catalyst; never affects the verdict.
            # An LLM pass may take minutes: none starts so late that it could hold up the exits
            # and the closing reading.
            left = simmer_hours.minutes_to_close(now)
            llm_ok = left is not None and left > LLM_STOP_MIN
            if llm_ok and _should_catalyst(now, captured_date == today, catalyst_date == today):
                try:
                    cres = await catalyst.run_catalyst(today)
                    if cres.get("enabled"):
                        log.info("overnight catalyst: %s", cres)
                        if "09:25" not in readings_done:
                            await catalyst.capture_reading(provider, "09:25", today)
                            readings_done.add("09:25")
                        # Stop for the day once every name is analyzed or attempt-capped.
                        if cres.get("complete"):
                            catalyst_date = today
                except Exception:
                    log.exception("overnight catalyst failed")
            # Close the IMPORT retry window past 10:30 (accept whatever landed) so a
            # mover that never captures can't make the loop re-fetch RelativeQs all day.
            # The catalyst is NOT closed here — it stops on its own `complete` signal.
            if _import_window_closed(now):
                imported_date = today
            open_, _ = simmer_hours.status()
            if open_:
                # Market direction readings (Matrix label changes, RQ breadth every 5 min)
                # — recorded, and settled for users whose market bias is on Auto.
                try:
                    await direction.tick(today)
                except Exception:
                    log.exception("market direction readings failed")
                try:
                    # The first live batch (09:33 on) is the baseline; nothing is decided for a name until it has one.
                    # It decides when an open position is closed, so it is as urgent as the close.
                    with simmer_quotes.reads(provider, priority="trade"):
                        n = await overnight.refresh_analysis(
                            provider, capture_live=_opening_window(datetime.now(tz)))
                    if n:
                        log.info("overnight refresh updated %d row(s)", n)
                except Exception:
                    log.exception("overnight refresh failed")
                # Re-combine the (frozen 09:25) catalyst read against the LIVE premium
                # verdict — pure math, NO new LLM call. The combiner FREEZES past the
                # 10:00 cutoff so the scored call isn't late-session lookahead.
                try:
                    if simmer_config.overnight_llm().get("enabled"):
                        await catalyst.refresh_combiner(today, lock=_combiner_lock(now),
                                                        reactive_lock=_reactive_lock(now))
                        # Phase B: re-call the LLM on a genuine intraday reversal against
                        # the 09:25 read (no-op unless overnight_llm.recall_enabled).
                        left = simmer_hours.minutes_to_close()
                        if left is not None and left > LLM_STOP_MIN:
                            await catalyst.run_recall(today)
                except Exception:
                    log.exception("overnight combiner refresh / recall failed")
                # Alert on a new ≥70 call and on every confirmed change after it. On its own,
                # NOT behind the LLM switch: the overnight engine owns these names either
                # way, so switching the analyzer off must not leave them without warnings.
                try:
                    await overnight_alert_fanout(today)
                except Exception:
                    log.exception("overnight alerts failed")
            # Paper account: trade the same calls the alerts just reported, and buy every
            # position back in the last 5 minutes (one tick a minute, so a close that failed is
            # tried again). Nothing after the close: there are no prices to trade on.
            if open_:
                await _trade_pass(provider, today, tz, open_)
            # Forward-test readings (read-only), gated on the analyzer being enabled so
            # nothing is written / no quote reads on days it's off. Which labels are due
            # is pure timing (see _captures_due); capture_reading is idempotent per label.
            if simmer_config.overnight_llm().get("enabled"):
                # by the clock now, not the tick's start: the passes above can take minutes
                for label in _captures_due(datetime.now(tz), open_=simmer_hours.status()[0],
                                           readings_done=readings_done):
                    try:
                        await catalyst.capture_reading(provider, label, today)
                        readings_done.add(label)
                    except Exception:
                        log.exception("overnight reading %s failed", label)
            # NOTE: no reset at the close. After the close the RQ items STAY on the list
            # (market closed → refresh_analysis / catalyst don't run, so nothing is
            # analyzed), and the day's first import next morning clears them (above).
            await asyncio.sleep(_overnight_sleep(
                now, open_, import_pending=_should_import(now, imported_date == today)))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("overnight loop error — retrying in 30s")
            await asyncio.sleep(30.0)


def _open_sleep(interval: float, now: datetime | None = None) -> float:
    """Until the next sweep while the market is open. One always lands in the closing window
    (the day's IV row; every minute until it is written), none starts in the last
    LAST_SWEEP_MIN minutes, and the loop is awake at the close to stop."""
    left = simmer_hours.minutes_to_close(now)
    if left is None or left <= 0:
        return 1.0
    if left > CAPTURE_MIN:
        return min(interval, (left - CAPTURE_MIN) * 60.0 + 1.0)
    done = state.last_iv_history_date == datetime.now(_EASTERN).date().isoformat()
    wait = interval if done else min(interval, 60.0)
    return wait if left - wait / 60.0 > LAST_SWEEP_MIN else left * 60.0 + 1.0


async def simmer_loop(tradier_client, db, settings) -> None:
    """Started by main.py lifespan as `edgelane.simmer_loop`, alongside
    poll_task and eval_task. Hours come from Tradier's calendar (simmer_hours);
    honours the same poll-when-closed policy the poller resolves upstream."""
    state.is_running = True
    try:
        await asyncio.to_thread(rehydrate_readiness, db)
    except Exception as e:
        log.warning("rehydrate skipped: %s", e)
    # The sweep's market-data source is a config switch (SIMMER_DATA_PROVIDER):
    # "tradier" (default, real-time) or "yahoo" (delayed option quotes; keeps the
    # sweep off Tradier's request budget). Constructed
    # ONCE here, sweep-level, so per-provider caches/sessions persist.
    #
    # ⚠️ `settings` here is main.py's `_settings_view()` SimpleNamespace — the
    # poller's duck-typed COPY, which does NOT carry simmer_data_provider (a
    # getattr default would silently pin the provider to tradier forever, which
    # is exactly what happened in live testing). Read the real Settings for
    # provider selection; keep the passed-in view for the poll-cadence fields
    # it does carry.
    from .config import get_settings as _real_settings
    provider = get_simmer_provider(_real_settings(), tradier_client)
    # Publish for the routes: /simmer/analyze must run on the SAME provider as
    # the sweep, or on-demand and scheduled results diverge.
    state.provider = provider
    # Path B, paper and live never decide or price on delayed data, whatever the switch says.
    trade_feed = trading_provider(provider, tradier_client)
    log.info("simmer data provider: %s", provider.provider_name)
    tz_name = getattr(settings, "market_hours_tz", "America/New_York")
    poll_when_closed = bool(getattr(settings, "should_poll_when_closed",
                                    getattr(settings, "force_poll_when_closed", False)))
    # Open-market cadence: UI/CLI-set sweep_interval (minutes) overrides the
    # config default. Re-read each cycle below — a restart applies it on the
    # first pass, and a later change applies on the next sweep, no restart.
    interval = await _resolve_sweep_seconds()
    # Off-hours the sweep is a slow pass over SEC filings and news only: it reads no
    # market data (see `sweep`), and every card stays as it was at the close.
    closed_interval = max(300, int(simmer_config.cadence().get(
        "closed_sweep_seconds", 3600)))
    edgar = None
    try:
        from .simmer_catalysts import EdgarClient
        edgar = EdgarClient()
    except Exception as e:
        log.warning("EDGAR client unavailable: %s", e)
    log.info("simmer loop started — interval=%ss tz=%s closed_policy=%s",
             interval, tz_name, "sweep-anytime" if poll_when_closed else "skip-off-hours")
    # Overnight movers: a dedicated child scheduler (docs/simmer_path_b_spec.md §C → "Overnight
    # movers") so the 09:25 import + frozen baseline land on time regardless of
    # the sweep cadence. Gated by the master switch; cancelled with the loop.
    ovn_task = live_task = None
    if bool(getattr(settings, "relativeqs_overnight_enabled", True)):
        ovn_task = asyncio.create_task(overnight_loop(trade_feed, tz_name),
                                       name="edgelane.simmer_overnight")
    # Live account exits/fills (spec §10) run even with the overnight feature off: an open
    # live position must always be closed.
    live_task = asyncio.create_task(simmer_live.live_loop(trade_feed, tz_name), name="edgelane.simmer_live")
    try:
        while True:
            try:
                # Fail closed: until the DB-held setup (tickers + engine settings)
                # has loaded at least once, score nothing — the code defaults
                # differ from production (dte_min 7 vs 0), so sweeping on them
                # would publish wrong verdicts. Retry on the next tick.
                if not simmer_config.setup_loaded():
                    log.warning("simmer setup not loaded yet — skipping sweep")
                    await asyncio.sleep(10.0)
                    continue
                await simmer_hours.load(tradier_client)
                open_, reason = simmer_hours.status()
                state.market_open = open_
                state.market_reason = reason
                now_et = datetime.now(_EASTERN)
                if open_ and (now_et.hour, now_et.minute) < OPENING_READ:
                    await asyncio.sleep(_seconds_until(now_et, *OPENING_READ))   # chains re-quote first
                await sweep(provider, db, edgar=edgar)
                now = time.time()
                # Grading reads quotes and price history: only in the session.
                if state.market_open and (state.last_outcome_run_ts is None
                        or now - state.last_outcome_run_ts >= OUTCOME_INTERVAL_SEC):
                    try:
                        n = await evaluate_paper_outcomes(provider, db)
                        if n:
                            log.info("recorded %d paper outcomes", n)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        log.exception("paper-outcome sweep failed")
                        state.last_outcome_run_ts = time.time()
                # Re-resolve each cycle so a UI/CLI sweep_interval change lands
                # on the next sweep without a restart (falls back to config).
                interval = await _resolve_sweep_seconds()
                if state.market_open:
                    await asyncio.sleep(_open_sleep(float(interval)))
                else:
                    # Closed: sleep EXACTLY until the next open (capped at the
                    # closed cadence, so filings are still picked up over a long
                    # weekend). One timed sleep, no polling, so the first live sweep
                    # fires at the open + the wait above, not up to a full
                    # closed_interval late.
                    wait = min(float(closed_interval), simmer_hours.seconds_until_open() + 1.0)
                    await asyncio.sleep(max(1.0, wait))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("simmer_loop outer error — sleeping 10s then retrying")
                state.last_error = f"{type(e).__name__}: {e}"
                await asyncio.sleep(10)
    finally:
        state.is_running = False
        for task in (ovn_task, live_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        if edgar is not None:
            try:
                await edgar.close()
            except Exception:
                pass
        if hasattr(provider, "close"):
            try:
                await provider.close()
            except Exception:
                pass
        log.info("simmer loop stopped")
