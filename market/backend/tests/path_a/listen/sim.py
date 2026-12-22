"""A simulated market + clock for the Path A2 end-to-end tests and the replay tool.

- ``SimClock``: virtual time. ``sleep(s)`` parks the caller until the driver moves
  the clock past its wake time; ``run_until(t)`` lets every ready task run, then jumps
  to the next wake-up, until ``t``. Deterministic, no real waiting. ``busy`` (a
  counter) holds the clock while real I/O is in flight (the replay's live LLM calls),
  advancing it by the real elapsed time instead — LLM latency counts.
- ``SimMarket``: per-ticker 1-min bars (04:00 → now, the in-progress bar included,
  like Tradier's timesales) from a base price/volume plus scripted moves, and an
  option chain whose premiums follow the stock (intrinsic + a time value that scripted
  flows can inflate) with cumulative daily volumes.
- ``SimTradier``: the TradierClient surface the listeners use (``_get`` timesales,
  ``stock_quotes``, ``option_expirations``, ``options_chain``, ``market_calendar``),
  over a SimMarket; counts calls.
"""
from __future__ import annotations

import asyncio
import heapq
import math
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.contracts import Bar

ET = ZoneInfo("America/New_York")
UTC = timezone.utc


class SimClock:
    def __init__(self, start: datetime):
        self.t = start.astimezone(UTC)
        self.t0 = self.t
        self._q: list = []
        self._seq = 0
        self.busy = 0                      # > 0 while real I/O runs (replay)

    def __call__(self) -> datetime:
        return self.t

    def mono(self) -> float:
        return (self.t - self.t0).total_seconds()

    async def sleep(self, s: float) -> None:
        fut = asyncio.get_running_loop().create_future()
        self._seq += 1
        heapq.heappush(self._q, (self.t + timedelta(seconds=max(0.0, float(s))), self._seq, fut))
        await fut

    async def settle(self, n: int = 60) -> None:
        for _ in range(n):
            await asyncio.sleep(0)

    async def _wait_io(self) -> None:
        while self.busy > 0:               # real time passes → so does sim time
            t0 = _time.monotonic()
            await asyncio.sleep(0.02)
            self.t += timedelta(seconds=_time.monotonic() - t0)

    async def run_until(self, end: datetime) -> None:
        end = end.astimezone(UTC)
        while True:
            await self.settle()
            await self._wait_io()
            await self.settle(5)
            while self._q and self._q[0][2].done():
                heapq.heappop(self._q)
            if not self._q or self._q[0][0] > end:
                self.t = max(self.t, end)
                await self.settle()
                return
            self.t = max(self.t, self._q[0][0])
            while self._q and self._q[0][0] <= self.t:
                _, _, fut = heapq.heappop(self._q)
                if not fut.done():
                    fut.set_result(None)


# ------------------------------------------------------------------ market --

@dataclass
class Move:
    start: datetime                        # aware
    minutes: float                         # linear over this long, then holds
    pct: float                             # total move, %
    vol_x: float = 1.0                     # volume multiplier while it runs (+ 3 min)


@dataclass
class Flow:
    start: datetime
    end: datetime
    side: str                              # "call" | "put"
    boost: float = 0.0                     # time value × (1 + boost) at full strength
    extra_per_min: int = 0                 # extra contracts per strike per minute


@dataclass
class Ticker:
    symbol: str
    px0: float
    base_vol: int                          # regular-session shares per minute
    kind: str = "stock"                    # "stock" | "etf"
    description: str = ""
    moves: list[Move] = field(default_factory=list)
    flows: list[Flow] = field(default_factory=list)
    opt_vol_per_min: int = 40              # natural contracts per strike per minute
    strike_step: float = 1.0
    noise_seed: int = 1


def _ramp(t: datetime, start: datetime, minutes: float) -> float:
    if t <= start:
        return 0.0
    if minutes <= 0:
        return 1.0
    return min(1.0, (t - start).total_seconds() / (minutes * 60.0))


def _regular(t: datetime) -> bool:
    x = t.astimezone(ET).time()
    return time(9, 30) <= x < time(16, 0)


class SimMarket:
    def __init__(self, clock: SimClock, tickers: Sequence[Ticker], day: date):
        self.clock = clock
        self.t = {x.symbol: x for x in tickers}
        self.day = day

    def price(self, sym: str, at: datetime) -> float:
        x = self.t[sym]
        f = 1.0 + sum(m.pct / 100.0 * _ramp(at, m.start, m.minutes) for m in x.moves)
        # a tiny deterministic wiggle so bars are not perfectly flat (±0.02 %)
        k = int(at.timestamp() // 60)
        wig = 0.0002 * math.sin(k * 0.7 + x.noise_seed)
        return round(x.px0 * f * (1.0 + wig), 4)

    def volume(self, sym: str, minute: datetime) -> int:
        x = self.t[sym]
        v = float(x.base_vol) * (1.0 if _regular(minute) else 0.04)
        for m in x.moves:
            if m.start - timedelta(minutes=1) < minute < m.start + timedelta(minutes=m.minutes + 3):
                v *= m.vol_x
        k = int(minute.timestamp() // 60)
        return max(1, int(v * (1.0 + 0.15 * math.sin(k * 1.3 + x.noise_seed))))

    def bars(self, sym: str, now: Optional[datetime] = None) -> list[Bar]:
        now = (now or self.clock()).astimezone(ET)
        start = datetime.combine(self.day, time(4, 0), tzinfo=ET)
        end = min(now, datetime.combine(self.day, time(20, 0), tzinfo=ET))
        out: list[Bar] = []
        m = start
        while m <= end:
            close_at = min(m + timedelta(minutes=1), now)
            o, c = self.price(sym, m), self.price(sym, close_at)
            frac = 1.0 if close_at >= m + timedelta(minutes=1) else max(
                0.05, (close_at - m).total_seconds() / 60.0)
            out.append(Bar(ts=m, open=o, high=max(o, c), low=min(o, c), close=c,
                           volume=int(self.volume(sym, m) * frac)))
            m += timedelta(minutes=1)
        return out

    # -------------------------------------------------------------- options --

    def _flow_at(self, x: Ticker, side: str, at: datetime) -> tuple[float, float]:
        """(time-value boost now, extra contracts per strike so far today)."""
        boost, extra = 0.0, 0.0
        for f in x.flows:
            if f.side != side or at <= f.start:
                continue
            span = max(60.0, (f.end - f.start).total_seconds())
            run = min((at - f.start).total_seconds(), span)
            boost = max(boost, f.boost * min(1.0, run / span * 2.0))
            extra += f.extra_per_min * run / 60.0
        return boost, extra

    def chain(self, sym: str, expiration: str) -> list[dict]:
        x = self.t[sym]
        now = self.clock()
        spot = self.price(sym, now)
        step = x.strike_step
        center = round(x.px0 / step) * step
        open_ = datetime.combine(self.day, time(9, 30), tzinfo=ET)
        mins = max(0.0, (now - open_).total_seconds() / 60.0) if _regular(now) else (
            390.0 if now.astimezone(ET).time() >= time(16, 0) else 0.0)
        rows = []
        for i in range(-12, 13):
            k = round(center + i * step, 2)
            for side in ("call", "put"):
                boost, extra = self._flow_at(x, side, now)
                intrinsic = max(0.0, spot - k) if side == "call" else max(0.0, k - spot)
                tv = spot * 0.012 * math.exp(-((k - spot) / (spot * 0.04)) ** 2) + 0.05
                mid = intrinsic + tv * (1.0 + boost)
                half = max(0.025, mid * 0.015)
                near = math.exp(-((k - spot) / (spot * 0.03)) ** 2)
                vol = int(x.opt_vol_per_min * mins * (0.3 + near) + extra * (0.3 + near))
                rows.append({"option_type": side, "strike": k, "bid": round(mid - half, 2),
                             "ask": round(mid + half, 2), "volume": vol,
                             "symbol": f"{sym}{expiration.replace('-', '')}{side[0].upper()}{k}"})
        return rows


class SimTradier:
    def __init__(self, market: SimMarket):
        self.m = market
        self.calls: dict[str, int] = {}

    def _n(self, k: str) -> None:
        self.calls[k] = self.calls.get(k, 0) + 1

    async def _get(self, path: str, params: Optional[dict] = None) -> dict:
        self._n(path)
        if path != "markets/timesales":
            return {}
        sym = str((params or {}).get("symbol") or "").upper()
        if sym not in self.m.t:
            return {"series": None}
        data = [{"time": b.ts.astimezone(ET).replace(tzinfo=None).isoformat(),
                 "open": b.open, "high": b.high, "low": b.low, "close": b.close,
                 "volume": b.volume} for b in self.m.bars(sym)]
        return {"series": {"data": data}}

    async def stock_quotes(self, symbols: list[str]) -> dict:
        self._n("quotes")
        out = {}
        for s in symbols:
            x = self.m.t.get(str(s).upper())
            if x is None:
                continue
            last = self.m.price(x.symbol, self.m.clock())
            out[x.symbol] = {"symbol": x.symbol, "last": last, "prevclose": x.px0,
                             "type": x.kind, "description": x.description or x.symbol}
        return out

    async def option_expirations(self, symbol: str) -> list[str]:
        self._n("expirations")
        d = self.m.day
        return [(d + timedelta(days=i)).isoformat() for i in (2, 9, 16)]

    async def options_chain(self, symbol: str, expiration: str, greeks: bool = False) -> list:
        self._n("chain")
        if symbol.upper() not in self.m.t:
            return []
        return self.m.chain(symbol.upper(), expiration)

    async def market_calendar(self, month: int, year: int) -> dict:
        self._n("calendar")
        raise RuntimeError("no calendar in the sim")          # → weekday fallback
