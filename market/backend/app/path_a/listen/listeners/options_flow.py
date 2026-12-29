"""The options-first ear — the reverse analysis (owner, 2026-12-22).

Sometimes the options market moves before the stock and before any public news: a
burst of near-the-money call (or put) buying with rising premiums while the stock
has not moved yet. This listener watches for exactly that and emits a RawItem
(platform ``"options"``) that runs through the same analyst flow as a tape item:

- the analyst first asks the grounded ``why`` for a public reason → found: the item
  continues like any news (stock step, options step, tiers);
- no reason → the stock is still watched for ``confirm_window_s``; a break in the
  flow's direction → ``would_trade`` with tier ``flow_lead``; else ``unconfirmed``.

Polling (light on Tradier on purpose):

- regular hours only (09:30–16:00 ET weekdays — never in Path B's 07:00–09:30
  window, C4);
- every ``flow_poll_s`` (default 180 s) at most ``flow_max_tickers`` (default 12)
  tickers: the service's *focus* set — tickers with news or a live story today, then
  the RQ tickers (review batch 4, LOW 4); without a focus (tests) it rotates through
  the watched set; request starts spread over the interval; concurrency 1
  (``OptionsWatch``'s own lock); calls go through the shared Tradier budget at
  priority ``flow`` — the first to be skipped under load;
- snapshots come from ``OptionsWatch.snapshot_shared`` — a snapshot any reader took
  in the last 60 s is reused, so a ticker is never read twice within a minute — and
  are handed back to it as baselines.

Unusual activity on one side (calls = up, puts = down), against the previous
snapshot of the same ticker, same expiration and ET day — all must hold:

- the side's volume delta, scaled to one reference interval (``FLOW_REF_S``, 180 s —
  NOT the pace: the pace can be changed on the page in mid-session, and a delta
  scaled to the new pace is not comparable with the day's history scaled to the old
  one, nor with the contracts floor), is ≥ ``flow_volume_x`` × max(median of that
  side's earlier deltas today, ``flow_min_contracts``), with at least
  ``MIN_HISTORY`` earlier deltas (the opening burst never counts);
- the side's average mid rose ≥ ``flow_premium_pct`` %;
- the stock (snapshot spot) has NOT yet moved ``move_min_pct`` that way;
- the other side did not spike too (both at once = a volatility event, no direction).

At most one item per ticker per ``flow_cooldown_min``. Item key
``flow-{TICKER}-{YYYYMMDDHHMM}`` (ET minute).
"""
from __future__ import annotations

import asyncio
import logging
import statistics
import time as _time
from collections import deque
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.listen.budget import BudgetSkipped, priority
from app.path_a.listen.hours import options_gate
from app.path_a.listen.listeners.base import Emit, Health, ReadWatch, utcnow
from app.path_a.listen.models import RawItem, Targets
from app.path_a.listen.ports import OptionLeg, OptionSnap
from app.path_a.listen.settings import DEFAULTS as LISTEN_DEFAULTS, ListenSettings

log = logging.getLogger("edgelane.path_a.listen.options_flow")
ET = ZoneInfo("America/New_York")

IDLE_SLEEP_S = 60.0
SHARE_MAX_AGE_S = 60.0
MIN_HISTORY = 2
HISTORY_KEEP = 20


def mid_change_pct(old: OptionLeg, new: OptionLeg) -> Optional[float]:
    from app.path_a.listen.market import mid_change_pct as f
    return f(old, new)


def _regular(now: datetime) -> bool:
    from app.path_a.listen.market import is_regular_hours
    return is_regular_hours(now)


def _side_delta(old: Sequence[OptionLeg], new: Sequence[OptionLeg]) -> tuple[int, Optional[float]]:
    """(volume increase, average mid change %) over the strikes in both snapshots."""
    omap = {x.strike: x for x in old}
    dv, chg = 0, []
    for leg in new:
        o = omap.get(leg.strike)
        if o is None:
            continue
        dv += max(0, leg.volume - o.volume)
        c = mid_change_pct(o, leg)              # ≥ $0.20 mid, beyond the spread (LOW 5)
        if c is not None:
            chg.append(c)
    return dv, (sum(chg) / len(chg) if chg else None)


#: Volume deltas are compared per this many seconds — the default pace, so nothing
#: changes at the default. ``flow_min_contracts`` is contracts per this interval.
FLOW_REF_S = 180.0


def detect_flow(prev: OptionSnap, now: OptionSnap, history: dict[str, Sequence[float]],
                s: ListenSettings) -> tuple[Optional[dict], dict[str, float]]:
    """Pure rule. → (hit or None, this interval's scaled deltas per side).

    ``history`` = earlier scaled deltas per side ("calls" / "puts") today."""
    elapsed = (now.at - prev.at).total_seconds()
    if elapsed <= 0 or prev.expiration != now.expiration:
        return None, {}
    if prev.at.astimezone(ET).date() != now.at.astimezone(ET).date():
        return None, {}
    scale = FLOW_REF_S / elapsed                # per reference interval, whatever the pace
    sides: dict[str, dict] = {}
    deltas: dict[str, float] = {}
    for name, a, b in (("calls", prev.calls, now.calls), ("puts", prev.puts, now.puts)):
        dv, mid = _side_delta(a, b)
        scaled = dv * scale
        deltas[name] = scaled
        past = list(history.get(name, ()))
        base = max(statistics.median(past) if past else 0.0, float(s.flow_min_contracts))
        sides[name] = {"vol_delta": dv, "scaled": scaled, "base": base, "mid_pct": mid,
                       "history": len(past),
                       "spike": len(past) >= MIN_HISTORY and scaled >= s.flow_volume_x * base}
    move = (now.spot / prev.spot - 1.0) * 100.0 if prev.spot > 0 else 0.0
    hits = [n for n, d in sides.items() if d["spike"]
            and d["mid_pct"] is not None and d["mid_pct"] >= s.flow_premium_pct]
    if len(hits) != 1 or (sides["calls"]["spike"] and sides["puts"]["spike"]):
        return None, deltas
    side = hits[0]
    direction = "up" if side == "calls" else "down"
    signed = move if direction == "up" else -move
    if signed >= s.move_min_pct:
        return None, deltas                     # the stock already moved — tape's job
    d = sides[side]
    return {"side": side, "direction": direction, "vol_delta": d["vol_delta"],
            "vol_x": round(d["scaled"] / max(d["base"], 1.0), 1),
            "premium_pct": round(d["mid_pct"], 1), "spot_move_pct": round(move, 3),
            "expiration": now.expiration, "elapsed_s": round(elapsed, 1)}, deltas


class OptionsFlowListener:
    name = "options_flow"

    def __init__(self, options: Any, *,
                 settings: Callable[[], ListenSettings] = lambda: LISTEN_DEFAULTS,
                 clock: Callable[[], datetime] = utcnow,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 monotonic: Callable[[], float] = _time.monotonic,
                 is_regular: Callable[[datetime], bool] = _regular,
                 focus: Optional[Callable[[], Sequence[str]]] = None):
        self._options = options                         # market.OptionsWatch
        self._focus = focus
        self._settings = settings
        self._clock = clock
        self._sleep = sleep
        self._mono = monotonic
        self._reads = ReadWatch(monotonic)              # are the option reads failing?
        self._is_regular = is_regular
        self._symbols: tuple[str, ...] = ()
        self._cursor = 0
        self._day: Optional[date] = None
        self._prev: dict[str, OptionSnap] = {}
        self._hist: dict[str, dict[str, deque]] = {}
        self._last_emit: dict[str, datetime] = {}
        self.reads = 0
        self._health = Health()

    # ---------------------------------------------------------------- Listener --

    def set_targets(self, targets: Targets) -> None:
        self._symbols = tuple(sorted(targets.symbols))

    def health(self) -> dict:
        d = self._health.as_dict()
        d.update({"tickers": len(self._symbols), "reads": self.reads,
                  "per_cycle": min(len(self._symbols), int(self._settings().flow_max_tickers))})
        return d

    def _live(self, now: datetime) -> bool:
        """Option data counts (the one gate: ``hours.options_gate``, from
        ``settings.options_open``, 09:33 ET)."""
        return options_gate(now, self._is_regular(now), self._settings().options_open)

    async def run(self, emit: Emit) -> None:
        self._health.set("starting")
        while True:
            try:
                now = self._clock()
                if not self._live(now) or not self._symbols:
                    self._reads.rest()
                    self._health.set("up", f"outside {self._settings().options_open}–16:00 ET"
                                     if self._symbols
                                     else "no tickers")
                    await self._sleep(IDLE_SLEEP_S)
                    continue
                self._reads.mark(self._health)      # "up" only while the reads work
                interval = float(self._settings().flow_poll_s)
                start = self._mono()
                await self.cycle(emit, interval)
                rest = interval - (self._mono() - start)
                if rest > 0:
                    await self._sleep(rest)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self._health.error(type(e).__name__)
                log.warning("path_a.listen options_flow: cycle failed: %s", type(e).__name__)
                await self._sleep(IDLE_SLEEP_S)

    # ------------------------------------------------------------------ cycle --

    def _batch(self, n: int) -> list[str]:
        if self._focus is not None:
            # a small fixed set (LOW 4): tickers with news / a live story today + RQ
            try:
                want = [t for t in self._focus() if t in self._symbols]
            except Exception:                                     # noqa: BLE001
                want = []
            return list(dict.fromkeys(want))[:max(1, n)]
        syms = self._symbols
        if not syms:
            return []
        n = max(1, min(n, len(syms)))
        start = self._cursor % len(syms)
        out = [syms[(start + i) % len(syms)] for i in range(n)]
        self._cursor = (start + n) % len(syms)
        return out

    def _roll(self, now: datetime) -> None:
        d = now.astimezone(ET).date()
        if d != self._day:
            self._day = d
            self._prev.clear()
            self._hist.clear()
            self._last_emit.clear()

    async def cycle(self, emit: Emit, interval: float) -> int:
        """One pass over the next batch of tickers. → items emitted."""
        self._roll(self._clock())
        batch = self._batch(int(self._settings().flow_max_tickers))
        gap = interval / max(1, len(batch)) * 0.9
        n = 0
        for i, sym in enumerate(batch):
            if i:
                await self._sleep(gap)
            if not self._live(self._clock()):
                break
            if await self.check(sym, emit):
                n += 1
        return n

    async def check(self, sym: str, emit: Emit) -> bool:
        try:
            with priority("flow"):               # the first to skip under Tradier load
                snap = await self._options.snapshot_shared(sym, SHARE_MAX_AGE_S)
        except asyncio.CancelledError:
            raise
        except BudgetSkipped:
            return False                         # skipped under load: not a failed read
        except Exception as e:                                    # noqa: BLE001
            self._reads.failed(type(e).__name__)
            self._health.error(f"{sym}: {type(e).__name__}")
            return False
        self._reads.ok()
        self.reads += 1
        if snap is None:
            return False
        prev = self._prev.get(sym)
        if prev is not None and snap is prev:
            return False                                          # nothing new to compare
        self._prev[sym] = snap
        remember = getattr(self._options, "remember", None)
        if remember is not None:
            try:
                remember(snap)                                    # doubles as a baseline
            except Exception:                                     # noqa: BLE001
                pass
        if prev is None:
            return False
        s = self._settings()
        hist = self._hist.setdefault(sym, {"calls": deque(maxlen=HISTORY_KEEP),
                                           "puts": deque(maxlen=HISTORY_KEEP)})
        hit, deltas = detect_flow(prev, snap, hist, s)
        for side, v in deltas.items():
            hist[side].append(v)
        if hit is None:
            return False
        now = self._clock()
        last = self._last_emit.get(sym)
        if last is not None and now - last < timedelta(minutes=float(s.flow_cooldown_min)):
            return False
        self._last_emit[sym] = now
        word = "call" if hit["side"] == "calls" else "put"
        item = RawItem(
            platform="options",
            item_key=f"flow-{sym}-{now.astimezone(ET).strftime('%Y%m%d%H%M')}",
            headline=(f"{sym} unusual {word} buying: +{hit['vol_delta']} contracts "
                      f"({hit['vol_x']:.1f}× normal), premium +{hit['premium_pct']:.0f}% — "
                      f"stock {hit['spot_move_pct']:+.2f}%"),
            heard_at=now, published_at=now, symbols=(sym,), meta=dict(hit))
        self._health.item(now)
        try:
            await emit(item)
        except Exception as e:                                    # noqa: BLE001
            self._health.error(f"emit: {type(e).__name__}")
        return True
