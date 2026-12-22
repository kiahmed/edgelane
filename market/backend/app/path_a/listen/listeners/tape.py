"""The tape ear: Tradier 1-min bars per watched ticker (spec §18.2 last row, §18.5 step 4).

``TapePoller`` is two things at once:

- a **Listener** (``name="tape"``): every ``tape_poll_s`` (``tape_quiet_poll_s`` inside
  07:00–09:30 ET — Path B's busy window, C4) it re-reads today's 1-min bars
  (``markets/timesales``, ``session_filter=all``, 04:00–20:00 ET) for every watched
  ticker and emits a ``platform="tape"`` item when the newest *finished* bar is a
  volume surge with a real move and no news has been heard yet (the analyst decides
  that). At most one tape item per ticker per ``TAPE_COOLDOWN_MIN``.
- a **TapeSource** (``ports.TapeSource``) the analyst and the grader read: today's bars
  and the last price.

Requests are spread over the interval (never a burst), at most ``MAX_CONCURRENCY`` in
flight; a 429 backs the whole poller off (doubling, capped). Polls only 04:00–20:00 ET
on trading days (Tradier's calendar through ``loop.TradingCalendar`` when one is
injected; weekdays otherwise).

Pure helpers (``finished_bars``, ``detect_surge``, ``stock_confirms``,
``baseline_volume``) carry the math so it tests without a clock or a network.
"""
from __future__ import annotations

import asyncio
import logging
import statistics
import time as _time
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.contracts import Bar
from app.path_a.listen.listeners.base import Emit, Health, utcnow
from app.path_a.listen.models import RawItem, Targets
from app.path_a.listen.settings import DEFAULTS as LISTEN_DEFAULTS, ListenSettings

log = logging.getLogger("edgelane.path_a.listen.tape")
ET = ZoneInfo("America/New_York")

SESSION_START = time(4, 0)
SESSION_END = time(20, 0)
QUIET_START = time(7, 0)            # C4: Path B's busiest Tradier window
QUIET_END = time(9, 30)
MAX_CONCURRENCY = 2
BASELINE_BARS = 20                  # median volume of the bars before = the baseline
MIN_BASELINE_BARS = 5               # fewer bars before than this → no baseline
MOVE_BARS = 3                       # tape trigger: move over the last N finished bars
TAPE_COOLDOWN_MIN = 15
IDLE_SLEEP_S = 60.0
BACKOFF_START_S = 60.0
BACKOFF_MAX_S = 600.0

FetchBars = Callable[[str, date], Awaitable[list[Bar]]]


# ------------------------------------------------------------------ pure math --

def bar_end(b: Bar) -> datetime:
    return b.ts + timedelta(minutes=1)


def finished_bars(bars: Sequence[Bar], now: datetime) -> list[Bar]:
    """Bars whose minute has ended by ``now`` (the in-progress bar is dropped)."""
    return [b for b in bars if bar_end(b) <= now]


def baseline_volume(bars: Sequence[Bar], before: datetime,
                    n: int = BASELINE_BARS) -> Optional[float]:
    """Median 1-min volume of the last ``n`` bars that started before ``before``
    (None with fewer than ``MIN_BASELINE_BARS``)."""
    prior = [b for b in bars if b.ts < before][-n:]
    if len(prior) < MIN_BASELINE_BARS:
        return None
    return float(statistics.median(b.volume for b in prior))


def detect_surge(bars: Sequence[Bar], surge_x: float, move_min_pct: float) -> Optional[dict]:
    """The newest bar of ``bars`` (finished bars, oldest first) vs the bars before it:
    volume ≥ ``surge_x`` × the median of the prior ``BASELINE_BARS`` AND |close move over
    the last ``MOVE_BARS`` bars| ≥ ``move_min_pct`` → {direction, ret_pct, rel_volume,
    bar}; else None."""
    if len(bars) < MOVE_BARS + 1:
        return None
    last = bars[-1]
    base = baseline_volume(bars[:-1], last.ts + timedelta(seconds=1))
    if base is None:
        return None
    rel = last.volume / max(base, 1.0)
    ref = bars[-1 - MOVE_BARS].close
    if ref <= 0:
        return None
    ret = (last.close / ref - 1.0) * 100.0
    if rel < surge_x or abs(ret) < move_min_pct:
        return None
    return {"direction": "up" if ret > 0 else "down", "ret_pct": round(ret, 3),
            "rel_volume": round(rel, 2), "bar": last}


def stock_confirms(bars: Sequence[Bar], since: datetime, direction: Optional[str],
                   surge_x: float, move_min_pct: float) -> tuple[bool, str, dict]:
    """§18.5 step 4. Bars from the minute containing ``since`` onward vs the bars
    before: the biggest 1-min volume ≥ ``surge_x`` × the pre-item baseline AND the
    latest close moved ≥ ``move_min_pct`` in ``direction`` vs the last close before
    the item. → (ok, reason, data)."""
    if direction not in ("up", "down"):
        return False, "no direction to confirm", {}
    floor = since.replace(second=0, microsecond=0)
    pre = [b for b in bars if b.ts < floor]
    post = [b for b in bars if b.ts >= floor]
    base = baseline_volume(pre, floor)
    if base is None:
        return False, "not enough bars before the item", {"pre_bars": len(pre)}
    if not post:
        return False, "no bars since the item", {"baseline_vol": base}
    ref = pre[-1].close
    max_vol = max(b.volume for b in post)
    surge = max_vol / max(base, 1.0)
    move = (post[-1].close / ref - 1.0) * 100.0 if ref > 0 else 0.0
    signed = move if direction == "up" else -move
    data = {"baseline_vol": round(base, 1), "max_vol": max_vol, "surge_x": round(surge, 2),
            "ref_close": ref, "last_close": post[-1].close, "move_pct": round(move, 3),
            "post_bars": len(post)}
    fails = []
    if surge < surge_x:
        fails.append(f"volume {surge:.1f}× < {surge_x:g}×")
    if signed < move_min_pct:
        fails.append(f"move {move:+.2f}% not ≥ {move_min_pct:g}% {direction}")
    if fails:
        return False, "; ".join(fails), data
    return True, f"volume {surge:.1f}×, move {move:+.2f}%", data


# ------------------------------------------------------------------ Tradier adapter --

def timesales_fetcher(client: Any) -> FetchBars:
    """``(symbol, day) → today's 1-min bars`` over the backend's TradierClient generic
    ``_get`` (no new client method). A client without ``_get`` (the mock) → no bars."""
    from app.path_a.lab.sources.tradier_bars import parse_timesales

    async def fetch(symbol: str, day: date) -> list[Bar]:
        get = getattr(client, "_get", None)
        if get is None:
            return []
        j = await get("markets/timesales", {
            "symbol": symbol, "interval": "1min",
            "start": f"{day.isoformat()} 04:00", "end": f"{day.isoformat()} 20:00",
            "session_filter": "all"})
        return parse_timesales(j)
    return fetch


def _is_rate_limit(e: BaseException) -> Optional[float]:
    """A Tradier 429 → its retry-after seconds (0 when unknown); anything else → None."""
    if type(e).__name__ == "TradierRateLimitError" or "429" in str(e):
        ra = getattr(e, "retry_after_sec", None)
        try:
            return float(ra) if ra else 0.0
        except (TypeError, ValueError):
            return 0.0
    return None


# ------------------------------------------------------------------ the poller --

class TapePoller:
    name = "tape"

    def __init__(self, fetch: FetchBars, *,
                 settings: Callable[[], ListenSettings] = lambda: LISTEN_DEFAULTS,
                 calendar: Any = None,
                 clock: Callable[[], datetime] = utcnow,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 monotonic: Callable[[], float] = _time.monotonic):
        self._fetch = fetch
        self._settings = settings
        self._calendar = calendar
        self._clock = clock
        self._sleep = sleep
        self._mono = monotonic
        self._symbols: tuple[str, ...] = ()
        self._bars: dict[str, list[Bar]] = {}
        self._day: Optional[date] = None
        self._last_emit: dict[str, datetime] = {}       # ticker → bar time of last tape item
        self._emitted: set[str] = set()
        self._backoff_until = 0.0
        self._backoff_s = BACKOFF_START_S
        self._sem = asyncio.Semaphore(MAX_CONCURRENCY)
        self.calls = 0
        self._health = Health()

    # ---------------------------------------------------------------- Listener --

    def set_targets(self, targets: Targets) -> None:
        self._symbols = tuple(sorted(targets.symbols))

    def health(self) -> dict:
        d = self._health.as_dict()
        d.update({"tickers": len(self._symbols), "calls": self.calls,
                  "backoff_s": max(0.0, round(self._backoff_until - self._mono(), 1))})
        return d

    # -------------------------------------------------------------- TapeSource --

    def bars(self, ticker: str) -> Sequence[Bar]:
        return list(self._bars.get(ticker.upper(), ()))

    def last_price(self, ticker: str) -> Optional[float]:
        b = self._bars.get(ticker.upper())
        return b[-1].close if b else None

    # ------------------------------------------------------------------- loop --

    async def _active(self, now: datetime) -> bool:
        et = now.astimezone(ET)
        if not (SESSION_START <= et.time() < SESSION_END):
            return False
        if self._calendar is None:
            return et.weekday() < 5
        try:
            from app.path_a.settings import DEFAULTS as PA_DEFAULTS
            sess = await self._calendar.session(et.date(), PA_DEFAULTS)
            return bool(sess.trading)
        except Exception:                                         # noqa: BLE001
            return et.weekday() < 5

    def interval_s(self, now: datetime) -> float:
        s = self._settings()
        t = now.astimezone(ET).time()
        return float(s.tape_quiet_poll_s if QUIET_START <= t < QUIET_END else s.tape_poll_s)

    def _roll_day(self, now: datetime) -> date:
        d = now.astimezone(ET).date()
        if d != self._day:
            self._day = d
            self._bars.clear()
            self._last_emit.clear()
            self._emitted.clear()
        return d

    async def run(self, emit: Emit) -> None:
        self._health.set("starting")
        while True:
            try:
                now = self._clock()
                if not await self._active(now):
                    self._health.set("up", "outside 04:00–20:00 ET / not a trading day")
                    await self._sleep(IDLE_SLEEP_S)
                    continue
                wait = self._backoff_until - self._mono()
                if wait > 0:
                    self._health.set("down", f"rate-limited — backing off {wait:.0f}s")
                    await self._sleep(min(wait, IDLE_SLEEP_S))
                    continue
                if not self._symbols:
                    self._health.set("up", "no tickers")
                    await self._sleep(IDLE_SLEEP_S)
                    continue
                self._health.set("up", "")
                start = self._mono()
                interval = self.interval_s(now)
                await self.poll_cycle(emit, interval)
                rest = interval - (self._mono() - start)
                if rest > 0:
                    await self._sleep(rest)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self._health.error(f"{type(e).__name__}")
                log.warning("path_a.listen tape: cycle failed: %s", type(e).__name__)
                await self._sleep(IDLE_SLEEP_S)

    async def poll_cycle(self, emit: Emit, interval: float) -> None:
        """One pass over every ticker, request starts spread across ``interval``."""
        day = self._roll_day(self._clock())
        syms = self._symbols
        gap = interval / max(1, len(syms)) * 0.9
        tasks = []
        for i, sym in enumerate(syms):
            if i:
                await self._sleep(gap)
            if self._backoff_until > self._mono():
                break
            await self._sem.acquire()
            tasks.append(asyncio.create_task(self._poll_one(sym, day, emit)))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _poll_one(self, sym: str, day: date, emit: Emit) -> None:
        try:
            self.calls += 1
            bars = await self._fetch(sym, day)
            self._backoff_s = BACKOFF_START_S
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            ra = _is_rate_limit(e)
            if ra is not None:
                wait = max(ra, self._backoff_s)
                self._backoff_until = self._mono() + wait
                self._backoff_s = min(self._backoff_s * 2, BACKOFF_MAX_S)
                self._health.error(f"429 — backing off {wait:.0f}s")
            else:
                self._health.error(f"{sym}: {type(e).__name__}")
            return
        finally:
            self._sem.release()
        if bars:
            self._bars[sym] = list(bars)
        await self._check(sym, emit)

    async def _check(self, sym: str, emit: Emit) -> None:
        now = self._clock()
        s = self._settings()
        done = finished_bars(self._bars.get(sym, ()), now)
        hit = detect_surge(done, s.volume_surge_x, s.move_min_pct)
        if hit is None:
            return
        bar: Bar = hit["bar"]
        key = f"tape-{sym}-{bar.ts.astimezone(ET).strftime('%Y%m%d%H%M')}"
        last = self._last_emit.get(sym)
        if key in self._emitted or (last is not None
                                    and bar.ts - last < timedelta(minutes=TAPE_COOLDOWN_MIN)):
            return
        self._emitted.add(key)
        self._last_emit[sym] = bar.ts
        item = RawItem(
            platform="tape", item_key=key,
            headline=f"{sym} {hit['ret_pct']:+.1f}% on {hit['rel_volume']:.1f}× volume",
            heard_at=now, published_at=bar_end(bar).astimezone(timezone.utc),
            symbols=(sym,),
            meta={"direction": hit["direction"], "ret_pct": hit["ret_pct"],
                  "rel_volume": hit["rel_volume"], "bar_ts": bar.ts.isoformat()})
        self._health.item(now)
        try:
            await emit(item)
        except Exception as e:                                    # noqa: BLE001
            self._health.error(f"emit: {type(e).__name__}")
