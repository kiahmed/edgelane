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
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.contracts import Bar
from app.path_a.listen.budget import BARS_MAX_AGE_S, NOW, BudgetSkipped, fresh as data_age
from app.path_a.listen.listeners.base import Emit, Health, ReadWatch, utcnow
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
#: Inside that pause ONE more item is made for a move that keeps growing (spec §18.34,
#: owner 2026-12-29): a surge bar the same way that began at least this many minutes
#: after the first item's bar and closed ``move_min_pct`` further.
PAUSE_RECHECK_GAP_MIN = 3
MAX_CATCH_UP_BARS = 10          # bars checked per poll at most (a long gap → newest 10)
IDLE_SLEEP_S = 60.0
BACKOFF_START_S = 60.0
BACKOFF_MAX_S = 600.0

FetchBars = Callable[[str, date], Awaitable[list[Bar]]]


# ------------------------------------------------------------------ pure math --

REG_OPEN_T = time(9, 30)
REG_CLOSE_T = time(16, 0)
MIN_REGULAR_BARS = 5               # from 09:30 a baseline needs this many regular bars
PRE_STAGE_BARS = 3                 # move_stages: the minutes before the news minute
HOLD_BARS = 2                      # a stock_only move must still hold on a second bar


def bar_end(b: Bar) -> datetime:
    return b.ts + timedelta(minutes=1)


def is_regular_bar(b: Bar) -> bool:
    """The bar's minute is inside 09:30–16:00 ET (half days: the tail after an early
    close has almost no volume, so the plain clock is good enough here)."""
    t = b.ts.astimezone(ET).time()
    return REG_OPEN_T <= t < REG_CLOSE_T


def session_baseline(pre: Sequence[Bar], regular: bool, before: datetime,
                     min_regular: int = MIN_REGULAR_BARS) -> tuple[Optional[float], str]:
    """The volume baseline for a bar of the given session class (review batch 4,
    MED 2): a regular-session bar is never compared with premarket bars. →
    (median volume or None, "regular" | "extended" | "too few regular bars")."""
    day = before.astimezone(ET).date()
    same = [b for b in pre if b.ts < before and b.ts.astimezone(ET).date() == day
            and is_regular_bar(b) == regular]
    if regular and len(same) < min_regular:
        return None, "too few regular bars"
    local = baseline_volume(same, before)
    if local is None:
        return None, "regular" if regular else "extended"
    # the lower of the recent median and the session's median so far: news landing
    # inside a move that is already running (a feud escalating post by post) is
    # judged against the session, not against the move's own inflated volume
    # (replay 2025-06-05: "Without me…" at 12:46 read 2.2× of a 40-minute selloff)
    whole = statistics.median([b.volume for b in same])
    return min(local, float(whole)), "regular" if regular else "extended"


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
    base, _kind = session_baseline(bars[:-1], is_regular_bar(last),
                                   last.ts + timedelta(seconds=1))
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
            "rel_volume": round(rel, 2), "bar": last, "move_from": bars[-MOVE_BARS].ts}


def pause_recheck(first: Optional[Mapping], hit: Mapping, s: Any) -> Optional[float]:
    """A surge bar (``hit``) inside the pause that ``first`` started: how much further
    the close has gone the same way, in percent — or None when no second item is due:
    the switch is off, the pause already had its look, the surge points the other way,
    its bar began less than ``PAUSE_RECHECK_GAP_MIN`` after the first item's, or it has
    not gone ``move_min_pct`` further. Pure; never raises."""
    try:
        if first is None or first.get("rechecked") or not getattr(s, "pause_recheck", False):
            return None
        bar, d = hit["bar"], hit["direction"]
        if d != first["direction"] or d not in ("up", "down"):
            return None
        if bar.ts - first["ts"] < timedelta(minutes=PAUSE_RECHECK_GAP_MIN):
            return None
        ref = float(first["close"])
        if ref <= 0:
            return None
        grown = (float(bar.close) / ref - 1.0) * 100.0 * (1.0 if d == "up" else -1.0)
        return round(grown, 3) if grown >= float(s.move_min_pct) else None
    except Exception:                                             # noqa: BLE001
        return None


def move_stages(bars: Sequence[Bar], since: datetime, direction: Optional[str], *,
                min_regular: int = MIN_REGULAR_BARS) -> dict:
    """Record only (owner, 2026-12-22): how much of a move was already there when the
    news came out — a source can be late, and then part of the move sits before it.
    Two stages around the news minute (the minute containing ``since``); the third,
    the minutes after, is the grader's follow-ups:

    - ``before``: the ``PRE_STAGE_BARS`` (3) minutes before the news minute — the move
      from the close before them to the last close before the news minute, and their
      biggest 1-min volume vs the baseline before them;
    - ``at``: the news minute's own bar — its close vs the last close before it, and
      its volume vs the baseline before it (absent until that bar exists).

    Moves are in percent, signed so that positive = the way of ``direction`` (up when
    there is none). ``vol_x`` is None without a fair baseline. {} with too few bars."""
    floor = since.replace(second=0, microsecond=0)
    pre = [b for b in bars if b.ts < floor]
    if len(pre) < PRE_STAGE_BARS + 1:
        return {}
    k = -1.0 if direction == "down" else 1.0
    run, earlier = pre[-PRE_STAGE_BARS:], pre[:-PRE_STAGE_BARS]
    ref3, ref = earlier[-1].close, pre[-1].close
    if ref3 <= 0 or ref <= 0:
        return {}

    def vol_x(volume: float, before: Sequence[Bar], bar: Bar) -> Optional[float]:
        base, _ = session_baseline(before, is_regular_bar(bar), bar.ts, min_regular)
        return round(volume / max(base, 1.0), 2) if base is not None else None

    top = max(run, key=lambda b: b.volume)
    out: dict = {"before": {"minutes": PRE_STAGE_BARS,
                            "move_pct": round(k * (ref / ref3 - 1.0) * 100.0, 3),
                            "vol_x": vol_x(top.volume, earlier, run[0])}}
    at = next((b for b in bars if b.ts == floor), None)
    if at is not None:
        out["at"] = {"move_pct": round(k * (at.close / ref - 1.0) * 100.0, 3),
                     "vol_x": vol_x(at.volume, pre, at)}
    return out


def stock_confirms(bars: Sequence[Bar], since: datetime, direction: Optional[str],
                   surge_x: float, move_min_pct: float, *,
                   min_regular: int = MIN_REGULAR_BARS) -> tuple[bool, str, dict]:
    """§18.5 step 4. Bars from the minute containing ``since`` onward vs the bars
    before: the biggest 1-min volume ≥ ``surge_x`` × the pre-item baseline AND the
    latest close moved ≥ ``move_min_pct`` in ``direction`` vs the last close before
    the item. → (ok, reason, data).

    The baseline is the surge bar's own session (``session_baseline``). A regular
    surge bar with fewer than ``min_regular`` regular bars before the item (news
    just before / after 09:30) has no fair volume baseline — the opening bar dwarfs
    any premarket one — so the volume test is not judged and the move must be twice
    ``move_min_pct`` (``data.baseline = "open"``); stock_only never fires on that."""
    if direction not in ("up", "down"):
        return False, "no direction to confirm", {}
    floor = since.replace(second=0, microsecond=0)
    pre = [b for b in bars if b.ts < floor]
    post = [b for b in bars if b.ts >= floor]
    if len(pre) < 1 or baseline_volume(pre, floor) is None:
        return False, "not enough bars before the item", {"pre_bars": len(pre)}
    if not post:
        return False, "no bars since the item", {"pre_bars": len(pre)}
    top = max(post, key=lambda b: b.volume)
    base, kind = session_baseline(pre, is_regular_bar(top), floor, min_regular)
    ref = pre[-1].close
    max_vol = top.volume
    move = (post[-1].close / ref - 1.0) * 100.0 if ref > 0 else 0.0
    signed = move if direction == "up" else -move
    data = {"max_vol": max_vol, "ref_close": ref, "last_close": post[-1].close,
            "move_pct": round(move, 3), "post_bars": len(post)}
    fails = []
    if base is None:
        data["baseline"] = "open"
        need = 2.0 * move_min_pct
        if signed < need:
            fails.append(f"move {move:+.2f}% not ≥ {need:g}% {direction} "
                         f"(no regular-session volume baseline yet)")
        if fails:
            return False, "; ".join(fails), data
        return True, f"move {move:+.2f}% (volume not judged: no regular baseline)", data
    surge = max_vol / max(base, 1.0)
    data.update({"baseline_vol": round(base, 1), "surge_x": round(surge, 2),
                 "baseline": kind})
    if surge < surge_x:
        fails.append(f"volume {surge:.1f}× < {surge_x:g}×")
    if signed < move_min_pct:
        fails.append(f"move {move:+.2f}% not ≥ {move_min_pct:g}% {direction}")
    if fails:
        return False, "; ".join(fails), data
    return True, f"volume {surge:.1f}×, move {move:+.2f}%", data


def big_confirm(bars: Sequence[Bar], since: datetime, direction: Optional[str],
                now: datetime, *, volume_x: float, move_pct: float, pre_volume_x: float,
                pre_move_pct: float, min_shares: float, min_dollars: float,
                min_regular: int = MIN_REGULAR_BARS,
                ref_close: Optional[float] = None) -> tuple[bool, str, dict]:
    """The stock_only gate (review batch 4, MED 2) — a move big enough to fire
    without the options read. All must hold, on FINISHED bars only:

    - at least ``HOLD_BARS`` finished bars since the item;
    - the biggest-volume one (the surge bar) has volume ≥ ``volume_x`` × its own
      session's baseline (``session_baseline``; a regular bar needs ``min_regular``
      regular bars before the item) AND ≥ ``min_shares`` shares AND ≥
      ``min_dollars`` in dollar volume;
    - the move vs the last close before the item is ≥ ``move_pct`` in ``direction``
      on the last finished bar AND on the one before it (still holding);
    - a premarket / after-hours surge bar uses ``pre_volume_x`` / ``pre_move_pct``.

    ``ref_close`` overrides the reference close (the off-hours hold: the last close
    before the item, when today's bars hold none). With it, a missing baseline
    skips the volume ratio (the floors still apply). → (ok, reason, data)."""
    if direction not in ("up", "down"):
        return False, "no direction", {}
    floor = since.replace(second=0, microsecond=0)
    done = finished_bars(bars, now)
    pre = [b for b in done if b.ts < floor]
    post = [b for b in done if b.ts >= floor]
    if len(post) < HOLD_BARS:
        return False, "waiting for finished bars", {"post_bars": len(post)}
    ref = ref_close if ref_close else (pre[-1].close if pre else None)
    if not ref or ref <= 0:
        return False, "no close before the item", {}
    top = max(post, key=lambda b: b.volume)
    regular = is_regular_bar(top)
    vx, mp = (volume_x, move_pct) if regular else (pre_volume_x, pre_move_pct)
    base, kind = session_baseline(pre, regular, floor, min_regular)
    k = 1.0 if direction == "up" else -1.0
    m_last = (post[-1].close / ref - 1.0) * 100.0
    m_prev = (post[-2].close / ref - 1.0) * 100.0
    dollars = top.volume * top.close
    data = {"surge_vol": top.volume, "surge_dollars": round(dollars), "ref_close": ref,
            "move_pct": round(m_last, 3), "prev_move_pct": round(m_prev, 3),
            "session": "regular" if regular else "extended", "need_x": vx, "need_pct": mp}
    fails = []
    if base is None:
        if ref_close is None or kind == "too few regular bars":
            return False, f"no {'regular-session ' if regular else ''}volume baseline", data
    else:
        x = top.volume / max(base, 1.0)
        data.update({"baseline_vol": round(base, 1), "surge_x": round(x, 2)})
        if x < vx:
            fails.append(f"volume {x:.1f}× < {vx:g}×")
    if top.volume < min_shares:
        fails.append(f"{top.volume:,} shares < {min_shares:,.0f}")
    if dollars < min_dollars:
        fails.append(f"${dollars:,.0f} < ${min_dollars:,.0f}")
    if k * m_last < mp or k * m_prev < mp:
        fails.append(f"move {m_prev:+.2f}% → {m_last:+.2f}% not holding ≥ {mp:g}% {direction}")
    if fails:
        return False, "; ".join(fails), data
    return True, (f"big: {data.get('surge_x', '–')}× on {top.volume:,} shares, "
                  f"move {m_last:+.2f}% holding"), data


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

def bars_max_age(now: datetime) -> float:
    """How old a shared copy of the 1-min bars may be for a routine poll: read since
    the current minute began (so the last finished bar is whole), 1 s to 55 s."""
    into = now.second + now.microsecond / 1e6
    return min(BARS_MAX_AGE_S, max(1.0, into))


class TapePoller:
    name = "tape"

    def __init__(self, fetch: FetchBars, *,
                 settings: Callable[[], ListenSettings] = lambda: LISTEN_DEFAULTS,
                 calendar: Any = None,
                 clock: Callable[[], datetime] = utcnow,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 monotonic: Callable[[], float] = _time.monotonic,
                 focus: Optional[Callable[[], Sequence[str]]] = None):
        self._fetch = fetch
        # Tiers (review MED, batch 4+5): focus names (live story / news today, RQ,
        # desk on-demand) every cycle; the rest every ``tape_slow_poll_s``.
        self._focus = focus
        self._cycle = 0
        self._settings = settings
        self._calendar = calendar
        self._clock = clock
        self._sleep = sleep
        self._mono = monotonic
        self._symbols: tuple[str, ...] = ()
        self._bars: dict[str, list[Bar]] = {}
        self._day: Optional[date] = None
        self._last_emit: dict[str, datetime] = {}       # ticker → bar time of last tape item
        # ticker → the item that started its pause: {key, ts, close, direction, rechecked}
        self._pause: dict[str, dict] = {}
        self._emitted: set[str] = set()
        self._checked_to: dict[str, datetime] = {}      # ticker → newest bar checked
        self._backoff_until = 0.0
        self._backoff_s = BACKOFF_START_S
        self._sem = asyncio.Semaphore(MAX_CONCURRENCY)
        self.calls = 0
        self._health = Health()
        self._reads = ReadWatch(monotonic)              # are the price reads failing?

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
            self._pause.clear()
            self._emitted.clear()
            self._checked_to.clear()
        return d

    async def run(self, emit: Emit) -> None:
        self._health.set("starting")
        while True:
            try:
                now = self._clock()
                if not await self._active(now):
                    self._reads.rest()
                    self._health.set("up", "outside 04:00–20:00 ET / not a trading day")
                    await self._sleep(IDLE_SLEEP_S)
                    continue
                wait = self._backoff_until - self._mono()
                if wait > 0:
                    self._health.set("down", f"rate-limited — backing off {wait:.0f}s")
                    await self._sleep(min(wait, IDLE_SLEEP_S))
                    continue
                if not self._symbols:
                    self._reads.rest()
                    self._health.set("up", "no tickers")
                    await self._sleep(IDLE_SLEEP_S)
                    continue
                self._reads.mark(self._health)      # "up" only while the reads work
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

    def cycle_symbols(self, interval: float) -> tuple[str, ...]:
        """This cycle's tickers: every focus name, plus the slice of the rest whose
        turn it is (each non-focus name once per ``tape_slow_poll_s``)."""
        syms = self._symbols
        if self._focus is None:
            return syms
        try:
            want = {str(t).upper() for t in (self._focus() or ())}
        except Exception:                                         # noqa: BLE001
            return syms
        fast = [t for t in syms if t in want]
        slow = [t for t in syms if t not in want]
        n = max(1, int(round(float(self._settings().tape_slow_poll_s) / max(1.0, interval))))
        turn = self._cycle % n
        return tuple(fast + [t for i, t in enumerate(slow) if i % n == turn])

    async def poll_cycle(self, emit: Emit, interval: float) -> None:
        """One pass over this cycle's tickers, request starts spread across ``interval``."""
        day = self._roll_day(self._clock())
        syms = self.cycle_symbols(interval)
        self._cycle += 1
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

    async def refresh_bars(self, sym: str) -> bool:
        """One price read for ``sym`` (grading follow-ups after the listening window
        closed): today's bars into the cache — nothing is checked or emitted. → read?"""
        sym = sym.upper()
        day = self._roll_day(self._clock())
        try:
            self.calls += 1
            with data_age(NOW):                   # asked for on purpose: read it now
                bars = await self._fetch(sym, day)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a.listen tape: price read %s failed: %s", sym, type(e).__name__)
            return False
        if bars:
            self._bars[sym] = list(bars)
        return bool(bars)

    async def _poll_one(self, sym: str, day: date, emit: Emit) -> None:
        try:
            self.calls += 1
            # Shared bars are fine, but only a copy read after the last minute ended:
            # an older one holds that minute half-formed, and it would be checked as
            # finished with part of its volume (review 2026-12-23, MED 2).
            with data_age(bars_max_age(self._clock())):
                bars = await self._fetch(sym, day)
            self._backoff_s = BACKOFF_START_S
        except asyncio.CancelledError:
            raise
        except BudgetSkipped:
            return                               # the shared budget said not now
        except Exception as e:                                    # noqa: BLE001
            self._reads.failed("429" if _is_rate_limit(e) is not None else type(e).__name__)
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
        self._reads.ok()
        if bars:
            self._bars[sym] = list(bars)
        await self._check(sym, emit)

    async def _check(self, sym: str, emit: Emit) -> None:
        """Every finished bar since this ticker's last check (review batch 6, MED 2: a
        slow-tier name polled every 120 s otherwise skipped every other bar). The
        first check of a ticker today looks at the newest finished bar only."""
        now = self._clock()
        s = self._settings()
        done = finished_bars(self._bars.get(sym, ()), now)
        if not done:
            return
        last = self._checked_to.get(sym)
        idx = [i for i, b in enumerate(done) if last is None or b.ts > last]
        if last is None:
            idx = idx[-1:]
        self._checked_to[sym] = done[-1].ts
        for i in idx[-MAX_CATCH_UP_BARS:]:
            hit = detect_surge(done[:i + 1], s.volume_surge_x, s.move_min_pct)
            if hit is not None:
                await self._emit_hit(sym, hit, now, emit)

    async def _emit_hit(self, sym: str, hit: dict, now: datetime, emit: Emit) -> None:
        bar: Bar = hit["bar"]
        key = f"tape-{sym}-{bar.ts.astimezone(ET).strftime('%Y%m%d%H%M')}"
        last = self._last_emit.get(sym)
        if key in self._emitted:
            return
        again: dict = {}
        if last is not None and bar.ts - last < timedelta(minutes=TAPE_COOLDOWN_MIN):
            # inside the pause: silent, except ONE look at a move that keeps growing
            first = self._pause.get(sym)
            grown = pause_recheck(first, hit, self._settings())
            if grown is None:
                return
            first["rechecked"] = True               # the pause itself is not restarted
            again = {"recheck_of": first["key"], "grown_pct": grown,
                     "since_first_min": int((bar.ts - first["ts"]).total_seconds() // 60)}
        else:
            self._last_emit[sym] = bar.ts
            self._pause[sym] = {"key": key, "ts": bar.ts, "close": float(bar.close),
                                "direction": hit["direction"], "rechecked": False}
        self._emitted.add(key)
        headline = f"{sym} {hit['ret_pct']:+.1f}% on {hit['rel_volume']:.1f}× volume"
        if again:
            k = 1.0 if hit["direction"] == "up" else -1.0
            headline += (f" — still {'rising' if k > 0 else 'falling'}, "
                         f"{k * again['grown_pct']:+.1f}% since "
                         f"{self._pause[sym]['ts'].astimezone(ET).strftime('%H:%M')}")
        item = RawItem(
            platform="tape", item_key=key,
            headline=headline,
            # "published" = where the move STARTED (the first bar of the move window):
            # the gate then measures the surge itself, not only what follows it — a
            # volume-led move is confirmed by its own bars (replay 2025-06-05: TSLA
            # −1 % on 6× at 12:02 was "+0.02 % since", i.e. measured after the fact)
            heard_at=now, published_at=hit["move_from"].astimezone(timezone.utc),
            symbols=(sym,),
            meta={"direction": hit["direction"], "ret_pct": hit["ret_pct"],
                  "rel_volume": hit["rel_volume"], "bar_ts": bar.ts.isoformat(),
                  "surge_end": bar_end(bar).astimezone(timezone.utc).isoformat(), **again})
        self._health.item(now)
        try:
            await emit(item)
        except Exception as e:                                    # noqa: BLE001
            self._health.error(f"emit: {type(e).__name__}")
