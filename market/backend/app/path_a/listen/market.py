"""Option snapshots: the pre-news baseline and the confirm read (spec §18.5 step 5).

``OptionsWatch`` implements ``ports.OptionsSource`` over the backend's TradierClient
(``stock_quotes``, ``option_expirations``, ``options_chain``):

- ``snapshot(ticker)`` — a fresh near-the-money read now: the expiration picked by
  ``pick_expiration`` and ``KEEP_STRIKES_EACH_SIDE`` strikes either side of spot, calls
  and puts → ``OptionSnap``. Six a side (not two): after a 3–5 % move the two nearest
  strikes of the confirm snapshot no longer overlap the baseline's, and the confirm
  could only say "no matching strikes" exactly when it matters (E2E sim, 2026-12-22).
  The chain is one call either way. The entry still picks among the
  ``STRIKES_EACH_SIDE`` nearest. Taken on demand at any hour (the analyst asks for one per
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

from app.path_a.listen.hours import fresh_quote, options_cutoff, options_gate
from app.path_a.listen.budget import (PRIORITY, SNAP_MAX_AGE_S, TRIAL_PRIORITY,
                                      BudgetSkipped, at_most, priority)
from app.path_a.listen.listeners.base import Health, utcnow
from app.path_a.listen.models import Targets
from app.path_a.listen.ports import OptionLeg, OptionSnap
from app.path_a.listen.settings import DEFAULTS as LISTEN_DEFAULTS, ListenSettings

log = logging.getLogger("edgelane.path_a.listen.market")
ET = ZoneInfo("America/New_York")

STRIKES_EACH_SIDE = 2              # the entry picks among these nearest strikes
KEEP_STRIKES_EACH_SIDE = 6         # a snapshot keeps this many (overlap after big moves)
MAX_DTE = 7
KEEP = 6
REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
IDLE_SLEEP_S = 60.0

# Confirm rule (§18.5 step 5)
MID_MIN_CHANGE_PCT = 10.0        # matching side's average mid must rise this much
VOLUME_RATIO = 1.5               # matching side's volume increase vs the opposite side's
MIN_MID = 0.20                   # a leg's premium % change counts only from this mid (LOW 5)


def mid_change_pct(old: OptionLeg, new: OptionLeg) -> Optional[float]:
    """A leg's mid change in %, for the premium tests (review batch 4, LOW 5): None
    below ``MIN_MID`` (a $0.05 → $0.10 tick is not +100 %), 0 when the change is
    inside the old bid/ask spread (quote noise), else the change."""
    if old.mid < MIN_MID:
        return None
    if abs(new.mid - old.mid) <= max(0.0, old.ask - old.bid):
        return 0.0
    return (new.mid / old.mid - 1.0) * 100.0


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
                    rows: Sequence[dict],
                    fresh_after: Optional[datetime] = None) -> Optional[OptionSnap]:
    """Tradier chain rows → OptionSnap of the near-the-money strikes (None if empty).
    ``fresh_after``: rows whose bid/ask stamps are older (last night's quotes before
    today's options open) are left out."""
    legs: dict[str, dict[float, OptionLeg]] = {"call": {}, "put": {}}
    for r in rows or ():
        if not isinstance(r, dict):
            continue
        if fresh_after is not None and not fresh_quote(r, fresh_after):
            continue
        kind = str(r.get("option_type") or "").lower()
        k, bid, ask = _f(r.get("strike")), _f(r.get("bid")), _f(r.get("ask"))
        if kind not in legs or k is None or bid is None or ask is None:
            continue
        if bid < 0 or ask <= 0 or ask < bid:
            continue
        vol = int(_f(r.get("volume")) or 0)
        legs[kind][k] = OptionLeg(strike=k, bid=bid, ask=ask, volume=vol,
                                  symbol=str(r.get("symbol") or ""),
                                  open_interest=int(_f(r.get("open_interest")) or 0))
    ks = near_strikes(set(legs["call"]) | set(legs["put"]), spot, KEEP_STRIKES_EACH_SIDE)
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
            chg = mid_change_pct(old, leg)
            if chg is not None:
                changes.append(chg)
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


def options_contradicts(base: Optional[OptionSnap], now: Optional[OptionSnap],
                        direction: Optional[str]) -> tuple[bool, dict]:
    """The OPPOSITE side confirms (its premium and volume surge) → the options
    market disagrees with ``direction``. → (contradicts, data)."""
    if direction not in ("up", "down"):
        return False, {}
    opp = "down" if direction == "up" else "up"
    ok, _why, data = options_confirms(base, now, opp)
    return ok, data


def pick_entry(snap: Optional[OptionSnap], direction: Optional[str]) -> Optional[dict]:
    """The contract a long-premium entry would use: the matching side's near-the-money
    leg with the tightest spread (% of mid), ties → more volume, then nearer spot.
    Text only — Stage 1 never trades."""
    if snap is None or direction not in ("up", "down"):
        return None
    side = snap.calls if direction == "up" else snap.puts
    near = set(near_strikes([x.strike for x in side], snap.spot))
    legs = [x for x in side if x.mid > 0 and x.strike in near]
    if not legs:
        return None

    def key(x: OptionLeg) -> tuple:
        return (round((x.ask - x.bid) / x.mid, 4), -x.volume, abs(x.strike - snap.spot))
    best = min(legs, key=key)
    return {"expiration": snap.expiration, "strike": best.strike, "symbol": best.symbol,
            "mid": round(best.mid, 2), "spread_pct": round((best.ask - best.bid) / best.mid * 100, 1),
            "volume": best.volume}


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
        self._latest: dict[str, tuple[float, OptionSnap]] = {}   # sym → (monotonic, snap)
        # one read at a time PER TICKER (two readers of one ticker share the answer);
        # never one lock for all: a slow baseline on one ticker must not hold up a
        # booking or a confirm on another (review 2026-12-23, MED 1)
        # A real trade's read has a lock of its own, so it never waits behind a
        # baseline, a confirm or a test read of the same ticker (review 2026-12-24).
        # A trial rule's read (§18.29) has one too — the other way round: it may wait
        # its turn for a long time, and no confirm may wait behind it.
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._expirations: dict[str, tuple[date, Optional[str]]] = {}   # sym → (ET day, exp)
        self.calls = 0
        self.skipped = 0
        self._health = Health()

    def set_targets(self, targets: Targets) -> None:
        self._symbols = tuple(sorted(targets.symbols))

    def options_live(self, now: datetime) -> bool:
        """Option data counts (regular session, from ``settings.options_open``)."""
        return options_gate(now, self._is_regular(now), self._settings().options_open)

    def health(self) -> dict:
        d = self._health.as_dict()
        d.update({"tickers": len(self._symbols), "calls": self.calls,
                  "skipped": self.skipped,
                  "baselines": sum(len(v) for v in self._snaps.values())})
        return d

    async def snapshot(self, ticker: str) -> Optional[OptionSnap]:
        sym = ticker.upper()
        try:
            p = PRIORITY.get()
            lane = p if p in ("trade", TRIAL_PRIORITY) else "shared"
            async with self._locks.setdefault((sym, lane), asyncio.Lock()):
                # the snapshot is stamped with this moment, so what is read for it
                # may be at most SNAP_MAX_AGE_S old (less if the caller asked for less)
                with at_most(SNAP_MAX_AGE_S):
                    snap = await self._read(sym)
                # a trial's reading is never handed to a live reader as "the latest":
                # it may have waited, and live must read its own
                if snap is not None and lane != TRIAL_PRIORITY:
                    self._latest[sym] = (self._mono(), snap)
                return snap
        except asyncio.CancelledError:
            raise
        except BudgetSkipped:
            self.skipped += 1                    # the shared Tradier budget said not now
            return None
        except Exception as e:                                    # noqa: BLE001
            self._health.error(f"{sym}: {type(e).__name__}")
            return None

    async def _expiration(self, sym: str, today: date) -> Optional[str]:
        """The expiration to read, cached per ticker per ET day (review batch 4,
        MED 3: one call a day instead of one per snapshot)."""
        hit = self._expirations.get(sym)
        if hit is not None and hit[0] == today:
            return hit[1]
        self.calls += 1
        exp = pick_expiration(await self.client.option_expirations(sym) or [], today)
        self._expirations[sym] = (today, exp)
        return exp

    async def _read(self, sym: str) -> Optional[OptionSnap]:
        now = self._clock()
        if not self.options_live(now):
            return None                          # before options_open: not today's prices
        self.calls += 1
        quotes = await self.client.stock_quotes([sym]) or {}
        q = quotes.get(sym) or {}
        spot = _f(q.get("last"))
        if not spot or spot <= 0:
            bid, ask = _f(q.get("bid")), _f(q.get("ask"))
            spot = (bid + ask) / 2 if bid and ask else _f(q.get("prevclose"))
        if not spot or spot <= 0:
            return None
        exp = await self._expiration(sym, now.astimezone(ET).date())
        if exp is None:
            return None
        self.calls += 1
        rows = await self.client.options_chain(sym, exp, greeks=False)
        return snap_from_chain(sym, now, spot, exp, rows or [],
                               fresh_after=options_cutoff(now, self._settings().options_open))

    async def snapshot_shared(self, ticker: str, max_age_s: float = 60.0) -> Optional[OptionSnap]:
        """A snapshot no older than ``max_age_s`` — reused when another reader (the
        baselines, the options-flow ear, an analyst) took one that recently, so the
        same ticker is never polled twice within a minute."""
        sym = ticker.upper()
        hit = self._latest.get(sym)
        if hit is not None and self._mono() - hit[0] < max_age_s:
            return hit[1]
        return await self.snapshot(sym)

    def latest(self, ticker: str) -> Optional[OptionSnap]:
        """The newest snapshot any reader took of ``ticker`` (no read is made)."""
        hit = self._latest.get(ticker.upper())
        return hit[1] if hit is not None else None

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
                if not self.options_live(now) or not self._symbols:
                    self._health.set("up", f"outside {self._settings().options_open}–16:00 ET"
                                     if self._symbols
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
        with priority("baseline"):           # skipped first-but-one under Tradier load
            return await self._baseline_cycle(interval)

    async def _baseline_cycle(self, interval: float) -> int:
        syms = self._symbols
        gap = interval / max(1, len(syms)) * 0.9
        n = 0
        for i, sym in enumerate(syms):
            if i:
                await self._sleep(gap)
            if not self.options_live(self._clock()):
                break
            snap = await self.snapshot_shared(sym)
            if snap is not None:
                if not self._snaps.get(sym) or self._snaps[sym][-1] is not snap:
                    self.remember(snap)
                n += 1
        return n
