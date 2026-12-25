"""Simmer's one market-data watcher (docs/simmer_path_b_spec.md §11).

Part of the Simmer backend, not of either path: main.py starts it, it imports neither, and it
works for whoever is reading. Switch one path off and the other keeps its data.

* One unique ticker list: every active watchlist plus today's RQ names.
* One fetch per ticker and kind, shared by every reader; stock quotes for the whole list go in
  one call. What was read lately (bars, chains) is kept fresh in the background, so readers
  with different rhythms meet the same data instead of each fetching their own.
* One call budget for all of Simmer, and one back-off when Tradier says stop.

It answers the same calls as `TradierClient`, so a reader is simply handed the watcher. A reader
says how old data may be, and how urgent it is:

    with quotes.reading(max_age=30, priority="confirm"):
        chain = await quotes.options_chain("MRVL", "2026-12-24")

Old data is never served quietly: a read that can't be made fresh enough raises.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import Counter, deque
from contextvars import ContextVar
from datetime import datetime, time as dtime
from typing import Any, Awaitable, Callable, Iterable, Optional
from zoneinfo import ZoneInfo

from . import simmer_hours
from .tradier_client import TradierRateLimitError

log = logging.getLogger("edgelane.simmer.quotes")
_ET = ZoneInfo("America/New_York")

# How old an answer may be when the reader doesn't say (seconds).
MAX_AGE = {"quote": 5.0, "chain": 10.0, "bars": 30.0, "expirations": 600.0,
           "calendar": 3600.0, "other": 30.0}
REFRESH = {"bars": 60.0, "chain": 180.0}      # background refresh of what is being read
WANTED_FOR = 900.0                            # refreshed until nobody has read it for this long
REFRESH_FROM = {"bars": dtime(4, 0), "chain": dtime(9, 33)}    # ET, trading days, until the close
PER_MIN, CAP_RANGE = 60.0, (10.0, 110.0)      # Simmer's share of the key's 120 a minute
LIST_EVERY = 60.0
BACKOFF, BACKOFF_MAX = 30.0, 60.0
FAILING_AFTER = 120.0                         # no good read for this long → health says so
BATCH = 100
# background gives way first; "normal" waits its turn (a back-off included), at most this long
KEEP_BACK, NORMAL_WAIT = 0.25, 90.0

_max_age: ContextVar[Optional[float]] = ContextVar("simmer_quotes_max_age", default=None)
_priority: ContextVar[str] = ContextVar("simmer_quotes_priority", default="normal")


current: "QuoteWatcher | None" = None          # the running one (main.py), for /simmer/status


class ReadHeld(TradierRateLimitError):
    """Simmer chose not to make this call (budget used up, or holding after a limit error).
    Nothing failed at Tradier; `skipped` tells the two apart without importing this class."""
    skipped = True


def is_limit_error(e: BaseException) -> bool:
    """Tradier says stop with a 429, or with a 400 "Quota Violation"."""
    return isinstance(e, TradierRateLimitError) or "quota violation" in str(e).lower()


def reads(source: Any, **kw: Any):
    """`source.reading(...)` when the source (or a provider's client) is the watcher, else a no-op."""
    w = source if getattr(source, "is_quote_watcher", False) else getattr(source, "_tradier", None)
    return w.reading(**kw) if getattr(w, "is_quote_watcher", False) else contextlib.nullcontext()


class QuoteWatcher:
    is_quote_watcher = True

    def __init__(self, client: Any, *, per_min: Callable[[], float] = lambda: PER_MIN,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 now: Callable[[], datetime] = lambda: datetime.now(_ET)):
        self._raw, self._per_min, self._clock, self._sleep, self._now = client, per_min, clock, sleep, now
        self.tickers: list[str] = []
        self._data: dict[tuple, tuple[float, Any]] = {}      # key -> (asked at, answer)
        self._locks: dict[tuple, asyncio.Lock] = {}
        self._wanted: dict[tuple, tuple[float, Callable[[], Awaitable[Any]]]] = {}
        self._tokens, self._filled = self._cap(), clock()
        self._stop_until = 0.0
        self._calls: deque[tuple[float, str, str]] = deque()
        self._shared = self._limited = 0
        self._bad_since: float | None = None      # failing since, and the last failure
        self._bad_at = 0.0
        self._tried: dict[tuple, float] = {}
        self.last_error: str | None = None

    # ── what a reader asks for ────────────────────────────────────────────────
    @contextlib.contextmanager
    def reading(self, max_age: float | None = None, priority: str | None = None):
        """How old (seconds; 0 = fetch now) and how urgent (trade | confirm | normal |
        background) the reads inside are."""
        a = _max_age.set(max_age if max_age is not None else _max_age.get())
        p = _priority.set(priority or _priority.get())
        try:
            yield self
        finally:
            _max_age.reset(a)
            _priority.reset(p)

    async def stock_quote(self, symbol: str) -> dict:
        s = str(symbol).strip().upper()
        return (await self.stock_quotes([s])).get(s) or {}

    async def stock_quotes(self, symbols: Iterable[str]) -> dict[str, dict]:
        """Stocks or option contracts. A miss fetches the whole ticker list in the same call."""
        want = list(dict.fromkeys(str(s).strip().upper() for s in symbols if s and str(s).strip()))
        age = self._age("quote")
        asked = self._clock()
        fresh = lambda s: self._fresh(("quote", s), age, asked)                      # noqa: E731
        if all(fresh(s) for s in want):
            self._shared += bool(want)
        else:
            async def fetch() -> None:
                miss = [s for s in want if not fresh(s)]
                ask = list(dict.fromkeys([*miss, *self.tickers]))[:max(BATCH, len(miss))]
                at = self._clock()
                got = await self._call("quote", lambda: self._fetch_quotes(ask))
                for s in ask:
                    self._store(("quote", s), at, got.get(s) or {})
            await self._once(("quotes",), "quote", asked, lambda: all(fresh(s) for s in want), fetch)
        return {s: dict(q) for s in want if (q := self._data[("quote", s)][1])}

    async def quotes(self, symbols: Iterable[str] | str, greeks: bool = False) -> list[dict]:
        syms = symbols.split(",") if isinstance(symbols, str) else list(symbols)
        if greeks:
            return await self._read(("other", "quotes", tuple(syms)), "other",
                                    lambda: self._raw.quotes(syms, greeks=True))
        return list((await self.stock_quotes(syms)).values())

    async def options_chain(self, symbol: str, expiration: str, greeks: bool = True) -> list[dict]:
        """Always read with greeks: one answer serves every reader."""
        s, e = str(symbol).upper(), str(expiration)[:10]
        rows = await self._read(("chain", s, e), "chain", lambda: self._raw.options_chain(s, e))
        return [dict(r) for r in rows or []]

    async def option_expirations(self, symbol: str) -> list[str]:
        s = str(symbol).upper()
        return list(await self._read(("expirations", s), "expirations",
                                     lambda: self._raw.option_expirations(s)) or [])

    async def market_calendar(self, month: int, year: int) -> dict:
        return await self._read(("calendar", month, year), "calendar",
                                lambda: self._raw.market_calendar(month, year))

    async def _cached_get(self, path: str, params: dict | None = None, **kw: Any) -> dict:
        """The shared answer itself, not a copy (a day of bars is big): read it, don't change it."""
        p = dict(params or {})
        kind = "bars" if path == "markets/timesales" else "other"
        key = (kind, str(p.get("symbol") or "").upper(), path, tuple(sorted((k, str(v)) for k, v in p.items())))
        return await self._read(key, kind, lambda: self._raw._get(path, p, **kw))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") or name == "_raw":
            raise AttributeError(name)
        if name == "_get":                    # the mock client has none; readers check for it
            getattr(self._raw, "_get")
            return self._cached_get
        if "order" in name or name == "_post":
            raise AttributeError(f"{name}: the quote watcher reads market data only")
        return getattr(self._raw, name)

    # ── one fetch for everyone ────────────────────────────────────────────────
    def _age(self, kind: str) -> float:
        a = _max_age.get()
        return MAX_AGE[kind] if a is None else float(a)

    def _fresh(self, key: tuple, max_age: float, asked: float) -> bool:
        """Young enough, or fetched since this reader asked (it waited for someone's fetch)."""
        hit = self._data.get(key)
        return hit is not None and (hit[0] >= asked or self._clock() - hit[0] < max_age)

    def _store(self, key: tuple, at: float, got: Any) -> None:
        """A slow answer never replaces one asked for after it."""
        if self._data.get(key, (-1e18,))[0] <= at:
            self._data[key] = (at, got)

    def _lock(self, key: tuple) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    async def _read(self, key: tuple, kind: str, fetch: Callable[[], Awaitable[Any]]) -> Any:
        age, asked = self._age(kind), self._clock()
        # Only for a reader who can use it: one that needs newer data than the refresh gives
        # fetches its own anyway.
        if _priority.get() != "background" and age >= REFRESH.get(kind, 1e18) * 0.8:
            self._wanted[key] = (self._clock(), fetch)
        if self._fresh(key, age, asked):
            self._shared += 1
            return self._data[key][1]

        async def go() -> None:
            at = self._clock()
            self._store(key, at, await self._call(kind, fetch))
        await self._once(key, kind, asked, lambda: self._fresh(key, age, asked), go)
        return self._data[key][1]

    async def _once(self, lock: tuple, kind: str, asked: float, have: Callable[[], bool],
                    go: Callable[[], Awaitable[None]]) -> None:
        """Run `go` unless someone else fetched it meanwhile. The budget is waited for before
        the lock, and a limit error that came while queueing holds this reader too. Trades
        queue only behind trades: one never waits for someone else's slow read, at the cost
        of an occasional second call."""
        if _priority.get() == "trade":
            lock = (*lock, "trade")
        while True:
            await self._take(kind, asked)
            async with self._lock(lock):
                if have():
                    self._give_back()
                    self._shared += 1
                    return
                if _priority.get() == "trade" or self._stop_until <= self._clock():
                    return await go()
                self._give_back()

    async def _fetch_quotes(self, syms: list[str]) -> dict[str, dict]:
        if hasattr(self._raw, "stock_quotes"):
            return await self._raw.stock_quotes(syms) or {}
        return {s: await self._raw.stock_quote(s) or {} for s in syms}               # the mock

    async def _call(self, kind: str, fetch: Callable[[], Awaitable[Any]]) -> Any:
        self._calls.append((self._clock(), kind, _priority.get()))
        try:
            got = await fetch()
        except Exception as e:
            self.last_error = f"{kind}: {type(e).__name__}"
            now = self._clock()
            if self._bad_since is None or now - self._bad_at > FAILING_AFTER:
                self._bad_since = now          # the first failure, or a new one after a quiet spell
            self._bad_at = now
            if is_limit_error(e):
                self._limited += 1
                wait = max(BACKOFF, min(float(getattr(e, "retry_after_sec", 0) or 0), BACKOFF_MAX))
                self._stop_until = max(self._stop_until, self._clock() + wait)
                log.warning("[quotes] Tradier's limit reached — only trades read for %.0f s", wait)
            raise
        self._bad_since = None
        return got

    # ── the budget ────────────────────────────────────────────────────────────
    def _cap(self) -> float:
        """The limit from the settings. A value that isn't a sane number never stops market data."""
        try:
            v = float(self._per_min())
        except (TypeError, ValueError):
            return PER_MIN
        return min(max(v, CAP_RANGE[0]), CAP_RANGE[1]) if v == v else PER_MIN

    def _refill(self) -> float:
        cap, now = self._cap(), self._clock()
        self._tokens = min(cap, self._tokens + (now - self._filled) * cap / 60.0)
        self._filled = now
        return cap

    def _give_back(self) -> None:
        self._tokens += 1.0

    async def _take(self, kind: str, asked: float) -> None:
        """One call from the budget. Trades always go. A confirm never waits: it goes, or is
        held at once during a back-off. Normal reads wait their turn, a back-off included.
        Background gives way first."""
        p = _priority.get()
        while True:
            cap = self._refill()
            stopped = self._stop_until - self._clock()
            if p == "trade" or (p == "confirm" and stopped <= 0):
                self._tokens = max(self._tokens - 1.0, -cap)
                return
            left = asked + NORMAL_WAIT - self._clock()
            if stopped > 0 and (p != "normal" or left <= 0):
                raise ReadHeld(f"Simmer is holding its Tradier reads ({kind})",
                                            retry_after_sec=stopped)
            if stopped <= 0 and self._tokens >= 1.0 + (KEEP_BACK * cap if p == "background" else 0.0):
                self._tokens -= 1.0
                return
            if p == "background" or left <= 0:
                raise ReadHeld(f"Simmer's Tradier budget is used up ({kind})",
                                            retry_after_sec=60.0 / cap)
            need = max((1.0 - self._tokens) * 60.0 / cap, stopped, 0.05)
            await self._sleep(min(need, max(left, 0.05)))

    # ── the list, and keeping what is read fresh ──────────────────────────────
    async def refresh_wanted(self) -> int:
        """One pass over what readers used lately. Returns the fetches made."""
        now, clock, done = self._now(), self._clock(), 0
        for key, (read_at, fetch) in list(self._wanted.items()):
            if clock - read_at > WANTED_FOR:
                self._wanted.pop(key, None)
                continue
            kind, sym = key[0], key[1]
            if sym not in self.tickers or not simmer_hours.before_close(now, REFRESH_FROM[kind]):
                continue
            if self._clock() - max(self._data.get(key, (-1e18,))[0],
                                   self._tried.get(key, -1e18)) < REFRESH[kind]:
                continue                               # fresh enough, or it failed just now
            try:
                with self.reading(max_age=REFRESH[kind], priority="background"):
                    await self._read(key, kind, fetch)
                done += 1
            except ReadHeld:
                break                                  # no room now: the next pass
            except Exception as e:                     # noqa: BLE001 — one ticker never stops the rest
                self._tried[key] = self._clock()
                log.debug("[quotes] refresh %s %s failed: %s", kind, sym, e)
        return done

    def _prune(self) -> None:
        cut = self._clock() - 3600.0
        self._data = {k: v for k, v in self._data.items() if v[0] > cut}
        self._tried = {k: v for k, v in self._tried.items() if v > cut}
        self._locks = {k: v for k, v in self._locks.items() if v.locked() or k[0] == "quotes"
                       or k in self._data or k[:-1] in self._data}

    async def run(self, list_tickers: Callable[[], Awaitable[Optional[list[str]]]],
                  may_act: Callable[[], bool] = lambda: True, every: float = 5.0) -> None:
        """Started by main.py. Runs whatever is switched on; only cancellation ends it."""
        listed = -1e18
        while True:
            try:
                if self._clock() - listed >= LIST_EVERY:
                    listed = self._clock()
                    got = await list_tickers()
                    if got is not None:                # a failed read keeps the last list
                        self.tickers = got
                    self._prune()
                    # Whichever path is on, everyone's market hours come from this read.
                    await simmer_hours.load(self, self._now())
                if may_act():                          # a standby process doesn't poll
                    await self.refresh_wanted()
            except Exception:                          # noqa: BLE001
                log.exception("[quotes] watcher pass failed — retrying")
            await self._sleep(every)

    def health(self) -> dict:
        now = self._clock()
        while self._calls and now - self._calls[0][0] > 60.0:
            self._calls.popleft()
        bad = now - self._bad_since if self._bad_since is not None \
            and now - self._bad_at <= FAILING_AFTER else 0.0
        return {"ok": bad < FAILING_AFTER, "failing_for_sec": round(bad), "tickers": len(self.tickers),
                "market": simmer_hours.status(self._now())[1],
                "calls_last_min": len(self._calls), "cap_per_min": round(self._cap()),
                "by_kind": dict(Counter(k for _, k, _ in self._calls)),
                "by_priority": dict(Counter(p for _, _, p in self._calls)),
                "answered_without_a_call": self._shared, "limit_hits": self._limited,
                "held_for_sec": max(0, round(self._stop_until - now)), "last_error": self.last_error}


async def simmer_tickers() -> list[str] | None:
    """The unique list: every active watchlist row, plus today's RQ names. None = unreadable."""
    from . import supabase_admin
    rows = await supabase_admin.select_many("simmer_watchlist", "symbol", {"active": "eq.true"})
    rq = await supabase_admin.select_many(
        "simmer_overnight", "symbol", {"session_date": f"eq.{datetime.now(_ET).date().isoformat()}"})
    if rows is None or rq is None:
        return None
    return sorted({str(r["symbol"]).upper() for r in [*rows, *rq] if r.get("symbol")})
