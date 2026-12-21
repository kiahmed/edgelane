"""Path A tape engine — stock order flow computed in-house (spec §5B, §5C row 5).

Pure, deterministic functions over `Trade` and `Bar` lists (contracts.py). No I/O,
no clock: every function takes the moment it is evaluated at (`now`) and looks only
at data at or before it, so a replay can never see the future (spec §5A latency
budget: detection < 5 s on the live tape; the replay measures it on bars).

What it computes (spec §5B "baseline before, compare after" + "who is aggressive"):
- **Trade signing** by the quote rule — at/above the ask = buy, at/below the bid =
  sell — and the tick rule between the quotes or when no quote is known (a
  Lee–Ready variant: classic Lee–Ready compares to the quote midpoint first;
  the spec asks for the tick rule between the quotes). The tick path is tested
  on synthetic prints only — no recorded trades exist yet.
- **Buy/sell imbalance** (−1 … +1), **cumulative delta** (signed shares), and the
  **large-print share** (volume share of prints above the name's own
  95th-percentile print size, taken from the pre-move window).
- **VWAP** for the session so far and the distance from it, %.
- **Relative volume** vs the time-of-day baseline (per-minute median volume over
  prior sessions, `TodProfile`) and vs a rolling **pre-move window** (default the
  30 min before the lookback window, same session only).
- **move_z** — the lookback move divided by the normal move for this time of day,
  signed (+ up, − down).

From bars only (no trade data — the usual case in the lab, since Tradier tick
history is a few days deep), three things **cannot** be computed and are left
**neutral, explicitly** — never approximated from bar shapes:
`buy_sell_imbalance = 0.0`, `cum_delta = 0.0`, `large_print_share = 0.0`.
`TapeSnapshot.from_trades` says which path produced a reading. Consumers
(decide) treat imbalance as *unknown* when the snapshot came from bars.

Normal move for the time of day: when the profile carries it (`TodProfile.absret`,
built from prior sessions with `build_tod_profile`) it is the median |lookback
return| at that minute; otherwise it falls back to the same day's prior bars —
the RMS of their 1-min returns × √(window length) — with a floor
(`TapeParams.normal_floor_pct`) so a dead-calm stretch can't make a tiny move look
huge. Relative volume vs the time of day falls back to the pre-move ratio when no
profile is given (documented in `TapeSnapshot.has_tod_volume`).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from typing import Iterable, Literal, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.contracts import Bar, TapeFeatures, Trade

ET = ZoneInfo("America/New_York")
Session = Literal["premarket", "regular", "after", "closed"]

PREMARKET_START = time(4, 0)
REGULAR_START = time(9, 30)
REGULAR_END = time(16, 0)
AFTER_END = time(20, 0)


# ---------------------------------------------------------------- time / session

def to_et(ts: datetime) -> datetime:
    """`ts` in US/Eastern. Naive datetimes are refused — every Path A time is tz-aware."""
    if ts.tzinfo is None or ts.tzinfo.utcoffset(ts) is None:
        raise ValueError(f"naive datetime {ts!r}: Path A times must be tz-aware")
    return ts.astimezone(ET)


def session_of(ts: datetime) -> Session:
    """Session of an instant by ET wall clock (spec §4): 04:00–09:30 premarket,
    09:30–16:00 regular, 16:00–20:00 after, otherwise closed. Half days and
    holidays come from the market calendar upstream (not this function)."""
    t = to_et(ts).time()
    if PREMARKET_START <= t < REGULAR_START:
        return "premarket"
    if REGULAR_START <= t < REGULAR_END:
        return "regular"
    if REGULAR_END <= t < AFTER_END:
        return "after"
    return "closed"


def minute_key(ts: datetime) -> str:
    """'HH:MM' of the ET minute containing `ts` (the time-of-day baseline key)."""
    return to_et(ts).strftime("%H:%M")


def _same_slot(a: datetime, b: datetime) -> bool:
    """Same ET date and same session — windows never straddle a session edge."""
    ea, eb = to_et(a), to_et(b)
    return ea.date() == eb.date() and session_of(ea) == session_of(eb)


# ---------------------------------------------------------------- trade signing

def quote_sign(price: float, bid: Optional[float], ask: Optional[float]) -> int:
    """Quote rule (spec §5B): +1 at/above the ask, −1 at/below the bid, 0 when the
    quote can't decide (between the quotes, no quote, or a locked/crossed quote)."""
    if bid is not None and ask is not None and bid >= ask:
        return 0                                   # locked/crossed: no information
    if ask is not None and price >= ask:
        return 1
    if bid is not None and price <= bid:
        return -1
    return 0


def sign_trades(trades: Sequence[Trade]) -> list[int]:
    """Sign every print: quote rule first, tick rule otherwise (spec §5B).

    Tick rule: up-tick = buy, down-tick = sell, a zero-tick carries the last
    non-zero tick's sign (Lee–Ready). The first print with no quote and no prior
    price is 0 (unsigned). Prints must be in time order."""
    signs: list[int] = []
    prev_price: Optional[float] = None
    last_tick = 0
    for t in trades:
        if prev_price is not None:
            if t.price > prev_price:
                last_tick = 1
            elif t.price < prev_price:
                last_tick = -1
        s = quote_sign(t.price, t.bid, t.ask)
        signs.append(s if s != 0 else last_tick)
        prev_price = t.price
    return signs


def imbalance(trades: Sequence[Trade], signs: Sequence[int]) -> float:
    """Signed volume ÷ total volume, −1 … +1. Unsigned prints count in the total
    (an unknown print dilutes, never adds, conviction). Empty → 0.0."""
    total = sum(t.size for t in trades)
    if total <= 0:
        return 0.0
    return sum(s * t.size for t, s in zip(trades, signs)) / total


def cum_delta(trades: Sequence[Trade], signs: Sequence[int]) -> float:
    """Signed shares (buys − sells) over the prints given."""
    return float(sum(s * t.size for t, s in zip(trades, signs)))


def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile, q in 0 … 1. Empty → nan."""
    if not values:
        return math.nan
    xs = sorted(values)
    pos = q * (len(xs) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def large_print_threshold(sizes: Sequence[int], q: float = 0.95,
                          min_n: int = 20) -> Optional[float]:
    """'Large' relative to the name's own print sizes: the q-th percentile of a
    reference set (normally the pre-move window). Too few prints → None."""
    if len(sizes) < min_n:
        return None
    return percentile([float(s) for s in sizes], q)


def large_print_share(trades: Sequence[Trade], threshold: Optional[float]) -> float:
    """Volume share (0 … 1) of prints strictly above `threshold` (bigger than the
    name's usual prints — a name whose prints are all one size has none). None /
    empty → 0.0."""
    total = sum(t.size for t in trades)
    if threshold is None or total <= 0:
        return 0.0
    return sum(t.size for t in trades if t.size > threshold) / total


# ---------------------------------------------------------------- VWAP

def vwap_trades(trades: Sequence[Trade]) -> Optional[float]:
    vol = sum(t.size for t in trades)
    return sum(t.price * t.size for t in trades) / vol if vol > 0 else None


def vwap_bars(bars: Sequence[Bar]) -> Optional[float]:
    """Volume-weighted price over bars: each bar's own vwap when present, else its
    typical price (H+L+C)/3."""
    vol = sum(b.volume for b in bars)
    if vol <= 0:
        return None
    num = sum((b.vwap if b.vwap is not None else (b.high + b.low + b.close) / 3) * b.volume
              for b in bars)
    return num / vol


def pct(a: float, b: float) -> float:
    """(a / b − 1) × 100; 0.0 when b is not positive."""
    return (a / b - 1.0) * 100.0 if b > 0 else 0.0


# ---------------------------------------------------------------- baselines

@dataclass(frozen=True)
class TapeParams:
    """Windows and floors for one reading (spec §5B). Defaults, tuned in the lab."""
    lookback_min: int = 5            # the move is measured over this window
    premove_min: int = 30            # rolling pre-move window just before it
    bar_min: int = 1                 # bar size; the lab also replays 5/15-min bars (coarse)
    large_q: float = 0.95            # 'large print' percentile
    large_min_n: int = 20            # reference prints needed for that percentile
    normal_floor_pct: float = 0.05   # floor on the normal lookback move, %
    fallback_normal_bars: int = 60   # same-day bars used for the fallback normal
    min_fallback_bars: int = 10      # fewer than this → the floor is the normal
    min_profile_days: int = 3        # fewer prior days → the profile's normal move is not used
    profile_smooth_min: int = 2      # normal move = median over ±this many minutes
    hold_min: int = 2                # minutes of closes the day-move must hold (session_pct_hold)
    near_pct: float = 1.0            # day-move start: last close within this % of the ref
    max_build_min: int = 90          # … searched back at most this far

    @property
    def look_bars(self) -> int:
        return max(1, round(self.lookback_min / self.bar_min))

    @property
    def hold_bars(self) -> int:
        return max(1, round(self.hold_min / self.bar_min))

    @property
    def pre_bars(self) -> int:
        return max(1, round(self.premove_min / self.bar_min))


@dataclass(frozen=True)
class TodProfile:
    """Time-of-day baseline (spec §5B: per-name pace for the same time of day).

    `volume`: 'HH:MM' → median 1-min volume over prior sessions (golden's
    `baseline_vol`). `absret`: 'HH:MM' → median |lookback return| % ending at that
    minute (optional; built by `build_tod_profile` when prior days' bars exist)."""
    volume: Mapping[str, float] = field(default_factory=dict)
    absret: Mapping[str, float] = field(default_factory=dict)
    n_days: int = 0

    def normal_at(self, key: str, params: "TapeParams") -> Optional[float]:
        """Median |lookback return| % around `key` (± profile_smooth_min minutes),
        or None when the profile has fewer than min_profile_days days or no data
        there (one or two days are too noisy to call 'normal')."""
        if self.n_days < params.min_profile_days or not self.absret:
            return None
        h, m = int(key[:2]), int(key[3:])
        vals = []
        for d in range(-params.profile_smooth_min, params.profile_smooth_min + 1):
            t = h * 60 + m + d
            k = f"{t // 60:02d}:{t % 60:02d}"
            if k in self.absret:
                vals.append(self.absret[k])
        return _median(vals) if vals else None

    def volume_over(self, keys: Iterable[str]) -> Optional[float]:
        ks = list(keys)
        if not self.volume or not ks or any(k not in self.volume for k in ks):
            return None
        return float(sum(self.volume[k] for k in ks))


def _median(xs: Sequence[float]) -> float:
    return percentile(xs, 0.5)


def build_tod_profile(days: Iterable[Sequence[Bar]],
                      params: TapeParams = TapeParams()) -> TodProfile:
    """Per-minute median volume and median |lookback return| over prior sessions.
    Each day's windows are clipped to the session exactly as a live reading is, so
    the baseline and the reading are like for like."""
    vols: dict[str, list[float]] = {}
    rets: dict[str, list[float]] = {}
    n = 0
    for day in days:
        n += 1
        day = list(day)
        for i, b in enumerate(day):
            k = minute_key(b.ts)
            vols.setdefault(k, []).append(float(b.volume))
            w = _window_bars(day, i, params.look_bars)
            if w:
                rets.setdefault(k, []).append(abs(pct(w[-1].close, w[0].open)))
    return TodProfile(volume={k: _median(v) for k, v in vols.items()},
                      absret={k: _median(v) for k, v in rets.items()}, n_days=n)


def _window_bars(bars: Sequence[Bar], i: int, n: int) -> list[Bar]:
    """Up to `n` bars ending at index i, same date + session as bars[i]."""
    out: list[Bar] = []
    j = i
    while j >= 0 and len(out) < n and _same_slot(bars[j].ts, bars[i].ts):
        out.append(bars[j])
        j -= 1
    out.reverse()
    return out


def fallback_normal_pct(prior_closes: Sequence[float], window_len: int,
                        params: TapeParams = TapeParams()) -> float:
    """Normal |move| over `window_len` minutes from the same day's prior bars:
    RMS of 1-min close-to-close returns × √window_len, floored. Too little history
    → the floor (a move must then clear the detector's absolute minimum)."""
    floor = params.normal_floor_pct
    if len(prior_closes) < params.min_fallback_bars:
        return floor
    rs = [pct(b, a) for a, b in zip(prior_closes, prior_closes[1:]) if a > 0]
    if not rs:
        return floor
    rms = math.sqrt(sum(r * r for r in rs) / len(rs))
    return max(floor, rms * math.sqrt(max(1, window_len)))


def prev_close_from_bars(bars: Sequence[Bar], now: datetime) -> Optional[float]:
    """Last regular-session close on an ET date before `now`'s date, if the list
    holds one (lets a pre-market reading measure % vs the prior close)."""
    d = to_et(now).date()
    for b in reversed(bars):
        e = to_et(b.ts)
        if e.date() < d and session_of(e) == "regular":
            return b.close
    return None


def reference_close(bars: Sequence[Bar], now: datetime,
                    prev_close: Optional[float] = None) -> Optional[float]:
    """The close a pre-market / after-hours move is measured from (spec §5A step 1).

    After hours (16:00–20:00): today's last regular bar close, if held. Otherwise
    the prior session's regular close found in `bars`, else `prev_close` (the
    caller's prior close for `now`'s date), else None."""
    anchor = to_et(now) - timedelta(microseconds=1)
    if session_of(anchor) == "after":
        for b in reversed(bars):
            e = to_et(b.ts)
            if e.date() == anchor.date() and session_of(e) == "regular":
                return b.close
            if e.date() < anchor.date():
                break
    pc = prev_close_from_bars(bars, anchor)
    return pc if pc is not None else prev_close


# ---------------------------------------------------------------- the reading

@dataclass
class TapeSnapshot:
    """One reading of the tape at `now`, with the context the detector needs
    beyond `TapeFeatures` (which stays the shared contract)."""
    features: TapeFeatures
    session: Session
    from_trades: bool                 # False = bars only (imbalance/delta/large = neutral)
    last_price: float
    ref_price: float                  # window start price the move is measured from
    move_start: datetime              # estimated start: the extreme opposite the move
    window_shares: float              # shares traded in the lookback window
    premove_n: int                    # pre-move bars / minutes with data (same session)
    premove_pace: float               # shares per bar (trades: per minute) before the window
    normal_move_pct: float            # the denominator of move_z
    has_tod_volume: bool              # rel_volume is vs the time-of-day baseline
    session_pct: Optional[float]      # % vs the reference close (see reference_close)
    bar_min: int = 1                  # minutes per premove_n unit
    session_pct_hold: float = 0.0     # least-extreme % vs the ref close over the last
                                      # hold_min minutes of closes, same sign as session_pct (0 = mixed)
    day_move_start: Optional[datetime] = None   # start of the move away from the ref close

    @property
    def premove_minutes(self) -> float:
        return self.premove_n * self.bar_min

    @property
    def direction(self) -> Literal["up", "down", "none"]:
        r = self.features.ret_pct
        return "up" if r > 0 else "down" if r < 0 else "none"


def _ratio(num: float, den: float, den_floor: float = 1.0) -> float:
    return num / max(den, den_floor)


def snapshot_from_bars(bars: Sequence[Bar], *, profile: Optional[TodProfile] = None,
                       prev_close: Optional[float] = None,
                       sector_bars: Optional[Sequence[Bar]] = None,
                       params: TapeParams = TapeParams()) -> Optional[TapeSnapshot]:
    """Reading at the close of the last bar in `bars` (the caller passes only the
    bars known so far — the replay guarantees it). None if there are no bars.

    Bars are `params.bar_min`-minute (1 live; 5/15 for older lab cases),
    ascending, `ts` = bar start. The reading's time is the last bar's end
    (ts + bar_min): a bar is known only once it closes."""
    if not bars:
        return None
    i = len(bars) - 1
    last = bars[i]
    now = last.ts + timedelta(minutes=params.bar_min)
    sess = session_of(last.ts)

    win = _window_bars(bars, i, params.look_bars)
    ref = win[0].open
    ret = pct(last.close, ref)
    up = ret >= 0
    ext = min(win, key=lambda b: b.low) if up else max(win, key=lambda b: b.high)
    move_start = ext.ts

    # pre-move window: the bars just before the lookback window, same slot
    j0 = i - len(win)
    pre: list[Bar] = []
    j = j0
    while j >= 0 and len(pre) < params.pre_bars and _same_slot(bars[j].ts, last.ts):
        pre.append(bars[j])
        j -= 1
    pre.reverse()
    w_sh = float(sum(b.volume for b in win))
    pre_pace = (sum(b.volume for b in pre) / len(pre)) if pre else 0.0
    rel_pre = _ratio(w_sh / len(win), pre_pace) if pre else 0.0

    tod_vol = profile.volume_over(minute_key(b.ts) for b in win) if profile else None
    rel_tod = _ratio(w_sh, tod_vol) if tod_vol is not None else rel_pre

    key = minute_key(last.ts)
    prof_normal = profile.normal_at(key, params) if profile else None
    if prof_normal is not None:
        normal = max(params.normal_floor_pct, prof_normal)
    else:
        prior = [b.close for b in bars[max(0, i - len(win) - params.fallback_normal_bars + 1):
                                       i - len(win) + 1]
                 if to_et(b.ts).date() == to_et(last.ts).date()]
        normal = fallback_normal_pct(prior, len(win), params)
    move_z = ret / normal

    sess_bars = _window_bars(bars, i, len(bars))          # whole session so far
    vw = vwap_bars(sess_bars) or last.close
    pc = reference_close(bars, now, prev_close)
    if pc is None:
        day = to_et(last.ts).date()
        first = next((b for b in bars if to_et(b.ts).date() == day), last)
        pc = first.open
    sector = _sector_ret(sector_bars, now, params) if sector_bars else None

    feats = TapeFeatures(
        ts=now, ret_pct=ret, move_z=move_z, rel_volume=rel_tod,
        rel_volume_premove=rel_pre, buy_sell_imbalance=0.0, cum_delta=0.0,
        large_print_share=0.0, vwap_distance_pct=pct(last.close, vw),
        sector_ret_pct=sector, session_ret_pct=pct(last.close, pc))
    return TapeSnapshot(
        features=feats, session=sess, from_trades=False, last_price=last.close,
        ref_price=ref, move_start=move_start, window_shares=w_sh, premove_n=len(pre),
        premove_pace=pre_pace, normal_move_pct=normal,
        has_tod_volume=tod_vol is not None, session_pct=pct(last.close, pc),
        bar_min=params.bar_min,
        session_pct_hold=_hold_from(bars, i, pc, params),
        day_move_start=day_move_start(bars, i, pc, params))


def _hold_from(bars: Sequence[Bar], i: int, ref: float, params: TapeParams) -> float:
    held = _window_bars(bars, i, params.hold_bars)
    if len(held) < params.hold_bars:
        return 0.0
    return hold_pct([b.close for b in held], ref)


def hold_pct(closes: Sequence[float], ref: float) -> float:
    """The least-extreme % vs `ref` over `closes` when they all sit on one side
    of it (a move 'held' for those closes), else 0.0."""
    ps = [pct(c, ref) for c in closes]
    if not ps or not (all(p > 0 for p in ps) or all(p < 0 for p in ps)):
        return 0.0
    return min(ps, key=abs)


def day_move_start(bars: Sequence[Bar], i: int, ref: float,
                   params: TapeParams = TapeParams()) -> datetime:
    """Where the move away from the reference close began: the bar after the
    last close within `near_pct` % of `ref`, searched back up to max_build_min
    over the same ET date. None found (a gap) → the first bar of the session."""
    last = bars[i]
    d = to_et(last.ts).date()
    span = max(1, params.max_build_min // params.bar_min)
    j = i
    first_of_slot = i
    while j >= 0 and i - j <= span and to_et(bars[j].ts).date() == d:
        if abs(pct(bars[j].close, ref)) <= params.near_pct:
            return bars[min(i, j + 1)].ts
        if _same_slot(bars[j].ts, last.ts):
            first_of_slot = j
        j -= 1
    return bars[first_of_slot].ts


def _sector_ret(sector_bars: Sequence[Bar], now: datetime,
                params: TapeParams) -> Optional[float]:
    """The sector ETF's move over the same lookback window (bars closed by `now`)."""
    known = [b for b in sector_bars if b.ts + timedelta(minutes=params.bar_min) <= now]
    if not known:
        return None
    w = _window_bars(known, len(known) - 1, params.look_bars)
    return pct(w[-1].close, w[0].open)


def bars_from_trades(trades: Sequence[Trade]) -> list[Bar]:
    """Aggregate prints into 1-min bars (ET minute start), VWAP per bar."""
    out: list[Bar] = []
    cur: list[Trade] = []
    cur_key: Optional[datetime] = None
    for t in trades:
        k = to_et(t.ts).replace(second=0, microsecond=0)
        if cur_key is not None and k != cur_key:
            out.append(_bar_of(cur_key, cur))
            cur = []
        cur_key = k
        cur.append(t)
    if cur_key is not None:
        out.append(_bar_of(cur_key, cur))
    return out


def _bar_of(ts: datetime, ts_trades: Sequence[Trade]) -> Bar:
    ps = [t.price for t in ts_trades]
    return Bar(ts=ts, open=ps[0], high=max(ps), low=min(ps), close=ps[-1],
               volume=sum(t.size for t in ts_trades), vwap=vwap_trades(ts_trades))


def snapshot_from_trades(trades: Sequence[Trade], now: datetime, *,
                         profile: Optional[TodProfile] = None,
                         prev_close: Optional[float] = None,
                         sector_bars: Optional[Sequence[Bar]] = None,
                         large_threshold: Optional[float] = None,
                         params: TapeParams = TapeParams()) -> Optional[TapeSnapshot]:
    """Reading at `now` from prints with ts ≤ now (later prints are ignored).

    Lookback window = (now − lookback_min, now]; pre-move window = the premove_min
    before it, same session. Imbalance / delta / large-print share are computed
    over the lookback window. 'Large' = `large_threshold` if given, else the
    large_q percentile of the pre-move prints (too few → large share 0.0)."""
    now_et = to_et(now)
    anchor = now_et - timedelta(microseconds=1)   # the instant just before `now`
    known = [t for t in trades if t.ts <= now]
    slot = [t for t in known if _same_slot(t.ts, anchor)]
    if not slot:
        return None
    w0 = now - timedelta(minutes=params.lookback_min)
    p0 = w0 - timedelta(minutes=params.premove_min)
    win = [t for t in slot if t.ts > w0]
    if not win:
        return None
    pre = [t for t in slot if p0 < t.ts <= w0]
    signs_all = sign_trades(slot)                 # tick state carries across the window edge
    sign_of = {id(t): s for t, s in zip(slot, signs_all)}
    wsigns = [sign_of[id(t)] for t in win]

    before = [t for t in slot if t.ts <= w0]
    ref = before[-1].price if before else win[0].price
    last = win[-1].price
    ret = pct(last, ref)
    up = ret >= 0
    ext = min(win, key=lambda t: t.price) if up else max(win, key=lambda t: t.price)
    if before and ((up and before[-1].price <= ext.price) or (not up and before[-1].price >= ext.price)):
        ext = before[-1]

    w_sh = float(sum(t.size for t in win))
    pre_minutes = {to_et(t.ts).replace(second=0, microsecond=0) for t in pre}
    pre_span = min(params.premove_min,
                   max(0.0, (w0 - max(p0, slot[0].ts)).total_seconds() / 60.0)) if pre else 0.0
    pre_pace = (sum(t.size for t in pre) / pre_span) if pre_span > 0 else 0.0
    rel_pre = _ratio(w_sh / params.lookback_min, pre_pace) if pre else 0.0

    keys = [minute_key(now - timedelta(minutes=m + 1) + timedelta(microseconds=1))
            for m in range(params.lookback_min)]
    tod_vol = profile.volume_over(keys) if profile else None
    rel_tod = _ratio(w_sh, tod_vol) if tod_vol is not None else rel_pre

    key = minute_key(now - timedelta(seconds=1))
    prof_normal = profile.normal_at(key, params) if profile else None
    if prof_normal is not None:
        normal = max(params.normal_floor_pct, prof_normal)
    else:
        prior = [b.close for b in bars_from_trades(
            [t for t in known if t.ts <= w0 and to_et(t.ts).date() == now_et.date()])]
        normal = fallback_normal_pct(prior[-params.fallback_normal_bars:],
                                     params.lookback_min, params)

    thr = large_threshold if large_threshold is not None else large_print_threshold(
        [t.size for t in pre], params.large_q, params.large_min_n)
    vw = vwap_trades(slot) or last
    pc = reference_close(bars_from_trades(known), now, prev_close)
    if pc is None:
        day_trades = [t for t in known if to_et(t.ts).date() == now_et.date()]
        pc = day_trades[0].price
    sector = _sector_ret(sector_bars, now, params) if sector_bars else None
    day_bars = bars_from_trades([t for t in known if to_et(t.ts).date() == now_et.date()])
    p1 = replace(params, bar_min=1)
    slot_bars = [x for x in day_bars if _same_slot(x.ts, anchor)]
    hold = (hold_pct([x.close for x in slot_bars[-params.hold_bars:]], pc)
            if len(slot_bars) >= params.hold_bars else 0.0)
    dms = day_move_start(day_bars, len(day_bars) - 1, pc, p1) if day_bars else None

    feats = TapeFeatures(
        ts=now, ret_pct=ret, move_z=ret / normal, rel_volume=rel_tod,
        rel_volume_premove=rel_pre, buy_sell_imbalance=imbalance(win, wsigns),
        cum_delta=cum_delta(win, wsigns), large_print_share=large_print_share(win, thr),
        vwap_distance_pct=pct(last, vw), sector_ret_pct=sector,
        session_ret_pct=pct(last, pc))
    return TapeSnapshot(
        features=feats, session=session_of(anchor),
        from_trades=True, last_price=last, ref_price=ref, move_start=ext.ts,
        window_shares=w_sh, premove_n=len(pre_minutes), premove_pace=pre_pace,
        normal_move_pct=normal, has_tod_volume=tod_vol is not None,
        session_pct=pct(last, pc), session_pct_hold=hold, day_move_start=dms)


def tape_features(trades: Optional[Sequence[Trade]] = None,
                  bars: Optional[Sequence[Bar]] = None, *,
                  now: Optional[datetime] = None, **kw) -> Optional[TapeFeatures]:
    """Convenience: `TapeFeatures` from trades (needs `now`) or else from bars."""
    if trades:
        if now is None:
            now = trades[-1].ts
        snap = snapshot_from_trades(trades, now, **kw)
    elif bars:
        snap = snapshot_from_bars(bars, **kw)
    else:
        return None
    return snap.features if snap else None
