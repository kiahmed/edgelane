"""Option snapshots: the pre-news baseline and the confirm read (spec §18.5 step 5).

``OptionsWatch`` implements ``ports.OptionsSource`` over the backend's TradierClient
(``stock_quotes``, ``option_expirations``, ``options_chain``):

- ``snapshot(ticker)`` — a fresh near-the-money read now: the expiration picked by
  ``pick_expiration`` and ``STRIKES_EACH_SIDE`` strikes either side of spot, calls and
  puts → ``OptionSnap``. Taken on demand at any hour (the analyst asks for one per
  item — light), but outside 09:30–16:00 ET quotes are stale, so the analyst treats
  the options step as "market closed" there.
- ``run()`` — periodic baselines every ``options_snapshot_s`` per watched ticker,
  **regular hours only** (09:30–16:00 ET weekdays; never in Path B's 07:00–09:30
  window, C4), one request chain at a time, starts spread over the interval. The
  last ``KEEP`` per ticker are kept; ``baseline(ticker, before)`` is the newest one
  taken before ``before``.

Expiration rule (kept simple on purpose): the nearest expiration ≥ 1 DTE if it is
≤ ``MAX_DTE``; else 0DTE when one is listed; else the nearest ≥ 1 DTE whatever its
distance; else None.

``options_confirms`` is the pure confirm rule (constants below).
"""
from __future__ import annotations

import asyncio
import logging
import time as _time
from collections import deque
from datetime import date, datetime, time
from typing import Any, Awaitable, Callable, Iterable, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.listen.listeners.base import Health, utcnow
from app.path_a.listen.models import Targets
from app.path_a.listen.ports import OptionLeg, OptionSnap
from app.path_a.listen.settings import DEFAULTS as LISTEN_DEFAULTS, ListenSettings

log = logging.getLogger("edgelane.path_a.listen.market")
ET = ZoneInfo("America/New_York")

STRIKES_EACH_SIDE = 2
MAX_DTE = 7
KEEP = 6
REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
IDLE_SLEEP_S = 60.0

# Confirm rule (§18.5 step 5)
MID_MIN_CHANGE_PCT = 10.0        # matching side's average mid must rise this much
VOLUME_RATIO = 1.5               # matching side's volume increase vs the opposite side's


def is_regular_hours(now: datetime) -> bool:
    et = now.astimezone(ET)
    return et.weekday() < 5 and REGULAR_OPEN <= et.time() < REGULAR_CLOSE


def _f(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def pick_expiration(expirations: Iterable[str], today: date) -> Optional[str]:
    zero, later = None, []
    for e in sorted({str(x)[:10] for x in expirations if x}):
        try:
            d = (date.fromisoformat(e) - today).days
        except ValueError:
            continue
        if d == 0:
            zero = e
        elif d >= 1:
            later.append((d, e))
    if later and later[0][0] <= MAX_DTE:
        return later[0][1]
    if zero:
        return zero
    return later[0][1] if later else None


def near_strikes(strikes: Iterable[float], spot: float, n: int = STRIKES_EACH_SIDE) -> list[float]:
    ks = sorted(set(strikes))
    below = [k for k in ks if k <= spot][-n:]
    above = [k for k in ks if k > spot][:n]
    return below + above


def snap_from_chain(ticker: str, at: datetime, spot: float, expiration: str,
                    rows: Sequence[dict]) -> Optional[OptionSnap]:
    """Tradier chain rows → OptionSnap of the near-the-money strikes (None if empty)."""
    legs: dict[str, dict[float, OptionLeg]] = {"call": {}, "put": {}}
    for r in rows or ():
        if not isinstance(r, dict):
            continue
        kind = str(r.get("option_type") or "").lower()
        k, bid, ask = _f(r.get("strike")), _f(r.get("bid")), _f(r.get("ask"))
        if kind not in legs or k is None or bid is None or ask is None:
            continue
        if bid < 0 or ask <= 0 or ask < bid:
            continue
        vol = int(_f(r.get("volume")) or 0)
        legs[kind][k] = OptionLeg(strike=k, bid=bid, ask=ask, volume=vol,
                                  symbol=str(r.get("symbol") or ""))
    ks = near_strikes(set(legs["call"]) | set(legs["put"]), spot)
    calls = tuple(legs["call"][k] for k in ks if k in legs["call"])
    puts = tuple(legs["put"][k] for k in ks if k in legs["put"])
    if not calls and not puts:
        return None
    return OptionSnap(ticker=ticker, at=at, spot=spot, expiration=expiration,
                      calls=calls, puts=puts)


def options_confirms(base: Optional[OptionSnap], now: Optional[OptionSnap],
                     direction: Optional[str]) -> tuple[bool, str, dict]:
    """The matching side (calls for up, puts for down): average mid change across the
    strikes in both snapshots ≥ ``MID_MIN_CHANGE_PCT`` AND its volume increase ≥
    ``VOLUME_RATIO`` × the opposite side's increase. Volumes are daily, so a baseline
    from an earlier ET day counts as zero volume. → (ok, reason, data)."""
    if direction not in ("up", "down"):
        return False, "no direction to confirm", {}
    if base is None or now is None:
        return False, "no option snapshot", {}
    if base.expiration != now.expiration:
        return False, f"expiration changed ({base.expiration} → {now.expiration})", {}
    same_day = base.at.astimezone(ET).date() == now.at.astimezone(ET).date()

    def side(a: Sequence[OptionLeg], b: Sequence[OptionLeg]) -> tuple[list[float], int, int]:
        bmap = {x.strike: x for x in a}
        changes, dv, n = [], 0, 0
        for leg in b:
            old = bmap.get(leg.strike)
            if old is None:
                continue
            n += 1
            if old.mid > 0:
                changes.append((leg.mid / old.mid - 1.0) * 100.0)
            dv += max(0, leg.volume - (old.volume if same_day else 0))
        return changes, dv, n

    if direction == "up":
        m_chg, m_dv, m_n = side(base.calls, now.calls)
        _, o_dv, _ = side(base.puts, now.puts)
        label = "calls"
    else:
        m_chg, m_dv, m_n = side(base.puts, now.puts)
        _, o_dv, _ = side(base.calls, now.calls)
        label = "puts"
    if not m_chg:
        return False, f"no matching {label} strikes in both snapshots", {"legs": m_n}
    avg = sum(m_chg) / len(m_chg)
    data = {"side": label, "mid_change_pct": round(avg, 2), "side_vol_delta": m_dv,
            "opp_vol_delta": o_dv, "legs": m_n,
            "base_at": base.at.isoformat(), "now_at": now.at.isoformat()}
    fails = []
    if avg < MID_MIN_CHANGE_PCT:
        fails.append(f"{label} mid {avg:+.1f}% < +{MID_MIN_CHANGE_PCT:g}%")
    if m_dv <= 0 or m_dv < VOLUME_RATIO * o_dv:
        fails.append(f"{label} volume +{m_dv} not ≥ {VOLUME_RATIO:g}× opposite +{o_dv}")
    if fails:
        return False, "; ".join(fails), data
    return True, f"{label} mid {avg:+.1f}%, volume +{m_dv} vs +{o_dv}", data


class OptionsWatch:
    def __init__(self, client: Any, *,
                 settings: Callable[[], ListenSettings] = lambda: LISTEN_DEFAULTS,
                 clock: Callable[[], datetime] = utcnow,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 monotonic: Callable[[], float] = _time.monotonic,
                 is_regular: Callable[[datetime], bool] = is_regular_hours,
                 keep: int = KEEP):
        self.client = client
        self._settings = settings
        self._clock = clock
        self._sleep = sleep
        self._mono = monotonic
        self._is_regular = is_regular
        self._keep = keep
        self._symbols: tuple[str, ...] = ()
        self._snaps: dict[str, deque[OptionSnap]] = {}
        self._lock = asyncio.Lock()                      # concurrency 1
        self.calls = 0
        self._health = Health()

    def set_targets(self, targets: Targets) -> None:
        self._symbols = tuple(sorted(targets.symbols))

    def health(self) -> dict:
        d = self._health.as_dict()
        d.update({"tickers": len(self._symbols), "calls": self.calls,
                  "baselines": sum(len(v) for v in self._snaps.values())})
        return d

    async def snapshot(self, ticker: str) -> Optional[OptionSnap]:
        sym = ticker.upper()
        try:
            async with self._lock:
                return await self._read(sym)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self._health.error(f"{sym}: {type(e).__name__}")
            return None

    async def _read(self, sym: str) -> Optional[OptionSnap]:
        now = self._clock()
        self.calls += 1
        quotes = await self.client.stock_quotes([sym]) or {}
        q = quotes.get(sym) or {}
        spot = _f(q.get("last"))
        if not spot or spot <= 0:
            bid, ask = _f(q.get("bid")), _f(q.get("ask"))
            spot = (bid + ask) / 2 if bid and ask else _f(q.get("prevclose"))
        if not spot or spot <= 0:
            return None
        self.calls += 1
        exp = pick_expiration(await self.client.option_expirations(sym) or [],
                              now.astimezone(ET).date())
        if exp is None:
            return None
        self.calls += 1
        rows = await self.client.options_chain(sym, exp, greeks=False)
        return snap_from_chain(sym, now, spot, exp, rows or [])

    def baseline(self, ticker: str, before: datetime) -> Optional[OptionSnap]:
        for s in reversed(self._snaps.get(ticker.upper(), ())):
            if s.at < before:
                return s
        return None

    def remember(self, snap: OptionSnap) -> None:
        self._snaps.setdefault(snap.ticker, deque(maxlen=self._keep)).append(snap)

    async def run(self, emit: Any = None) -> None:
        """Periodic baselines (regular hours only). ``emit`` is ignored (not a news ear)."""
        self._health.set("starting")
        while True:
            try:
                now = self._clock()
                if not self._is_regular(now) or not self._symbols:
                    self._health.set("up", "outside regular hours" if self._symbols
                                     else "no tickers")
                    await self._sleep(IDLE_SLEEP_S)
                    continue
                self._health.set("up", "")
                interval = float(self._settings().options_snapshot_s)
                start = self._mono()
                await self.baseline_cycle(interval)
                rest = interval - (self._mono() - start)
                if rest > 0:
                    await self._sleep(rest)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self._health.error(type(e).__name__)
                await self._sleep(IDLE_SLEEP_S)

    async def baseline_cycle(self, interval: float) -> int:
        syms = self._symbols
        gap = interval / max(1, len(syms)) * 0.9
        n = 0
        for i, sym in enumerate(syms):
            if i:
                await self._sleep(gap)
            if not self._is_regular(self._clock()):
                break
            snap = await self.snapshot(sym)
            if snap is not None:
                self.remember(snap)
                n += 1
        return n
