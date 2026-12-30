"""Simmer market-data provider abstraction — Tradier (default) or Yahoo.

WHY THIS EXISTS. Matrix (the poller) and Torque already lean on Tradier's
120 req/min market-data budget. Simmer's 5-minute union-of-watchlists sweep
adds a quote + expirations + chain call per watched symbol, so at a realistic
watchlist size the sweep starts competing with the order path for quota. This
module makes the sweep's data source a config switch (`SIMMER_DATA_PROVIDER`)
so the watcher can be pointed at an alternative provider while Tradier stays
fully supported — and remains the default, so existing deployments change
nothing.

DESIGN — a deliberate hybrid, not a full abstraction:
  * `SimmerDataProvider` is a small Protocol covering exactly the four calls
    the watcher makes (`chain`, `quote`, `expirations`, `daily_bars`) plus a
    `provider_name` and a data_quality note channel. It is NOT a general
    brokerage abstraction — orders, streaming, and the poller stay on their
    existing clients.
  * `TradierDataProvider` is the shared real-time reader (production since
    2026-12-22): chains with a quote time per contract, `live_chain`/`live_quote`
    for in-session decisions and prices, 1-min/5-min/daily bars, one short cache for
    every consumer. The overnight engine, paper and live trading ALWAYS use it,
    whatever this switch says: Yahoo's option quotes are ~15 minutes delayed and carry
    no quote time.
  * `YahooDataProvider` speaks Yahoo Finance's public query endpoints
    (v7 options, v8 chart). Yahoo's chain carries per-contract IV and open
    interest but no greeks, so greeks are computed ANALYTICALLY from Yahoo's
    IV with the Black-Scholes helpers below (which reuse `simmer_engine`'s
    parity-locked pricing internals — no duplicated math). Its v8 chart gives
    real daily OHLC, which closes two long-noted gaps: Yang-Zhang RV gets real
    high/low instead of the close-to-close fallback, and the paper-outcome
    evaluator can fill `touched`.

⚠️ YAHOO ToS NOTE (same posture as the Nasdaq earnings cross-check in
`simmer_calendar.py`): query{1,2}.finance.yahoo.com is an UNDOCUMENTED
internal endpoint — it powers Yahoo's own pages, has no SLA, no published
terms permitting programmatic use, sometimes demands a cookie+crumb
handshake, and 429s under load. Fine for a personal deployment; MUST be
revisited before Simmer is sold commercially. This is one reason the default
provider stays `tradier`. By construction every Yahoo failure degrades soft:
a structured `ProviderError` that the watcher's per-symbol error swallowing
turns into a skipped symbol and a data_quality note — never a crashed loop,
and (following the EDGAR discipline in `simmer_catalysts`) never a retry
storm on 429.

Data-quality guards on the Yahoo chain (mandatory — Yahoo per-contract IV is
occasionally stale/absurd on illiquid strikes): IV outside [0.01, 5.0] is
rejected (contract keeps its quotes, iv/greeks read 0.0 — the same "missing
greeks" convention as an empty Tradier greeks block), contracts quoted
bid=ask=0 are dropped, and a data_quality note is stamped when >20% of a
chain is rejected. The engine's chain-sanity gate handles the rest.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

import httpx

from . import simmer_config as scfg
from . import simmer_quotes
from .tradier_contract import _normalize_tradier_contract
from .simmer_engine import bs_call, bs_delta, bs_put, bs_vega, d1_d2, norm_cdf, norm_pdf

log = logging.getLogger("edgelane.simmer.provider")
_ET = ZoneInfo("America/New_York")

# ── Global Yahoo request pacing ─────────────────────────────────────────────
# Yahoo 429s under bursty load. The sweep walks every watched name back-to-back
# (quote + expirations + chain each), and the overnight-movers loop runs
# alongside it — at boot the two together hammered Yahoo and every chain came
# back empty. Pace ALL Yahoo requests process-wide through one lock so they go
# out at a steady rate (default ~2/s) instead of in bursts. Tunable via
# SIMMER_YAHOO_MIN_INTERVAL_MS (0 disables). Shared across every YahooDataProvider
# instance + the sweep + the overnight loop, since they run in one process.
_YAHOO_MIN_INTERVAL = max(
    0.0, float(os.environ.get("SIMMER_YAHOO_MIN_INTERVAL_MS", "500")) / 1000.0)
_yahoo_pace_lock = asyncio.Lock()
_yahoo_last_req = 0.0


async def _yahoo_pace() -> None:
    """Block until at least _YAHOO_MIN_INTERVAL has passed since the last Yahoo
    request, so concurrent callers can't burst past the rate limit."""
    if _YAHOO_MIN_INTERVAL <= 0:
        return
    global _yahoo_last_req
    async with _yahoo_pace_lock:
        wait = _YAHOO_MIN_INTERVAL - (time.monotonic() - _yahoo_last_req)
        if wait > 0:
            await asyncio.sleep(wait)
        _yahoo_last_req = time.monotonic()

# IV sanity bounds for Yahoo's per-contract impliedVolatility (annualized).
IV_MIN, IV_MAX = 0.01, 5.0
# Stamp a data_quality note when more than this share of a chain is rejected.
CHAIN_REJECT_NOTE_SHARE = 0.20
# Cap on the note channel so a long-running provider can't grow it unbounded.
_MAX_NOTES = 20


class ProviderError(RuntimeError):
    """Any provider failure, surfaced as a clean message. The watcher's
    per-symbol error swallowing turns this into a skipped symbol."""


class ProviderRateLimitError(ProviderError):
    """429 — throttled. Never retried here (retrying a throttle is what turns
    it into a block; see the EDGAR client's discipline)."""


# ─────────────────────────────────────────────────────────────────────────────
# Analytic Black-Scholes greeks (from a known IV)
# ─────────────────────────────────────────────────────────────────────────────
# Conventions match what the Tradier/ORATS chain feeds the engine, so a
# provider-computed contract is indistinguishable downstream:
#   delta  signed (puts negative)
#   gamma  ∂delta/∂S (always ≥ 0)
#   theta  PER CALENDAR DAY (annual/365, negative for long options)
#   vega   per 1 VOL POINT (1% IV move), i.e. simmer_engine.bs_vega / 100
# Pricing internals (d1_d2/norm_cdf/norm_pdf, bs_put/bs_call for the tests'
# finite-difference cross-check) are reused from simmer_engine — never
# duplicated.

def bs_gamma(spot: float, strike: float, sigma: float, t: float,
             r: float = 0.0, q: float = 0.0) -> float:
    if spot <= 0 or strike <= 0 or sigma <= 0 or t <= 0:
        return 0.0
    d1, _ = d1_d2(spot, strike, sigma, t, r, q)
    return math.exp(-q * t) * norm_pdf(d1) / (spot * sigma * math.sqrt(t))


def bs_theta_annual(spot: float, strike: float, sigma: float, t: float,
                    side: str, r: float = 0.0, q: float = 0.0) -> float:
    """∂price/∂(calendar time) per YEAR (negative for long options)."""
    if spot <= 0 or strike <= 0 or sigma <= 0 or t <= 0:
        return 0.0
    d1, d2 = d1_d2(spot, strike, sigma, t, r, q)
    decay = -spot * math.exp(-q * t) * norm_pdf(d1) * sigma / (2.0 * math.sqrt(t))
    if side == "call":
        return decay - r * strike * math.exp(-r * t) * norm_cdf(d2) \
            + q * spot * math.exp(-q * t) * norm_cdf(d1)
    return decay + r * strike * math.exp(-r * t) * norm_cdf(-d2) \
        - q * spot * math.exp(-q * t) * norm_cdf(-d1)


def analytic_greeks(spot: float, strike: float, sigma: float, t: float,
                    side: str, r: float = 0.0, q: float = 0.0) -> dict[str, float]:
    """delta/gamma/theta/vega in chain conventions (see block comment above).
    Degenerate inputs (t≤0, σ≤0) return zeros rather than garbage."""
    if spot <= 0 or strike <= 0 or sigma <= 0 or t <= 0:
        return {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    return {
        "delta": bs_delta(spot, strike, sigma, t, side, r, q),
        "gamma": bs_gamma(spot, strike, sigma, t, r, q),
        "theta": bs_theta_annual(spot, strike, sigma, t, side, r, q) / 365.0,
        "vega": bs_vega(spot, strike, sigma, t, r, q) / 100.0,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Protocol
# ─────────────────────────────────────────────────────────────────────────────
@runtime_checkable
class SimmerDataProvider(Protocol):
    """The exact market-data surface the Simmer watcher consumes.

    `chain` returns NORMALIZED contract dicts — the same shape
    `tradier_contract._normalize_tradier_contract` produces (symbol/strike/side/
    expiration/delta/gamma/theta/vega/iv/open_interest/volume/bid/ask/last/
    last_volume/trade_date/bid_size/ask_size) — so the engine never knows
    which provider fed it. `quote` returns a dict readable by the watcher's
    `_first_price` (keys last/close/prevclose, plus bid/ask where available).
    `daily_bars` returns [{date, open, high, low, close}] oldest→newest, or []
    where the provider has no history endpoint (with a data_quality note)."""

    provider_name: str

    async def chain(self, symbol: str, expiration: str) -> list[dict]: ...
    async def quote(self, symbol: str) -> dict: ...
    async def expirations(self, symbol: str) -> list[str]: ...
    async def daily_bars(self, symbol: str, days: int) -> list[dict]: ...
    async def intraday_ohlc(self, symbol: str) -> list[dict]: ...
    def take_data_quality_notes(self) -> list[str]: ...


class _NotesMixin:
    """Shared data_quality note channel: providers append, consumers drain."""

    def __init__(self) -> None:
        self._notes: list[str] = []

    def _note(self, note: str) -> None:
        if note not in self._notes and len(self._notes) < _MAX_NOTES:
            self._notes.append(note)

    def take_data_quality_notes(self) -> list[str]:
        notes, self._notes = self._notes, []
        return notes


# ─────────────────────────────────────────────────────────────────────────────
# Tradier
# ─────────────────────────────────────────────────────────────────────────────
def session_open_ts(now: datetime | None = None) -> float:
    """Today's 09:30 ET as epoch seconds (half days open at 09:30 too)."""
    et = (now or datetime.now(timezone.utc)).astimezone(_ET)
    return et.replace(hour=9, minute=30, second=0, microsecond=0).timestamp()


def _ms_ts(v: Any) -> float | None:
    """Tradier's epoch-millisecond stamps → seconds; 0/missing → None."""
    try:
        return float(v) / 1000.0 if v and float(v) > 0 else None
    except (TypeError, ValueError):
        return None


def option_quote_ts(o: dict) -> float | None:
    """When this contract's bid/ask was quoted: the OLDER of the two sides, because a mid
    is only as current as its older side. A contract with no bid is dated by its ask."""
    bid, ask = _ms_ts(o.get("bid_date")), _ms_ts(o.get("ask_date"))
    try:
        no_bid = not float(o.get("bid") or 0)
    except (TypeError, ValueError):
        no_bid = True
    if no_bid:
        return ask
    return min(bid, ask) if bid and ask else None


class TradierDataProvider(_NotesMixin):
    """THE shared real-time market-data reader for Simmer: the readiness sweep, the
    overnight engine (Path B), the paper account and live exits all read through one
    instance, so one ticker's chain is fetched once and everyone sees the same quotes.

    Every contract carries `quote_at` (epoch seconds; see option_quote_ts).
      chain() / quote()            whatever Tradier has now — before the open that is last
                                   night's or a pre-market quote. Analysis only.
      live_chain() / live_quote()  only what was quoted / traded since today's 09:30 ET.
                                   Empty before the open. Every in-session decision and
                                   every trade price uses these."""

    provider_name = "tradier"
    CHAIN_TTL, QUOTE_TTL, EXP_TTL, BARS_TTL = 10.0, 5.0, 600.0, 30.0

    def __init__(self, tradier_client: Any, earnings: Any = None) -> None:
        super().__init__()
        self._tradier = tradier_client
        self._earnings = earnings              # next_earnings source (Tradier has none)
        self._cache: dict[tuple, tuple[float, Any]] = {}
        self._locks: dict[tuple, asyncio.Lock] = {}

    @property
    def has_bars(self) -> bool:
        return hasattr(self._tradier, "_get")

    async def _shared(self, key: tuple, ttl: float, fetch) -> Any:
        """One fetch per key per `ttl`, shared by every caller (also while in flight)."""
        if getattr(self._tradier, "is_quote_watcher", False):
            return await fetch()               # the watcher shares it; a second cache would only age it
        async with self._locks.setdefault(key, asyncio.Lock()):
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
            val = await fetch()
            if len(self._cache) > 400:         # old expirations/symbols never pile up
                cut = time.monotonic() - self.EXP_TTL
                self._cache = {k: v for k, v in self._cache.items() if v[0] > cut}
            self._cache[key] = (time.monotonic(), val)
            return val

    async def chain(self, symbol: str, expiration: str) -> list[dict]:
        async def fetch() -> list[dict]:
            raw = await self._tradier.options_chain(symbol, expiration)
            return [{**_normalize_tradier_contract(o), "quote_at": option_quote_ts(o)}
                    for o in raw or [] if o.get("strike") is not None]
        rows = await self._shared(("chain", symbol, str(expiration)), self.CHAIN_TTL, fetch)
        return [dict(c) for c in rows]

    async def live_chain(self, symbol: str, expiration: str) -> list[dict]:
        since = session_open_ts()
        return [c for c in await self.chain(symbol, expiration)
                if c["quote_at"] is not None and c["quote_at"] >= since]

    async def quote(self, symbol: str) -> dict:
        async def fetch() -> dict:
            return await self._tradier.stock_quote(symbol) or {}
        q = dict(await self._shared(("quote", symbol), self.QUOTE_TTL, fetch))
        # Tradier's `last` stays at yesterday's close until the open. Pre-market, the
        # bid/ask is the current price: use its mid while there is no trade from today.
        traded = _ms_ts(q.get("trade_date"))
        quoted = [t for t in (_ms_ts(q.get("bid_date")), _ms_ts(q.get("ask_date"))) if t]
        today = datetime.now(_ET).date()
        day = lambda t: datetime.fromtimestamp(t, _ET).date()        # noqa: E731
        if traded and day(traded) < today and len(quoted) == 2 and day(min(quoted)) == today \
                and q.get("bid") and q.get("ask"):
            q["last"] = round((float(q["bid"]) + float(q["ask"])) / 2.0, 4)
        return q

    async def live_quote(self, symbol: str) -> dict:
        """The stock quote, only once it has traded in today's session; else {}."""
        q = await self.quote(symbol)
        traded = _ms_ts(q.get("trade_date"))
        return q if traded and traded >= session_open_ts() else {}

    async def expirations(self, symbol: str) -> list[str]:
        return list(await self._shared(("exp", symbol), self.EXP_TTL,
                                       lambda: self._tradier.option_expirations(symbol)) or [])

    async def next_earnings(self, symbol: str) -> dict | None:
        return await self._earnings.next_earnings(symbol) if self._earnings else None

    async def _bars(self, path: str, params: dict, outer: str, inner: str, note: str) -> list[dict]:
        """Bars from Tradier's history/timesales; [] with a note on any failure."""
        if not self.has_bars:
            self._note(f"{note}:unsupported_by_tradier_client")
            return []
        try:
            d = await self._shared((path, *params.values()), self.BARS_TTL,
                                   lambda: self._tradier._get(path, params))
        except asyncio.CancelledError:
            raise
        except Exception as e:                             # noqa: BLE001 — soft: caller falls back
            if simmer_quotes.is_limit_error(e):
                raise                          # "not now" is not "no bars": the caller retries
            log.warning("tradier %s failed for %s: %s", note, params.get("symbol"), e)
            self._note(f"tradier:{note}_unavailable:{str(params.get('symbol')).upper()}")
            return []
        rows = ((d or {}).get(outer) or {}).get(inner) or []
        rows = rows if isinstance(rows, list) else [rows]
        return [r for r in rows if None not in (r.get("open"), r.get("high"), r.get("low"), r.get("close"))]

    async def daily_bars(self, symbol: str, days: int) -> list[dict]:
        end = datetime.now(_ET).date()
        start = end - timedelta(days=int(days * 1.6) + 10)     # trading days → calendar days
        rows = await self._bars("markets/history", {
            "symbol": symbol, "interval": "daily", "start": start.isoformat(),
            "end": end.isoformat()}, "history", "day", "daily_bars")
        return [{k: r[k] for k in ("date", "open", "high", "low", "close")} for r in rows][-int(days):]

    async def _timesales(self, symbol: str, interval: str, start: str, session: str, note: str) -> list[dict]:
        now = datetime.now(_ET)
        if self.has_bars and now.strftime("%H:%M") <= start:
            return []                          # not started yet (Tradier refuses a future start)
        day = now.date().isoformat()
        rows = await self._bars("markets/timesales", {
            "symbol": symbol, "interval": interval, "start": f"{day} {start}",
            "end": f"{day} 20:00", "session_filter": session}, "series", "data", note)
        return [{"t": datetime.fromtimestamp(int(r["timestamp"]), tz=timezone.utc).isoformat(),
                 **{k: r[k] for k in ("open", "high", "low", "close")}, "volume": r.get("volume")}
                for r in rows if r.get("timestamp")]

    async def intraday_ohlc(self, symbol: str) -> list[dict]:
        """Today's regular-session 5-minute bars, oldest→newest."""
        return await self._timesales(symbol, "5min", "09:30", "open", "intraday_ohlc")

    async def bars_1m(self, symbol: str) -> list[dict]:
        """Today's 1-minute price/volume bars from 04:00 ET, pre-market included."""
        return await self._timesales(symbol, "1min", "04:00", "all", "bars_1m")

    async def close(self) -> None:             # the Tradier client belongs to main.py
        if self._earnings is not None:
            await self._earnings.close()


# ─────────────────────────────────────────────────────────────────────────────
# Yahoo
# ─────────────────────────────────────────────────────────────────────────────
_YAHOO_BASE = "https://query1.finance.yahoo.com"
_YAHOO_OPTIONS_URL = _YAHOO_BASE + "/v7/finance/options/{sym}"
_YAHOO_CHART_URL = _YAHOO_BASE + "/v8/finance/chart/{sym}"
_YAHOO_CRUMB_URL = _YAHOO_BASE + "/v1/test/getcrumb"
_YAHOO_COOKIE_URL = "https://fc.yahoo.com/"

# Same browser-shaped UA convention as the existing Yahoo spot fetch in
# routes/torque.py — Yahoo rejects non-browser agents intermittently.
_YAHOO_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
}

# range strings for the v8 chart endpoint, smallest window that covers `days`
# TRADING days (calendar ranges hold ~21 trading days/month).
_RANGE_LADDER = ((20, "3mo"), (100, "6mo"), (230, "1y"), (480, "2y"))


def _yahoo_symbol(symbol: str) -> str:
    """Simmer's own spot-quote symbol map, now in public.simmer_tickers_setup
    (`yahoo_symbol`: indices and VIX/VIX3M need ^-prefixes). Falls back to the
    bare symbol (US equities map 1:1). No longer borrows Torque's table."""
    sym = (symbol or "").upper()
    return scfg.yahoo_symbol(sym) or sym


def _f(v: Any, default: float = 0.0) -> float:
    if v is None or v == "":
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _i(v: Any, default: int = 0) -> int:
    if v is None or v == "":
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return default


def _exp_unix(expiration: str) -> int:
    """Yahoo's ?date= values are midnight UTC of the expiration date."""
    d = date.fromisoformat(str(expiration)[:10])
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def _unix_to_iso(ts: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def normalize_yahoo_contract(o: dict, side: str, expiration: str,
                             spot: float | None, t: float) -> dict | None:
    """One Yahoo v7 contract → the normalized shape, or None when REJECTED
    (unusable quote: bid=ask=0, or no strike). IV outside [IV_MIN, IV_MAX] is
    treated as missing (iv/greeks 0.0 — the empty-Tradier-greeks convention),
    not fabricated. Yahoo has no last_volume/trade_date/size data; those carry
    the same defaults the Tradier normalizer emits for absent fields."""
    strike = o.get("strike")
    if strike is None:
        return None
    bid, ask = _f(o.get("bid")), _f(o.get("ask"))
    if bid <= 0.0 and ask <= 0.0:
        return None                       # unquoted/dead strike — reject
    iv = _f(o.get("impliedVolatility"))
    iv_ok = IV_MIN <= iv <= IV_MAX
    greeks = (analytic_greeks(spot, float(strike), iv, t, side)
              if (iv_ok and spot and spot > 0)
              else {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0})
    return {
        "symbol": o.get("contractSymbol"),
        "strike": _f(strike),
        "side": "call" if side == "call" else "put",
        "expiration": expiration,
        "delta": greeks["delta"],
        "gamma": greeks["gamma"],
        "theta": greeks["theta"],
        "vega": greeks["vega"],
        "iv": iv if iv_ok else 0.0,
        "open_interest": _i(o.get("openInterest")),
        "volume": _i(o.get("volume")),
        "bid": bid,
        "ask": ask,
        "last": _f(o.get("lastPrice")),
        "last_volume": 0,                 # not exposed by Yahoo
        "trade_date": None,               # not exposed by Yahoo
        # Book sizes are None, NOT 0: the engine's size-at-touch liquidity
        # gate reads 0 as "no size quoted at the touch" (veto) but skips None
        # ("unknown"). Yahoo simply doesn't expose top-of-book size, so 0 here
        # would systematically veto every Yahoo-fed candidate.
        "bid_size": None,
        "ask_size": None,
    }


class YahooDataProvider(_NotesMixin):
    """Yahoo Finance v7 options + v8 chart. See the module docstring for the
    ToS posture and degradation rules.

    Session handling: Yahoo intermittently requires a cookie+crumb handshake
    (cookie from fc.yahoo.com, crumb from /v1/test/getcrumb) and answers
    401/403 without it. The handshake is attempted lazily on the first auth
    failure, then the failing request is retried ONCE. 429 is never retried.
    `transport` is injectable for tests (httpx.MockTransport — no network)."""

    provider_name = "yahoo"

    def __init__(self, timeout: float = 15.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        super().__init__()
        self.timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._crumb: str | None = None

    # -- plumbing --

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.timeout, headers=dict(_YAHOO_HEADERS),
                follow_redirects=True, transport=self._transport)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def next_earnings(self, symbol: str) -> dict | None:
        """The NEXT scheduled earnings date from Yahoo `calendarEvents`.

        Returns {"date": "YYYY-MM-DD", "confirmed": bool} — confirmed = Yahoo is
        NOT flagging it an estimate (maps to the calendar's day-vs-week block) —
        or None when unavailable. Reuses the same cookie/crumb session as the
        chain/OHLC calls; the SEC feed only confirms PAST earnings, so this is
        the "next earnings" source."""
        url = f"{_YAHOO_BASE}/v10/finance/quoteSummary/{symbol.upper()}"
        try:
            j = await self._get_json(url, {"modules": "calendarEvents"})
        except Exception:
            self._note("yahoo:earnings_unavailable")
            return None
        res = (((j or {}).get("quoteSummary") or {}).get("result") or [{}])[0]
        earn = (res.get("calendarEvents") or {}).get("earnings") or {}
        # earningsDate can be a single date or a [start, end] range — take the
        # earliest listed day.
        fmts = sorted(d.get("fmt") for d in (earn.get("earningsDate") or [])
                      if isinstance(d, dict) and d.get("fmt"))
        if not fmts:
            return None
        return {"date": fmts[0],
                "confirmed": not bool(earn.get("isEarningsDateEstimate", True))}

    async def _bootstrap_session(self) -> None:
        """Cookie from fc.yahoo.com (the response body is irrelevant — the
        point is Set-Cookie on the shared client), then the crumb. Both are
        best-effort: many deployments never need them, and a failed handshake
        only means the next request keeps going without a crumb."""
        client = self._get_client()
        try:
            await client.get(_YAHOO_COOKIE_URL)
        except httpx.HTTPError:
            pass                          # cookie fetch is best-effort
        try:
            resp = await client.get(_YAHOO_CRUMB_URL)
            crumb = (resp.text or "").strip()
            if resp.status_code == 200 and crumb and "<" not in crumb:
                self._crumb = crumb
                return
        except httpx.HTTPError:
            pass
        self._note("yahoo:crumb_unavailable")

    async def _get_json(self, url: str, params: dict[str, Any] | None = None,
                        _auth_retried: bool = False,
                        _retried: bool = False) -> dict:
        client = self._get_client()
        req_params = dict(params or {})
        if self._crumb:
            req_params["crumb"] = self._crumb
        await _yahoo_pace()                    # global pacing — avoid 429 bursts
        try:
            resp = await client.get(url, params=req_params)
        except httpx.TimeoutException as e:
            raise ProviderError(
                f"Yahoo GET {url}: timed out after {self.timeout}s ({e!s})") from e
        except httpx.RequestError as e:
            if not _retried:
                await asyncio.sleep(2.0)
                return await self._get_json(url, params, _auth_retried, _retried=True)
            raise ProviderError(f"Yahoo GET {url}: network — {e!s}") from e

        if resp.status_code in (401, 403):
            # Missing/expired cookie+crumb. Handshake once, retry once.
            if not _auth_retried:
                await self._bootstrap_session()
                return await self._get_json(url, params, _auth_retried=True,
                                            _retried=_retried)
            self._note("yahoo:auth_failed")
            raise ProviderError(
                f"Yahoo GET {url}: HTTP {resp.status_code} after cookie/crumb "
                f"handshake — endpoint blocked")
        if resp.status_code == 429:
            # NO retry — see simmer_catalysts.EdgarClient: retrying a throttle
            # is what turns it into a block. The watcher skips the symbol this
            # sweep and tries again next sweep (5 min later).
            self._note("yahoo:rate_limited")
            raise ProviderRateLimitError(f"Yahoo GET {url}: HTTP 429 — throttled")
        if 500 <= resp.status_code < 600:
            if not _retried:
                await asyncio.sleep(2.0)
                return await self._get_json(url, params, _auth_retried, _retried=True)
            raise ProviderError(
                f"Yahoo GET {url}: HTTP {resp.status_code} (after retry)")
        if resp.status_code >= 400:
            raise ProviderError(
                f"Yahoo GET {url}: HTTP {resp.status_code} — {resp.text[:200]}")
        try:
            return resp.json()
        except ValueError as e:
            raise ProviderError(f"Yahoo GET {url}: non-JSON response — {e!s}") from e

    @staticmethod
    def _result0(payload: dict, root: str) -> dict:
        results = ((payload or {}).get(root) or {}).get("result") or []
        if not results:
            err = ((payload or {}).get(root) or {}).get("error")
            raise ProviderError(f"Yahoo {root}: empty result ({err})")
        return results[0] or {}

    # -- provider surface --

    async def quote(self, symbol: str) -> dict:
        """Spot via the v8 chart meta (the same read routes/torque.py uses for
        its live spot). Yahoo's meta has no top-of-book, so bid/ask are None —
        the watcher's `_first_price` only reads last/close/prevclose."""
        payload = await self._get_json(
            _YAHOO_CHART_URL.format(sym=_yahoo_symbol(symbol)),
            {"range": "1d", "interval": "1d"})
        meta = self._result0(payload, "chart").get("meta") or {}
        last = meta.get("regularMarketPrice")
        prev = meta.get("previousClose") or meta.get("chartPreviousClose")
        return {"symbol": (symbol or "").upper(),
                "last": last, "bid": None, "ask": None,
                "close": prev, "prevclose": prev}

    async def expirations(self, symbol: str) -> list[str]:
        payload = await self._get_json(
            _YAHOO_OPTIONS_URL.format(sym=_yahoo_symbol(symbol)))
        stamps = self._result0(payload, "optionChain").get("expirationDates") or []
        out = [d for d in (_unix_to_iso(ts) for ts in stamps) if d]
        return sorted(set(out))

    async def chain(self, symbol: str, expiration: str) -> list[dict]:
        exp = str(expiration)[:10]
        payload = await self._get_json(
            _YAHOO_OPTIONS_URL.format(sym=_yahoo_symbol(symbol)),
            {"date": _exp_unix(exp)})
        result = self._result0(payload, "optionChain")
        # Spot for the analytic greeks: the chain response embeds the
        # underlying quote, saving a second request per sweep symbol.
        spot = _f((result.get("quote") or {}).get("regularMarketPrice"), 0.0) or None
        if not spot:
            try:
                spot = (await self.quote(symbol)).get("last")
            except ProviderError:
                spot = None
        if not spot:
            self._note(f"yahoo:no_spot_for_greeks:{(symbol or '').upper()}")
        t = max((date.fromisoformat(exp) - date.today()).days, 0) / 365.0
        blocks = result.get("options") or [{}]
        block = blocks[0] or {}
        contracts: list[dict] = []
        total = rejected = 0
        for side, key in (("call", "calls"), ("put", "puts")):
            for o in block.get(key) or []:
                total += 1
                c = normalize_yahoo_contract(o, side, exp, spot, t)
                if c is None:
                    rejected += 1
                    continue
                if c["iv"] == 0.0:
                    rejected += 1         # kept, but IV was stale/absurd
                contracts.append(c)
        if total and rejected / total > CHAIN_REJECT_NOTE_SHARE:
            self._note(f"yahoo:chain_quality:{(symbol or '').upper()}@{exp}:"
                       f"{rejected}/{total}_rejected")
        return contracts

    async def daily_bars(self, symbol: str, days: int) -> list[dict]:
        rng = next((r for lo, r in _RANGE_LADDER if days <= lo), "5y")
        payload = await self._get_json(
            _YAHOO_CHART_URL.format(sym=_yahoo_symbol(symbol)),
            {"range": rng, "interval": "1d"})
        result = self._result0(payload, "chart")
        stamps = result.get("timestamp") or []
        quote = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []
        bars: list[dict] = []
        for idx, ts in enumerate(stamps):
            row = {
                "date": _unix_to_iso(ts),
                "open": opens[idx] if idx < len(opens) else None,
                "high": highs[idx] if idx < len(highs) else None,
                "low": lows[idx] if idx < len(lows) else None,
                "close": closes[idx] if idx < len(closes) else None,
            }
            # Yahoo pads holidays/halts with nulls — skip incomplete rows.
            if row["date"] and None not in (row["open"], row["high"],
                                            row["low"], row["close"]):
                bars.append(row)
        return bars[-int(days):] if days and days > 0 else bars

    async def intraday_ohlc(self, symbol: str) -> list[dict]:
        """Today's session OHLC bars via the v8 chart endpoint
        (range=1d, interval=5m), oldest→newest, for the short-tier intraday
        realized-vol estimate (docs/simmer_path_a_spec.md "DTE-tiered rules + debit handoff" Section 1). Rows:
        {t, open, high, low, close, volume} with `t` the bar's UTC ISO time.

        Degrades SOFT: any failure — network, throttle, auth, non-JSON, empty
        result — returns [] and stamps a data_quality note, never raises. The
        engine then falls back to the daily vol reference, so a bad intraday
        fetch during market hours costs nothing but the intraday branch."""
        try:
            payload = await self._get_json(
                _YAHOO_CHART_URL.format(sym=_yahoo_symbol(symbol)),
                {"range": "1d", "interval": "5m"})
            result = self._result0(payload, "chart")
        except ProviderError:
            self._note(f"yahoo:intraday_unavailable:{(symbol or '').upper()}")
            return []
        stamps = result.get("timestamp") or []
        quote = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []
        vols = quote.get("volume") or []
        bars: list[dict] = []
        for idx, ts in enumerate(stamps):
            o = opens[idx] if idx < len(opens) else None
            h = highs[idx] if idx < len(highs) else None
            lo = lows[idx] if idx < len(lows) else None
            c = closes[idx] if idx < len(closes) else None
            # Yahoo pads forming/halted 5-min buckets with nulls — skip them so a
            # partial last bar never injects a bogus return.
            if None in (o, h, lo, c):
                continue
            iso = None
            try:
                iso = datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
            except (TypeError, ValueError, OSError, OverflowError):
                pass
            bars.append({"t": iso, "open": o, "high": h, "low": lo, "close": c,
                         "volume": vols[idx] if idx < len(vols) else None})
        return bars


# ─────────────────────────────────────────────────────────────────────────────
# Coercion + factory
# ─────────────────────────────────────────────────────────────────────────────
def as_provider(source: Any) -> Any:
    """Accept either a SimmerDataProvider or a raw Tradier-shaped client and
    return a provider. This keeps every watcher entry point callable with a
    bare TradierClient (all pre-abstraction call sites and tests) while the
    loop itself passes a configured provider."""
    if hasattr(source, "provider_name") and hasattr(source, "daily_bars"):
        return source
    return TradierDataProvider(source)


def get_simmer_provider(settings: Any, tradier_client: Any) -> Any:
    """Factory reading SIMMER_DATA_PROVIDER. Unknown/unsupported values fall
    back to Tradier LOUDLY (a silent default here would hide a config typo)."""
    name = str(getattr(settings, "simmer_data_provider", "tradier") or "tradier").lower()
    if name == "yahoo":
        log.info("simmer data provider: yahoo (Tradier quota untouched by the sweep)")
        return YahooDataProvider()
    if name != "tradier":
        log.warning("SIMMER_DATA_PROVIDER=%r not recognized — falling back to tradier",
                    name)
    return TradierDataProvider(tradier_client, earnings=YahooDataProvider())


def trading_provider(provider: Any, tradier_client: Any) -> Any:
    """The feed for anything that decides or prices a trade: always real-time Tradier. The
    sweep's own instance when that is Tradier (one shared cache), else a new one."""
    return provider if isinstance(provider, TradierDataProvider) else TradierDataProvider(tradier_client)
