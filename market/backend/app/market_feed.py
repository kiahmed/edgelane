"""One market-data reader for Matrix and Torque (same process, same Tradier key).

Both tools need the same thing — a ticker's price, expirations and nearest option
chain — and used to fetch it separately. Here each ticker is pulled once and every
reader gets the same copy. It answers the same calls as `TradierClient`, so a reader
is simply handed the feed.

* One clock per ticker. A copy is handed out while it is younger than the reader
  allows (`max_age`); otherwise the ticker is pulled right then, and that pull
  restarts its clock for everyone.
* While a Torque page is watching a ticker (`watch`), it is refreshed every REFRESH
  seconds in the background. Nobody asked since the last pull → no more pulls. Matrix
  reads on its own 15 s loop and never keeps a ticker going by itself.
* Prices for every ticker in use go in ONE quotes call; expirations are read once a day.
* Two readers never cause two pulls: the second waits for the one in flight — unless
  that one is already older than the reader allows, so an order never queues behind a
  request that hangs.
* Old data is never served quietly: a read that can't be made fresh enough raises.

Market data only. Orders, positions and account reads stay on the raw client.
Docs: docs/torque_spec.md "Shared market data".
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any, Awaitable, Callable, Iterable
from zoneinfo import ZoneInfo

from .tradier_client import TradierRateLimitError

log = logging.getLogger("edgelane.market.feed")
_ET = ZoneInfo("America/New_York")

REFRESH = 5.0          # a watched ticker is pulled this often; also the default max_age
EXECUTION_AGE = 2.0    # order paths (entries, step-ups, stops) accept nothing older
ORDER_JOIN = 0.5       # an order waits for a pull already on its way only until it is this old
ALIGN = 1.5            # a watched ticker due this soon joins the pull going out now
IN_USE = 30.0          # a symbol read this recently rides along on the shared quotes call
BACKOFF, BACKOFF_MAX = 10.0, 60.0
TICK = 0.25

current: "MarketFeed | None" = None     # the running one (main.py); None → readers use their own client


def is_limit_error(e: BaseException) -> bool:
    """Tradier says stop with a 429, or with a 400 "Quota Violation"."""
    return isinstance(e, TradierRateLimitError) or "quota violation" in str(e).lower()


class MarketFeed:
    def __init__(self, client: Any, *, refresh: float = REFRESH,
                 clock: Callable[[], float] = time.monotonic,
                 today: Callable[[], str] = lambda: datetime.now(_ET).date().isoformat()):
        self._raw, self._refresh, self._clock, self._today = client, refresh, clock, today
        self._data: dict[tuple, tuple[float, Any]] = {}              # key → (pull started, answer)
        self._flight: dict[tuple, tuple[float, asyncio.Task]] = {}   # key → (started, task)
        self._used: dict[str, float] = {}       # symbol → last price read
        self._watched: dict[str, float] = {}    # ticker → last time a page asked
        self._tried: dict[str, float] = {}      # ticker → last background pull
        self._exp: dict[str, str] = {}          # ticker → the expiration being read
        self._hold_until = 0.0

    # ── readers ───────────────────────────────────────────────────────────────
    def watch(self, symbol: str) -> None:
        """A page is showing this ticker: keep it fresh in the background."""
        self._watched[str(symbol).upper()] = self._clock()

    async def stock_quotes(self, symbols: Iterable[str], max_age: float | None = None) -> dict[str, dict]:
        """A miss reads every symbol in use in the same call, so their clocks line up."""
        want = list(dict.fromkeys(str(s).strip().upper() for s in symbols if s and str(s).strip()))
        now = self._clock()
        for s in want:
            self._used[s] = now
        await self._obtain([("quote", s) for s in want], max_age,
                           lambda need: self._launch_quotes(
                               [k[1] for k in need], alone=max_age is not None and max_age <= EXECUTION_AGE))
        return {s: dict(q) for s in want if (q := self._data[("quote", s)][1])}

    async def stock_quote(self, symbol: str, max_age: float | None = None) -> dict:
        return (await self.read_quote(symbol, max_age))[0]

    async def option_expirations(self, symbol: str) -> list[str]:
        s = str(symbol).upper()
        key = ("expirations", s, self._today())
        if not (self._data.get(key) or (0, None))[1]:          # an empty answer is asked again
            await self._obtain([key], EXECUTION_AGE,
                               lambda _: self._launch([key], self._pull(key, self._raw.option_expirations(s))))
            for old in [k for k in self._data if k[0] == "expirations" and k[1] == s and k != key]:
                del self._data[old]
        return list(self._data[key][1] or [])

    async def options_chain(self, symbol: str, expiration: str, greeks: bool = True,
                            max_age: float | None = None) -> list[dict]:
        """Always read with greeks: one answer serves every reader."""
        return (await self.read_chain(symbol, expiration, max_age))[0]

    # The same two reads, with when the answer was asked for (this feed's `now()` clock).
    async def read_quote(self, symbol: str, max_age: float | None = None) -> tuple[dict, float]:
        s = str(symbol).strip().upper()
        await self.stock_quotes([s], max_age)
        at, q = self._data[("quote", s)]
        return dict(q), at

    async def read_chain(self, symbol: str, expiration: str,
                         max_age: float | None = None) -> tuple[list[dict], float]:
        s, e = str(symbol).upper(), str(expiration)[:10]
        self._exp[s] = e
        key = ("chain", s, e)
        await self._obtain([key], max_age,
                           lambda _: self._launch([key], self._pull(key, self._raw.options_chain(s, e))))
        at, rows = self._data[key]
        return [dict(r) for r in rows or []], at

    def now(self) -> float:
        return self._clock()

    def pulled_at(self, *key: str) -> float | None:
        """When the copy held for ("quote", symbol) / ("chain", symbol, expiration) was asked for."""
        hit = self._data.get(key)
        return hit[0] if hit else None

    # What is already here, for an order on a user's own connection: it may use a fresh copy
    # but never waits on, or fails with, this feed's Tradier key.
    def held(self, max_age: float, *key: str) -> tuple[Any, float] | None:
        return (self._data[key][1], self._data[key][0]) if self._data.get(key, (0, None))[1] \
            and self._fresh(key, max_age) else None

    def held_expirations(self, symbol: str) -> list[str]:
        return list(self._data.get(("expirations", symbol, self._today()), (0, None))[1] or [])

    def is_own(self, client: Any) -> bool:
        return client is self or client is self._raw

    def serves(self, client: Any) -> bool:
        """Does this feed read the same Tradier (production / sandbox) as `client`? A user's own
        connection can be the other one, and must then be priced from its own."""
        base = getattr(client, "base_url", None)
        return client is self or client is self._raw or (
            base is not None and base == getattr(self._raw, "base_url", None))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") or name == "_raw":
            raise AttributeError(name)
        if "order" in name or "position" in name or name in ("_post", "close"):
            raise AttributeError(f"{name}: the market feed reads market data only")
        return getattr(self._raw, name)

    # ── one pull for everyone ─────────────────────────────────────────────────
    def _fresh(self, key: tuple, max_age: float) -> bool:
        hit = self._data.get(key)
        return hit is not None and self._clock() - hit[0] < max_age

    async def _obtain(self, keys: list[tuple], max_age: float | None,
                      launch: Callable[[list[tuple]], asyncio.Task]) -> None:
        """Return once every key is younger than `max_age`: held already, brought by a pull
        already on its way (waited for only while its answer would still be fresh enough), or
        pulled now. A reader that goes away never cancels a pull for the others."""
        age = self._refresh if max_age is None else max_age
        while need := [k for k in keys if not self._fresh(k, age)]:
            coming = [self._flight.get(k) for k in need]
            join = age if age > EXECUTION_AGE else min(age, ORDER_JOIN)
            left = min((join - (self._clock() - f[0]) if f else 0.0) for f in coming)
            if left <= 0:
                self._check_hold(age)
                await asyncio.shield(launch(need))
                return                                 # asked for after this reader came: fresh
            done, _ = await asyncio.wait({f[1] for f in coming}, timeout=left)
            if age > EXECUTION_AGE:                    # an order path tries for itself instead
                for t in done:
                    t.result()
            if not done:                               # still hanging: don't wait any longer
                self._check_hold(age)
                await asyncio.shield(launch(need))
                return

    def _check_hold(self, max_age: float) -> None:
        left = self._hold_until - self._clock()
        if left > 0 and max_age > EXECUTION_AGE:              # order paths always get to try
            raise TradierRateLimitError("Tradier's call limit was reached — market data is paused for a "
                                        "few seconds", retry_after_sec=left)

    def _launch(self, keys: list[tuple], work: Awaitable[None]) -> asyncio.Task:
        task = asyncio.ensure_future(work)
        mine = (self._clock(), task)
        for k in keys:
            self._flight[k] = mine

        def done(t: asyncio.Task) -> None:
            for k in [k for k, v in self._flight.items() if v[1] is t]:
                del self._flight[k]
            if not t.cancelled() and (e := t.exception()) is not None and is_limit_error(e):
                wait = getattr(e, "retry_after_sec", 0.0) or BACKOFF
                self._hold_until = max(self._hold_until, self._clock() + min(max(wait, 1.0), BACKOFF_MAX))
        task.add_done_callback(done)
        return task

    async def _pull(self, key: tuple, call: Awaitable[Any]) -> None:
        at = self._clock()
        got = await call
        self._store(key, at, got)

    def _store(self, key: tuple, at: float, got: Any) -> None:
        old = self._data.get(key)
        if old is None or at >= old[0]:           # a slow answer never replaces a newer one
            self._data[key] = (at, got)

    def _launch_quotes(self, need: list[str], alone: bool = False) -> asyncio.Task:
        """`alone`: an order's price never depends on what else is on screen."""
        now = self._clock()
        syms = [*need, *(s for s, t in self._used.items() if not alone and s not in need and now - t < IN_USE)]
        return self._launch([("quote", s) for s in syms], self._pull_quotes(syms))

    async def _pull_quotes(self, syms: list[str]) -> None:
        at = self._clock()
        got = await self._raw.stock_quotes(syms) or {}
        for s in syms:
            self._store(("quote", s), at, got.get(s) or {})

    # ── background refresh of what is on screen ───────────────────────────────
    def _due(self) -> list[str]:
        now, due, soon = self._clock(), [], []
        if now < self._hold_until:
            return []
        for s, asked in self._watched.items():
            e = self._exp.get(s)
            hit = self._data.get(("chain", s, e)) if e else None
            if hit is None:
                continue                               # never read yet: the reader pulls it
            last = max(hit[0], self._tried.get(s, 0.0))
            if asked <= last or ("chain", s, e) in self._flight:
                continue                               # nobody asked since, or already on its way
            if now - last >= self._refresh:
                due.append(s)
            elif now - last >= self._refresh - ALIGN:
                soon.append(s)
        return due + soon if due else []

    async def refresh_due(self) -> None:
        due = self._due()
        if not due:
            return
        now = self._clock()
        tasks = []
        for s in due:
            self._tried[s] = now
            self._used[s] = now
            key = ("chain", s, self._exp[s])
            tasks.append(self._launch([key], self._pull(key, self._raw.options_chain(s, self._exp[s]))))
        tasks.append(self._launch_quotes(due))
        for r in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(r, Exception):
                log.warning("market feed refresh failed (%s): %s", ",".join(due), r)

    def _forget(self) -> None:
        """Drop what nobody has read for a while (yesterday's chains, closed tabs)."""
        now = self._clock()
        for k in [k for k, (at, _) in self._data.items() if k[0] != "expirations" and now - at > 900]:
            del self._data[k]
        for d in (self._watched, self._used):
            for s in [s for s, t in d.items() if now - t > 900]:
                del d[s]

    async def run(self) -> None:
        running: set[asyncio.Task] = set()
        swept = self._clock()
        while True:
            try:
                if self._due():                        # its own task: a slow ticker never stops the clock
                    t = asyncio.ensure_future(self.refresh_due())
                    running.add(t)
                    t.add_done_callback(running.discard)
                    await asyncio.sleep(0)
                if self._clock() - swept > 60:
                    swept = self._clock()
                    self._forget()
            except Exception:
                log.exception("market feed loop error")
            await asyncio.sleep(TICK)
