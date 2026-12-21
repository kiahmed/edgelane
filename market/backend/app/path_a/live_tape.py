"""Path A live tape — incremental per-ticker tape state + the P0 detector (spec §5A step 1, §5B).

Fed by the stream (``on_trade`` / ``on_quote``) and, as a fallback when the stream is
down, by 1-min bars (``on_bar``, e.g. a REST timesales poll). Every update can produce
a reading (``TapeSnapshot`` → ``TapeFeatures``) and runs the **P0 detector** on it —
the same ``Detector`` / ``DetectorParams`` / ``TapeParams``, the same debounce and
once-a-day day-move — emitting ``Breakout`` through ``on_breakout``.

Equivalence with the lab replay (the point of this module: what was measured in P0 is
what runs live):

- **Bars path** calls ``tape.snapshot_from_bars`` on the bars known so far, with the
  same prior-close gating as ``lab.replay.replay_bars`` — so the same bars give the same
  breakouts (``tests/path_a/test_live_tape.py`` replays golden cases both ways).
- **Trades path** keeps running state (session VWAP, tick-rule state, 1-min bars of the
  day, a window of recent prints) instead of re-scanning the whole day every few
  seconds, and builds the reading from P0's own helpers (``quote_sign``,
  ``imbalance``, ``cum_delta``, ``large_print_share``, ``fallback_normal_pct``,
  ``reference_close``, ``hold_pct``, ``day_move_start``; the large-print percentile
  is P0's arithmetic on a sliding sorted list). It equals
  ``tape.snapshot_from_trades(all prints so far, now)`` field for field when prints
  arrive in time order and readings are taken at non-decreasing ``now`` (tested,
  including against ``lab.replay.replay_trades``). Live deviations, counted in
  ``status()``: a print older than the last applied one is applied in arrival order
  (``out_of_order``); a print that arrives after a reading at a later ``now`` was
  missing from that reading (the replay would have had it).

Which path decides: a ticker is in **trades mode** while a print arrived within
``trade_stale_s``; then bars are stored (``bars()``) but not evaluated. Otherwise the
bars path evaluates each new bar. One ``Detector`` serves both, so debounce and
once-a-day state carry across a switch.

``tick(now)`` is the clock-driven evaluation (call every ~5 s; ``step_s`` in replay
terms): time passing changes a reading even with no new print. ``on_trade`` also
evaluates at the print's time when ``eval_on_update`` and ≥ ``min_eval_interval_s``
since the last reading. Pure in-memory; no I/O, no network, no clock of its own.
"""
from __future__ import annotations

import bisect
import logging
import math
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional, Sequence

from app.path_a.contracts import Bar, Breakout, TapeFeatures, Trade
from app.path_a.detector import Detector, DetectorParams, breakout_direction
from app.path_a.tape import (TapeParams, TapeSnapshot, TodProfile, _ratio, _sector_ret,
                             cum_delta, day_move_start, fallback_normal_pct, hold_pct,
                             imbalance, large_print_share, minute_key,
                             pct, quote_sign, reference_close, session_of,
                             snapshot_from_bars, to_et)

logger = logging.getLogger("path_a.live_tape")

SlotKey = tuple[date, str]


def slot_key(ts: datetime) -> SlotKey:
    e = to_et(ts)
    return (e.date(), session_of(e))


def _minute(ts: datetime) -> datetime:
    return to_et(ts).replace(second=0, microsecond=0)


# ------------------------------------------------------------------ trades path

@dataclass
class _Slot:
    """Running state of one (ET date, session) slot. Its prints are the contiguous
    absolute index range [start, end) of the day's print arrays (prints in order)."""
    first_ts: datetime
    start: int
    end: Optional[int] = None                  # None = still open
    # price×size per print, summed with the builtin sum() at reading time — the
    # same float result as tape.vwap_trades (sum() of floats is compensated on
    # Python ≥ 3.12, so a running total would differ in the last bits)
    pv: list[float] = field(default_factory=list)
    vw_vol: int = 0
    vw_cache: tuple[int, float] = (0, 0.0)    # (len(pv), sum(pv))
    prev_price: Optional[float] = None
    last_tick: int = 0
    last_trimmed: Optional[Trade] = None       # latest print of this slot dropped from memory


def _sorted_percentile(xs: Sequence[float], q: float) -> float:
    """tape.percentile on an already-sorted list (same arithmetic, no re-sort)."""
    pos = q * (len(xs) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


class TradeTape:
    """Incremental equivalent of ``tape.snapshot_from_trades`` for one ticker.

    ``add(trade)`` queues a print; ``snapshot(now, …)`` applies queued prints with
    ts ≤ now and returns the reading at ``now`` (None like P0: no print in ``now``'s
    session slot or none in the lookback window). Readings must come at
    non-decreasing ``now`` (up to ``trim_margin_s`` back is still exact; further
    back → None). Per reading the cost is the lookback window's prints plus
    O(log n) for the pre-move window (prefix sums, a sliding sorted list for the
    large-print percentile) — not the whole day."""

    def __init__(self, params: TapeParams = TapeParams(), trim_margin_s: float = 120.0):
        self.params = params
        self.trim_margin = timedelta(seconds=trim_margin_s)
        self._pending: list[Trade] = []
        self.day: Optional[date] = None
        self._reset_day()
        self.prior_reg_bar: Optional[Bar] = None   # last regular bar of an earlier day
        self.last_trade: Optional[Trade] = None
        self.max_now: Optional[datetime] = None
        self.out_of_order = 0
        self.applied = 0

    def _reset_day(self) -> None:
        # the day's prints, local index = absolute index − _base (memory is compacted)
        self._tr: list[Trade] = []
        self._sg: list[int] = []
        self._ts: list[datetime] = []
        self._cum: list[int] = []               # shares before this print (absolute)
        self._mch: list[int] = []               # minute changes up to this print (absolute)
        self._total = 0
        self._minutes = -1
        self._last_min: Optional[datetime] = None
        self._base = 0
        self._head = 0                          # local index of the first print kept in reach
        self._slots: dict[SlotKey, _Slot] = {}
        self._open: Optional[_Slot] = None
        self.day_bars: list[Bar] = []           # completed 1-min bars of `day`
        self._cur: Optional[dict] = None        # the bar being built
        self.first_price: Optional[float] = None
        self._ps: list[float] = []              # sorted sizes of the pre-move range
        self._ps_rng: Optional[tuple[int, int]] = None

    # ---------------------------------------------------------- ingest

    def add(self, t: Trade) -> None:
        to_et(t.ts)                              # refuses naive times
        self._pending.append(t)

    def pending_last(self) -> Optional[Trade]:
        return self._pending[-1] if self._pending else None

    def _apply_until(self, now: datetime) -> None:
        k = 0
        for t in self._pending:
            if t.ts > now:
                break
            self._apply(t)
            k += 1
        if k:
            del self._pending[:k]

    def _apply(self, t: Trade) -> None:
        if self.last_trade is not None and t.ts < self.last_trade.ts:
            self.out_of_order += 1
        e = to_et(t.ts)
        d = e.date()
        if self.day is None or d > self.day:
            self._roll(d)
        sk = (d, session_of(e))
        idx = self._base + len(self._tr)
        sl = self._slots.get(sk)
        if sl is None:
            if self._open is not None:
                self._open.end = idx
            sl = self._slots[sk] = _Slot(first_ts=t.ts, start=idx)
            self._open = sl
        # tick rule, then quote rule (tape.sign_trades, one print at a time)
        if sl.prev_price is not None:
            if t.price > sl.prev_price:
                sl.last_tick = 1
            elif t.price < sl.prev_price:
                sl.last_tick = -1
        s = quote_sign(t.price, t.bid, t.ask)
        sl.prev_price = t.price
        sl.pv.append(t.price * t.size)
        sl.vw_vol += t.size
        k = e.replace(second=0, microsecond=0)
        if k != self._last_min:
            self._minutes += 1
            self._last_min = k
        self._tr.append(t)
        self._sg.append(s if s != 0 else sl.last_tick)
        self._ts.append(t.ts)
        self._cum.append(self._total)
        self._mch.append(self._minutes)
        self._total += t.size
        if self.first_price is None:
            self.first_price = t.price
        # 1-min bar (tape.bars_from_trades: a new bar whenever the minute changes)
        c = self._cur
        if c is not None and c["ts"] != k:
            self.day_bars.append(self._bar(c))
            c = None
        if c is None:
            self._cur = {"ts": k, "o": t.price, "h": t.price, "l": t.price, "c": t.price,
                         "v": t.size, "pv": [t.price * t.size]}
        else:
            c["h"] = max(c["h"], t.price)
            c["l"] = min(c["l"], t.price)
            c["c"] = t.price
            c["v"] += t.size
            c["pv"].append(t.price * t.size)
        self.last_trade = t
        self.applied += 1

    @staticmethod
    def _bar(c: dict) -> Bar:
        return Bar(ts=c["ts"], open=c["o"], high=c["h"], low=c["l"], close=c["c"],
                   volume=c["v"], vwap=sum(c["pv"]) / c["v"] if c["v"] > 0 else None)

    def _roll(self, d: date) -> None:
        """A new ET date: remember the old day's last regular bar (prev_close_from_bars)."""
        for b in reversed(self.all_day_bars()):
            if session_of(b.ts) == "regular":
                self.prior_reg_bar = b
                break
        self.day = d
        self._reset_day()

    def all_day_bars(self) -> list[Bar]:
        """Today's 1-min bars including the one being built."""
        return self.day_bars + ([self._bar(self._cur)] if self._cur is not None else [])

    def _trim(self, cut: datetime) -> None:
        new = bisect.bisect_right(self._ts, cut, lo=self._head)
        if new == self._head:
            return
        new_abs = self._base + new
        for sl in self._slots.values():
            end = sl.end if sl.end is not None else self._base + len(self._tr)
            j = min(new_abs, end) - 1
            if j >= sl.start and j >= self._base + self._head:
                sl.last_trimmed = self._tr[j - self._base]
        self._head = new
        if self._head > 4096 and self._head > len(self._tr) // 2:
            h = self._head
            for arr in (self._tr, self._sg, self._ts, self._cum, self._mch):
                del arr[:h]
            self._base += h
            self._head = 0

    # ---------------------------------------------------------- pre-move helpers

    def _cum_at(self, i: int) -> int:
        j = i - self._base
        return self._cum[j] if j < len(self._cum) else self._total

    def _pre_sizes(self, a: int, b: int) -> list[float]:
        """Sorted float sizes of prints [a, b) (absolute), kept as a sliding window."""
        rng = self._ps_rng
        if rng is None or a < rng[0] or b < rng[1] or a >= rng[1] or rng[0] < self._base:
            self._ps = sorted(float(t.size) for t in self._tr[a - self._base:b - self._base])
        else:
            ps = self._ps
            for t in self._tr[rng[0] - self._base:a - self._base]:
                del ps[bisect.bisect_left(ps, float(t.size))]
            for t in self._tr[rng[1] - self._base:b - self._base]:
                bisect.insort(ps, float(t.size))
        self._ps_rng = (a, b)
        return self._ps

    # ---------------------------------------------------------- the reading

    def snapshot(self, now: datetime, *, profile: Optional[TodProfile] = None,
                 prev_close: Optional[float] = None,
                 sector_bars: Optional[Sequence[Bar]] = None,
                 large_threshold: Optional[float] = None) -> Optional[TapeSnapshot]:
        params = self.params
        now_et = to_et(now)
        if self.max_now is not None and now < self.max_now - self.trim_margin:
            return None                         # too far back: those prints are gone
        self._apply_until(now)
        if self.max_now is None or now > self.max_now:
            self.max_now = now
        lb = timedelta(minutes=params.lookback_min)
        pm = timedelta(minutes=params.premove_min)
        self._trim(self.max_now - lb - pm - self.trim_margin)

        anchor = now_et - timedelta(microseconds=1)
        sk = (anchor.date(), session_of(anchor))
        sl = self._slots.get(sk) if anchor.date() == self.day else None
        if sl is None:
            return None
        base, head = self._base, self._head
        s0 = sl.start
        s1 = sl.end if sl.end is not None else base + len(self._tr)
        w0 = now - lb
        p0 = w0 - pm
        lo = base + bisect.bisect_right(self._ts, p0, lo=head)
        lw = base + bisect.bisect_right(self._ts, w0, lo=head)
        hi = base + bisect.bisect_right(self._ts, now, lo=head)
        wa, wb = max(lw, s0), min(hi, s1)
        if wb <= wa:
            return None
        win = self._tr[wa - base:wb - base]
        wsigns = self._sg[wa - base:wb - base]
        pa, pb = max(lo, s0), min(lw, s1)
        has_pre = pb > pa
        bj = min(lw, s1) - 1
        before_last = (self._tr[bj - base] if bj >= max(s0, base + head)
                       else sl.last_trimmed)

        ref = before_last.price if before_last is not None else win[0].price
        last = win[-1].price
        ret = pct(last, ref)
        up = ret >= 0
        ext = min(win, key=lambda t: t.price) if up else max(win, key=lambda t: t.price)
        if before_last is not None and ((up and before_last.price <= ext.price)
                                        or (not up and before_last.price >= ext.price)):
            ext = before_last

        w_sh = float(sum(t.size for t in win))
        premove_n = (self._mch[pb - 1 - base] - self._mch[pa - base] + 1) if has_pre else 0
        pre_span = min(params.premove_min,
                       max(0.0, (w0 - max(p0, sl.first_ts)).total_seconds() / 60.0)) if has_pre else 0.0
        pre_sh = self._cum_at(pb) - self._cum_at(pa) if has_pre else 0
        pre_pace = (pre_sh / pre_span) if pre_span > 0 else 0.0
        rel_pre = _ratio(w_sh / params.lookback_min, pre_pace) if has_pre else 0.0

        keys = [minute_key(now - timedelta(minutes=m + 1) + timedelta(microseconds=1))
                for m in range(params.lookback_min)]
        tod_vol = profile.volume_over(keys) if profile else None
        rel_tod = _ratio(w_sh, tod_vol) if tod_vol is not None else rel_pre

        day_bars = self.all_day_bars()
        key = minute_key(now - timedelta(seconds=1))
        prof_normal = profile.normal_at(key, params) if profile else None
        if prof_normal is not None:
            normal = max(params.normal_floor_pct, prof_normal)
        else:
            normal = fallback_normal_pct(self._closes_until(w0, now_et, day_bars, lw),
                                         params.lookback_min, params)

        if large_threshold is not None:
            thr: Optional[float] = large_threshold
        elif pb - pa < params.large_min_n:
            thr = None                          # tape.large_print_threshold: too few prints
        else:
            thr = _sorted_percentile(self._pre_sizes(pa, pb), params.large_q)
        if sl.vw_cache[0] != len(sl.pv):
            sl.vw_cache = (len(sl.pv), sum(sl.pv))
        vw = (sl.vw_cache[1] / sl.vw_vol if sl.vw_vol > 0 else None) or last
        ref_bars = ([self.prior_reg_bar] if self.prior_reg_bar is not None else []) + day_bars
        pc = reference_close(ref_bars, now, prev_close)
        if pc is None:
            pc = self.first_price if self.first_price is not None else last
        sector = _sector_ret(sector_bars, now, params) if sector_bars else None
        p1 = replace(params, bar_min=1)
        slot_bars: list[Bar] = []
        for b in reversed(day_bars):
            if slot_key(b.ts) == sk:
                slot_bars.append(b)
                if len(slot_bars) >= params.hold_bars:
                    break
        slot_bars.reverse()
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
            window_shares=w_sh, premove_n=premove_n, premove_pace=pre_pace,
            normal_move_pct=normal, has_tod_volume=tod_vol is not None,
            session_pct=pct(last, pc), session_pct_hold=hold, day_move_start=dms)

    def _closes_until(self, w0: datetime, now_et: datetime, day_bars: Sequence[Bar],
                      lw: int) -> list[float]:
        """Closes of ``bars_from_trades(today's prints with ts ≤ w0)``, last
        ``fallback_normal_bars`` of them (tape.snapshot_from_trades' fallback normal)."""
        n = self.params.fallback_normal_bars
        if self.day != now_et.date():
            return []
        m0 = _minute(w0)
        full = [b.close for b in day_bars if b.ts < m0][-n:]
        j = lw - 1 - self._base                 # the last print at or before w0
        if j >= self._head and self._tr[j].ts >= m0:
            full.append(self._tr[j].price)
        return full[-n:]


# ------------------------------------------------------------------ live tape

@dataclass(frozen=True)
class LiveTapeConfig:
    tape_params: TapeParams = field(default_factory=TapeParams)
    detector_params: DetectorParams = field(default_factory=DetectorParams)
    trade_stale_s: float = 90.0              # trades mode while a print arrived this recently
    eval_on_update: bool = True
    min_eval_interval_s: float = 1.0         # per ticker, for evaluations on a print
    keep_bar_days: int = 3                   # distinct ET dates of bars kept in memory


@dataclass
class _Ticker:
    symbol: str
    tape: TradeTape
    bars: list[Bar] = field(default_factory=list)          # fed bars (REST / recorder)
    quote: Any = None
    prev_close: Optional[float] = None
    prev_close_day: Optional[date] = None
    profile: Optional[TodProfile] = None
    large_threshold: Optional[float] = None
    sector: Optional[str] = None
    last_trade_at: Optional[datetime] = None
    last_eval: Optional[datetime] = None
    snap: Optional[TapeSnapshot] = None
    evals: int = 0
    fires: int = 0


class LiveTape:
    """Per-ticker live tape + the P0 detector. See the module doc.

    ``on_breakout`` (sync) is called once per detector fire; every feed method also
    returns the breakouts it produced."""

    def __init__(self, config: LiveTapeConfig = LiveTapeConfig(), *,
                 on_breakout: Optional[Callable[[Breakout], Any]] = None,
                 detector: Optional[Detector] = None):
        self.cfg = config
        self.detector = detector or Detector(config.detector_params)
        self._on_breakout = on_breakout
        self._t: dict[str, _Ticker] = {}
        self.callback_errors = 0

    # ---------------------------------------------------------- setup

    def _get(self, ticker: str) -> _Ticker:
        k = ticker.upper()
        st = self._t.get(k)
        if st is None:
            st = self._t[k] = _Ticker(symbol=k, tape=TradeTape(self.cfg.tape_params))
        return st

    @property
    def tickers(self) -> list[str]:
        return sorted(self._t)

    def set_prev_close(self, ticker: str, price: Optional[float],
                       day: Optional[date] = None) -> None:
        """The prior regular close, used for readings dated ``day`` (None = any day),
        exactly like replay's ``prev_close`` / ``prev_close_date``."""
        st = self._get(ticker)
        st.prev_close, st.prev_close_day = price, day

    def set_profile(self, ticker: str, profile: Optional[TodProfile]) -> None:
        self._get(ticker).profile = profile

    def set_large_threshold(self, ticker: str, threshold: Optional[float]) -> None:
        self._get(ticker).large_threshold = threshold

    def set_sector(self, ticker: str, etf: Optional[str]) -> None:
        """Sector ETF whose bars give ``sector_ret_pct`` (feed the ETF like any ticker)."""
        self._get(ticker).sector = etf.upper() if etf else None
        if etf:
            self._get(etf)

    def drop(self, ticker: str) -> None:
        self._t.pop(ticker.upper(), None)

    # ---------------------------------------------------------- feeds

    def on_quote(self, ticker: str, quote: Any) -> None:
        self._get(ticker).quote = quote

    def on_trade(self, ticker: str, trade: Trade) -> list[Breakout]:
        st = self._get(ticker)
        st.tape.add(trade)
        st.last_trade_at = trade.ts if st.last_trade_at is None else max(st.last_trade_at, trade.ts)
        if not self.cfg.eval_on_update:
            return []
        if st.last_eval is not None and (
                trade.ts < st.last_eval
                or (trade.ts - st.last_eval).total_seconds() < self.cfg.min_eval_interval_s):
            return []
        return self._eval_trades(st, trade.ts)

    def on_bar(self, ticker: str, bar: Bar) -> list[Breakout]:
        """A completed 1-min bar (``bar.ts`` = bar start). Duplicates of the last
        bar replace it without re-evaluating; older bars are inserted, not evaluated."""
        st = self._get(ticker)
        to_et(bar.ts)
        bars = st.bars
        if bars and bar.ts <= bars[-1].ts:
            i = bisect.bisect_left([b.ts for b in bars], bar.ts)
            if i < len(bars) and bars[i].ts == bar.ts:
                bars[i] = bar
            else:
                bars.insert(i, bar)
            return []
        new_day = bool(bars) and to_et(bars[-1].ts).date() != to_et(bar.ts).date()
        bars.append(bar)
        if new_day:
            self._trim_bars(st)
        now = bar.ts + timedelta(minutes=self.cfg.tape_params.bar_min)
        if self._trades_mode(st, now):
            return []
        return self._eval_bars(st)

    def tick(self, now: datetime) -> list[Breakout]:
        """Clock-driven evaluation of every ticker in trades mode."""
        out: list[Breakout] = []
        for st in list(self._t.values()):
            if self._trades_mode(st, now) and (st.last_eval is None or now >= st.last_eval):
                out += self._eval_trades(st, now)
        return out

    # ---------------------------------------------------------- reads

    def latest_snapshot(self, ticker: str) -> Optional[TapeSnapshot]:
        st = self._t.get(ticker.upper())
        return st.snap if st else None

    def latest_features(self, ticker: str) -> Optional[TapeFeatures]:
        s = self.latest_snapshot(ticker)
        return s.features if s else None

    def last_price(self, ticker: str) -> Optional[float]:
        st = self._t.get(ticker.upper())
        if st is None:
            return None
        cands: list[tuple[datetime, float]] = []
        lt = st.tape.last_trade
        pend = st.tape.pending_last()
        for t in (lt, pend):
            if t is not None:
                cands.append((t.ts, t.price))
        if st.bars:
            b = st.bars[-1]
            cands.append((b.ts + timedelta(minutes=self.cfg.tape_params.bar_min), b.close))
        return max(cands, key=lambda c: c[0])[1] if cands else None

    def latest_breakout_view(self, ticker: str, now: datetime) -> Optional[Breakout]:
        """The tape's current reading as a Breakout, for a webhook event with no
        detector fire. Never touches the detector (no debounce side effects).
        Direction: the day-move's when |session %| ≥ day_move_pct, else the
        lookback move's. None with no reading or outside 04:00–20:00."""
        st = self._t.get(ticker.upper())
        if st is None:
            return None
        snap: Optional[TapeSnapshot] = None
        if self._trades_mode(st, now):
            snap = self._trade_snapshot(st, now)
        if snap is None:
            snap = st.snap
        if snap is None or snap.session == "closed":
            return None
        dm = abs(snap.session_pct or 0.0) >= self.cfg.detector_params.day_move_pct
        route = "day_move" if dm else "impulse"
        start = snap.day_move_start if dm and snap.day_move_start else snap.move_start
        return Breakout(ticker=st.symbol, ts=snap.features.ts, move_start=start,
                        direction=breakout_direction(snap, route),  # type: ignore[arg-type]
                        features=snap.features, session=snap.session)  # type: ignore[arg-type]

    def bars(self, ticker: str, start: datetime, end: datetime) -> list[Bar]:
        """1-min bars held in memory with start ≤ ts < end, sorted: fed bars (Tradier)
        win; minutes they don't cover come from the stream's prints (today only;
        the current minute's bar may still be building)."""
        st = self._t.get(ticker.upper())
        if st is None:
            return []
        by: dict[datetime, Bar] = {}
        for b in st.tape.all_day_bars():
            by[b.ts] = b
        for b in st.bars:
            by[b.ts] = b
        return [by[k] for k in sorted(by) if start <= by[k].ts < end]

    def status(self) -> dict:
        return {"callback_errors": self.callback_errors,
                "tickers": {k: {"mode": ("trades" if st.last_eval is not None
                                         and self._trades_mode(st, st.last_eval) else "bars"),
                                "evals": st.evals, "fires": st.fires,
                                "prints": st.tape.applied, "out_of_order": st.tape.out_of_order,
                                "bars": len(st.bars),
                                "last_eval": st.last_eval.isoformat() if st.last_eval else None}
                            for k, st in self._t.items()}}

    # ---------------------------------------------------------- internals

    def _trades_mode(self, st: _Ticker, now: datetime) -> bool:
        return (st.last_trade_at is not None
                and (now - st.last_trade_at).total_seconds() <= self.cfg.trade_stale_s)

    def _prev_close_for(self, st: _Ticker, d: date) -> Optional[float]:
        return st.prev_close if (st.prev_close_day is None or st.prev_close_day == d) else None

    def _sector_bars(self, st: _Ticker) -> Optional[list[Bar]]:
        if not st.sector:
            return None
        sec = self._t.get(st.sector)
        if sec is None:
            return None
        if sec.bars:
            return sec.bars
        return sec.tape.all_day_bars() or None

    def _trade_snapshot(self, st: _Ticker, now: datetime) -> Optional[TapeSnapshot]:
        return st.tape.snapshot(now, profile=st.profile,
                                prev_close=self._prev_close_for(st, to_et(now).date()),
                                sector_bars=self._sector_bars(st),
                                large_threshold=st.large_threshold)

    def _eval_trades(self, st: _Ticker, now: datetime) -> list[Breakout]:
        st.last_eval = now
        snap = self._trade_snapshot(st, now)
        return self._step(st, snap)

    def _eval_bars(self, st: _Ticker) -> list[Breakout]:
        last = st.bars[-1]
        sb = self._sector_bars(st)
        if sb is not None:
            sb = [b for b in sb if b.ts <= last.ts]
        snap = snapshot_from_bars(st.bars, profile=st.profile,
                                  prev_close=self._prev_close_for(st, to_et(last.ts).date()),
                                  sector_bars=sb, params=self.cfg.tape_params)
        st.last_eval = last.ts + timedelta(minutes=self.cfg.tape_params.bar_min)
        return self._step(st, snap)

    def _step(self, st: _Ticker, snap: Optional[TapeSnapshot]) -> list[Breakout]:
        if snap is None or snap.session == "closed":
            return []
        st.snap = snap
        st.evals += 1
        bo = self.detector.step(st.symbol, snap)
        if bo is None:
            return []
        st.fires += 1
        if self._on_breakout is not None:
            try:
                self._on_breakout(bo)
            except Exception:
                self.callback_errors += 1
                logger.exception("on_breakout callback failed for %s", st.symbol)
        return [bo]

    def _trim_bars(self, st: _Ticker) -> None:
        keep = self.cfg.keep_bar_days
        if keep <= 0 or len(st.bars) < 2:
            return
        days: list[date] = []
        for b in reversed(st.bars):
            d = to_et(b.ts).date()
            if not days or days[-1] != d:
                days.append(d)
                if len(days) > keep:
                    cut = days[keep - 1]
                    st.bars[:] = [x for x in st.bars if to_et(x.ts).date() >= cut]
                    return
