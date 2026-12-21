"""Path A lab — tape + detector replay over golden cases (spec §5A latency budget, §13 P0).

Replays a case's bars bar by bar through `tape.snapshot_from_bars`
and `detector.Detector`, **with no lookahead**: at step i only `bars[:i+1]` is
passed in, and the reading is stamped at that bar's close (ts + 1 min) — the
earliest moment a bar-fed detector could know it. Then it scores the fires
against the labelled move:

- **hit** — a fire in the case's direction inside the impulse window
  `[move_start − pre_tol_min, move_start + impulse_min]`, where impulse_min is
  the labelled `peak_min` (default 30 when unlabelled, at least `min_impulse_min`).
- **detection lag** — first hit's ts − the labelled `move_start`, seconds. On
  1-min bars the floor is ~60 s (the move's first bar must close); the live
  stream budget is < 5 s (spec §5A), measured later with trades.
- **Coarse cases** — golden keeps 5/15-min bars for dates older than Tradier's
  1-min history. They replay with the same rule on `bar_min`-sized bars
  (`CaseReplay.interval`); the headline numbers are 1-min only, coarse ones
  sit in `GoldenSummary.by_interval` (their lag is bar-quantised).
- **false fires** — fires before `move_start − pre_tol_min` (the quiet stretch
  before the move), and per quiet hour. Cases labelled direction "none" count
  every fire as false.
- **late / wrong-direction fires** — reported, not scored as false.
- **Negative cases** (golden `source="negative"`: a ≥ 1.5 % burst on volume that
  never reached 3 %) — any fire in `[move_start − pre_tol_min, move_start +
  neg_window_min]` is a **negative fire** (the detector would have called a move
  that fizzled). Summaries give the negative-fire rate and **precision** =
  hits ÷ (hits + negative fires), case-level — it depends on the set's mix of
  positives and negatives, so compare it only within one set.
- **Time split** — `split_cases` cuts by ET date at `HELD_OUT_FROM` (no date on
  both sides, so no same-day leakage); thresholds are tuned on the earlier
  dates, and the later dates are the held-out check (`time_split_date` is the
  rule that set the constant).

`replay_trades` is the tick path for when trade data exists (none in P0: Tradier
tick history is a few days deep); `ticks_from_bars` makes deterministic
synthetic prints so that path is exercised. Offline, no network.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, Mapping, Optional, Sequence

from app.path_a.contracts import Bar, Breakout, GoldenCase, TapeFeatures, Trade
from app.path_a.detector import Detector, DetectorParams
from app.path_a.tape import (TapeParams, TodProfile, percentile, snapshot_from_bars,
                             snapshot_from_trades, to_et)


# ---------------------------------------------------------------- loading

def bars_from_file(d: Mapping[str, Any]) -> list[Bar]:
    """Bars from golden's bar-file dict (`tests/research/path_a/bars/<case_id>.json`)."""
    out = []
    for b in d.get("bars") or []:
        ts = datetime.fromisoformat(b["ts"])
        to_et(ts)                                       # refuses naive times
        out.append(Bar(ts=ts, open=float(b["open"]), high=float(b["high"]),
                       low=float(b["low"]), close=float(b["close"]),
                       volume=int(b.get("volume") or 0),
                       vwap=float(b["vwap"]) if b.get("vwap") is not None else None))
    out.sort(key=lambda b: b.ts)
    return out


def profile_from_file(d: Mapping[str, Any]) -> Optional[TodProfile]:
    """Time-of-day baseline from golden's `baseline_vol` ('HH:MM' → median 1-min
    volume) and, when stored, `baseline_absret` ('HH:MM' → median |lookback
    return| %, built with `tape.build_tod_profile`)."""
    bv = d.get("baseline_vol") or {}
    ba = d.get("baseline_absret") or {}
    if not bv and not ba:
        return None
    return TodProfile(volume={k: float(v) for k, v in bv.items()},
                      absret={k: float(v) for k, v in ba.items()},
                      n_days=int(d.get("baseline_n_days") or 0))


# ---------------------------------------------------------------- replays

def replay_bars(ticker: str, bars: Sequence[Bar], *,
                profile: Optional[TodProfile] = None,
                prev_close: Optional[float] = None,
                prev_close_date: Optional[date] = None,
                sector_bars: Optional[Sequence[Bar]] = None,
                params: Optional[DetectorParams] = None,
                tape_params: TapeParams = TapeParams()) -> list[Breakout]:
    """Every breakout a bar-fed detector would have fired, in order, no lookahead.

    `prev_close` applies only to bars dated `prev_close_date` (the case date) —
    bars on an earlier date in the same file get their prior close from the
    bars themselves or not at all."""
    det = Detector(params or DetectorParams())
    out: list[Breakout] = []
    bars = list(bars)
    for i in range(len(bars)):
        known = bars[: i + 1]                          # nothing after this bar
        pc = prev_close if (prev_close_date is None
                            or to_et(known[-1].ts).date() == prev_close_date) else None
        sb = None
        if sector_bars is not None:
            cutoff = known[-1].ts
            sb = [b for b in sector_bars if b.ts <= cutoff]
        snap = snapshot_from_bars(known, profile=profile, prev_close=pc,
                                  sector_bars=sb, params=tape_params)
        if snap is None or snap.session == "closed":
            continue
        bo = det.step(ticker, snap)
        if bo is not None:
            out.append(bo)
    return out


def replay_trades(ticker: str, trades: Sequence[Trade], *, step_s: float = 5.0,
                  profile: Optional[TodProfile] = None,
                  prev_close: Optional[float] = None,
                  large_threshold: Optional[float] = None,
                  params: Optional[DetectorParams] = None,
                  tape_params: TapeParams = TapeParams()) -> list[Breakout]:
    """The tick path: evaluate every `step_s` seconds (the live loop's cadence,
    spec §5A step 1), passing only prints with ts ≤ now."""
    trades = sorted(trades, key=lambda t: t.ts)
    if not trades:
        return []
    det = Detector(params or DetectorParams())
    tss = [t.ts for t in trades]
    out: list[Breakout] = []
    now = trades[0].ts + timedelta(seconds=step_s)
    end = trades[-1].ts + timedelta(seconds=step_s)
    while now <= end:
        k = bisect.bisect_right(tss, now)
        snap = snapshot_from_trades(trades[:k], now, profile=profile, prev_close=prev_close,
                                    large_threshold=large_threshold, params=tape_params)
        if snap is not None and snap.session != "closed":
            bo = det.step(ticker, snap)
            if bo is not None:
                out.append(bo)
        now += timedelta(seconds=step_s)
    return out


def ticks_from_bars(bars: Sequence[Bar], prints_per_bar: int = 4,
                    half_spread_pct: float = 0.01) -> list[Trade]:
    """Deterministic synthetic prints for exercising the tick path — NOT market
    data. Each bar's volume is split evenly over prints that go open → the
    opposite extreme (low for an up bar) → a straight walk to the close; prints on
    an up step lift the ask, on a down step hit the bid (so imbalance follows the
    bar's direction by construction)."""
    out: list[Trade] = []
    n = max(3, prints_per_bar)
    for b in bars:
        far = b.low if b.close >= b.open else b.high
        prices = [b.open, far] + [far + (b.close - far) * (j + 1) / (n - 2) for j in range(n - 2)]
        size = max(1, b.volume // n)
        prev = prices[0]
        for j, p in enumerate(prices):
            hs = p * half_spread_pct / 100.0
            bid, ask = p - hs, p + hs
            if p > prev:
                bid, ask = p - 2 * hs, p            # lifted the offer
            elif p < prev:
                bid, ask = p, p + 2 * hs            # hit the bid
            ts = b.ts + timedelta(seconds=(j + 0.5) * 60.0 / n)
            out.append(Trade(ts=ts, price=p, size=size, bid=bid, ask=ask))
            prev = p
    return out


# ---------------------------------------------------------------- scoring

@dataclass(frozen=True)
class ScoreParams:
    pre_tol_min: float = 3.0         # a fire this close before the labelled start still counts
    default_impulse_min: int = 30    # impulse window when peak_min is unlabelled
    min_impulse_min: int = 5         # never score a window shorter than this
    neg_window_min: int = 60         # negatives: a fire this long after the burst = negative fire


@dataclass
class CaseReplay:
    case_id: str
    ticker: str
    session: str
    direction: str                             # the labelled direction ("none" = quiet case)
    interval: str                              # "1min" | "5min" | "15min"
    breakouts: list[Breakout]
    hit: bool
    breakout: Optional[Breakout]               # first right-direction fire in the impulse
    features: Optional[TapeFeatures]           # = breakout.features
    detect_lag_s: Optional[float]              # breakout.ts − case.move_start
    false_fires: int
    quiet_minutes: float
    wrong_dir_fires: int
    late_fires: int
    negative: bool = False                     # a fizzled burst (golden source="negative")
    neg_fired: bool = False                    # negatives: fired inside the fizzle window
    neg_fire: Optional[Breakout] = None
    move_left: Optional[float] = None          # hits: share of the start→peak move still ahead
    fwd_to_peak_pct: Optional[float] = None    # hits: fire close → best later price in the impulse, %
    fwd_30m_pct: Optional[float] = None        # hits: fire close → close 30 min later, %


def _close_at(bars: Sequence[Bar], t: datetime, bm: int) -> Optional[float]:
    """Close of the last bar finished by `t`."""
    px = None
    for b in bars:
        if b.ts + timedelta(minutes=bm) <= t:
            px = b.close
        else:
            break
    return px


def tradeable_left(bars: Sequence[Bar], fire_ts: datetime, move_start: datetime,
                   window_end: datetime, direction: str, bm: int
                   ) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """How much of the move was still ahead when the detector fired (so a late
    hit doesn't read as tradeable). Prices in the move's direction:
    - move_left = (best high/low after the fire, inside the impulse window −
      fire-bar close) ÷ (best high/low over the window − open of the move's
      first bar); ≤ 0 means the fire came after the peak;
    - fwd_to_peak_pct = that best later price vs the fire close, %;
    - fwd_30m_pct = the close 30 min after the fire vs the fire close, %."""
    sign = 1.0 if direction == "up" else -1.0
    fire = _close_at(bars, fire_ts, bm)
    first = next((b for b in bars if b.ts >= move_start), None)
    inwin = [b for b in bars if b.ts >= move_start and b.ts + timedelta(minutes=bm) <= window_end]
    if fire is None or first is None or not inwin:
        return None, None, None
    ext = (lambda b: b.high) if sign > 0 else (lambda b: b.low)
    pick = max if sign > 0 else min
    peak = pick(ext(b) for b in inwin)
    after = [b for b in inwin if b.ts >= fire_ts]
    best = pick(ext(b) for b in after) if after else fire
    best = pick(best, fire)
    full = sign * (peak - first.open)
    left = sign * (best - fire) / full if full > 0 else None
    to_peak = sign * (best / fire - 1.0) * 100.0
    c30 = _close_at(bars, fire_ts + timedelta(minutes=30), bm)
    f30 = sign * (c30 / fire - 1.0) * 100.0 if c30 is not None else None
    return left, to_peak, f30


def is_negative(case: GoldenCase) -> bool:
    """Golden's negative cases (moves that fizzled) — same test as golden.is_negative."""
    return case.source == "negative"


INTERVAL_MIN = {"1min": 1, "5min": 5, "15min": 15}


def score_case(case: GoldenCase, bars: Sequence[Bar], breakouts: Sequence[Breakout],
               sp: ScoreParams = ScoreParams(), interval: str = "1min") -> CaseReplay:
    """Score one case's fires against its label (pure)."""
    ms = case.move_start
    lo = ms - timedelta(minutes=sp.pre_tol_min)
    if is_negative(case):
        return _score_negative(case, bars, breakouts, sp, interval, lo)
    impulse = max(sp.min_impulse_min,
                  case.peak_min if case.peak_min is not None else sp.default_impulse_min)
    hi = ms + timedelta(minutes=impulse)
    labelled = case.direction != "none"
    hit_bo: Optional[Breakout] = None
    false = wrong = late = 0
    for bo in breakouts:
        if not labelled or bo.ts < lo:
            false += 1
        elif bo.ts <= hi:
            if bo.direction == case.direction:
                hit_bo = hit_bo or bo
            else:
                wrong += 1
        else:
            late += 1
    q_end = None if not labelled else lo
    bm = INTERVAL_MIN[interval]
    quiet = sum(bm for b in bars if q_end is None or b.ts + timedelta(minutes=bm) <= q_end)
    left = to_peak = f30 = None
    if hit_bo is not None:
        left, to_peak, f30 = tradeable_left(bars, hit_bo.ts, ms, hi, case.direction, bm)
    return CaseReplay(
        case_id=case.case_id, ticker=case.ticker, session=case.session,
        direction=case.direction, interval=interval, breakouts=list(breakouts), hit=hit_bo is not None, breakout=hit_bo,
        features=hit_bo.features if hit_bo else None,
        detect_lag_s=(hit_bo.ts - ms).total_seconds() if hit_bo else None,
        false_fires=false, quiet_minutes=float(quiet), wrong_dir_fires=wrong, late_fires=late,
        move_left=left, fwd_to_peak_pct=to_peak, fwd_30m_pct=f30)


def _score_negative(case: GoldenCase, bars: Sequence[Bar], breakouts: Sequence[Breakout],
                    sp: ScoreParams, interval: str, lo: datetime) -> CaseReplay:
    hi = case.move_start + timedelta(minutes=sp.neg_window_min)
    inside = [b for b in breakouts if lo <= b.ts <= hi]
    bm = INTERVAL_MIN[interval]
    quiet = sum(bm for b in bars if b.ts + timedelta(minutes=bm) <= lo)
    return CaseReplay(
        case_id=case.case_id, ticker=case.ticker, session=case.session,
        direction=case.direction, interval=interval, breakouts=list(breakouts), hit=False,
        breakout=None, features=None, detect_lag_s=None,
        false_fires=sum(1 for b in breakouts if b.ts < lo), quiet_minutes=float(quiet),
        wrong_dir_fires=0, late_fires=sum(1 for b in breakouts if b.ts > hi),
        negative=True, neg_fired=bool(inside), neg_fire=inside[0] if inside else None)


# ---------------------------------------------------------------- time split

HELD_OUT_FROM = date(2026, 12, 2)    # time_split_date(golden_v1 + neg, 2/3), fixed 2026-12-20
TUNE_FRAC = 2 / 3


def case_date(case: GoldenCase) -> date:
    return to_et(case.move_start).date()


def time_split_date(cases: Sequence[GoldenCase], frac: float = TUNE_FRAC) -> date:
    """The first held-out date: the earliest `frac` of distinct ET dates are
    in-sample, the rest held out (positives and negatives together)."""
    ds = sorted({case_date(c) for c in cases})
    if len(ds) < 2:
        raise ValueError("need cases on at least two dates to split")
    k = min(len(ds) - 1, max(1, round(len(ds) * frac)))
    return ds[k]


def split_cases(cases: Sequence[GoldenCase], cut: date = HELD_OUT_FROM
                ) -> tuple[list[GoldenCase], list[GoldenCase]]:
    """(in_sample, held_out) by ET date of move_start: before `cut` vs on/after it."""
    ins = [c for c in cases if case_date(c) < cut]
    out = [c for c in cases if case_date(c) >= cut]
    return ins, out


def replay_case(case: GoldenCase, *, bar_file: Optional[Mapping[str, Any]] = None,
                params: Optional[DetectorParams] = None,
                tape_params: TapeParams = TapeParams(),
                score_params: ScoreParams = ScoreParams(),
                intervals: Sequence[str] = ("1min", "5min", "15min"),
                ) -> Optional[CaseReplay]:
    """Replay one golden case from its stored bars. None when there is no bar
    file or its interval is not in `intervals` (pass ("1min",) for the true
    latency measurement only)."""
    if bar_file is None:
        from app.path_a.lab import golden          # Path A's own lab module
        try:
            bar_file = golden.load_bar_file(case.case_id)
        except (FileNotFoundError, OSError, ValueError):
            return None
    interval = (bar_file or {}).get("interval") or "1min"
    if bar_file is None or interval not in intervals or interval not in INTERVAL_MIN:
        return None
    tape_params = replace(tape_params, bar_min=INTERVAL_MIN[interval])
    bars = bars_from_file(bar_file)
    if not bars:
        return None
    pc = bar_file.get("prev_close")
    bos = replay_bars(case.ticker, bars, profile=profile_from_file(bar_file),
                      prev_close=float(pc) if pc is not None else None,
                      prev_close_date=to_et(case.move_start).date(),
                      params=params, tape_params=tape_params)
    return score_case(case, bars, bos, score_params, interval)


@dataclass
class GoldenSummary:
    n_cases: int
    n_replayed: int
    n_skipped: int
    hit_rate: Optional[float]                   # over replayed cases with a direction
    median_lag_s: Optional[float]
    p95_lag_s: Optional[float]
    false_fires: int
    false_fires_per_quiet_hour: Optional[float]
    wrong_dir_fires: int
    late_fires: int
    n_neg: int = 0                              # 1-min negatives replayed
    neg_fires: int = 0                          # … that fired inside the fizzle window
    neg_fire_rate: Optional[float] = None
    precision: Optional[float] = None           # hits ÷ (hits + neg_fires), 1-min — set-mix, not live
    median_move_left: Optional[float] = None    # 1-min hits: share of the move still ahead at the fire
    median_fwd_to_peak_pct: Optional[float] = None
    median_fwd_30m_pct: Optional[float] = None
    by_session: dict[str, dict[str, Any]] = field(default_factory=dict)   # 1-min only
    by_interval: dict[str, dict[str, Any]] = field(default_factory=dict)
    results: list[CaseReplay] = field(default_factory=list)


def summarise(results: Sequence[CaseReplay], n_cases: Optional[int] = None) -> GoldenSummary:
    """Hit rate, median / 95th-percentile lag, false fires on quiet stretches,
    negative-fire rate, precision, and how much of the move was left at the fire.
    Headline fields use 1-min cases only (true lag); every interval is also
    summarised in `by_interval`. Positive cases labelled direction "none" are
    excluded from hit rates (golden_v1 has none). Precision = hits ÷ (hits +
    negative fires) depends on the set's mix of positives and negatives — it is
    not a live precision; lead with the negative-fire rate and quiet-hour fires."""
    def _med(xs: list) -> Optional[float]:
        xs = [x for x in xs if x is not None]
        return percentile(xs, 0.5) if xs else None

    def _sum(rs: Sequence[CaseReplay]) -> dict[str, Any]:
        scored = [r for r in rs if not r.negative]
        negs = [r for r in rs if r.negative]
        hits = [r for r in scored if r.hit]
        nf = sum(1 for r in negs if r.neg_fired)
        lags = [r.detect_lag_s for r in hits if r.detect_lag_s is not None]
        quiet_h = sum(r.quiet_minutes for r in rs) / 60.0
        ff = sum(r.false_fires for r in rs)
        return {"n": len(scored), "hits": len(hits),
                "median_move_left": _med([r.move_left for r in hits]),
                "median_fwd_to_peak_pct": _med([r.fwd_to_peak_pct for r in hits]),
                "median_fwd_30m_pct": _med([r.fwd_30m_pct for r in hits]),
                "wrong_dir_fires": sum(r.wrong_dir_fires for r in rs),
                "late_fires": sum(r.late_fires for r in rs),
                "false_fires_per_quiet_hour": ff / quiet_h if quiet_h > 0 else None,
                "hit_rate": len(hits) / len(scored) if scored else None,
                "median_lag_s": percentile(lags, 0.5) if lags else None,
                "p95_lag_s": percentile(lags, 0.95) if lags else None,
                "false_fires": sum(r.false_fires for r in rs),
                "quiet_h": sum(r.quiet_minutes for r in rs) / 60.0,
                "n_neg": len(negs), "neg_fires": nf,
                "neg_fire_rate": nf / len(negs) if negs else None,
                "precision": len(hits) / (len(hits) + nf) if hits or nf else None}

    fine = [r for r in results if r.interval == "1min"]
    directional = [r for r in fine if r.negative or r.direction != "none"]
    top = _sum(directional)
    quiet_h = sum(r.quiet_minutes for r in fine) / 60.0
    ff = sum(r.false_fires for r in fine)
    by: dict[str, dict[str, Any]] = {}
    for s in sorted({r.session for r in directional if not r.negative}):
        by[s] = _sum([r for r in directional if r.session == s])
    by_iv: dict[str, dict[str, Any]] = {}
    for iv in sorted({r.interval for r in results}, key=lambda k: INTERVAL_MIN.get(k, 99)):
        rs = [r for r in results if r.interval == iv]
        d = _sum([r for r in rs if r.negative or r.direction != "none"])
        d["false_fires"] = sum(r.false_fires for r in rs)
        d["quiet_h"] = sum(r.quiet_minutes for r in rs) / 60.0
        d["false_fires_per_quiet_hour"] = (d["false_fires"] / d["quiet_h"]
                                           if d["quiet_h"] > 0 else None)
        by_iv[iv] = d
    n = n_cases if n_cases is not None else len(results)
    return GoldenSummary(
        n_cases=n, n_replayed=len(results), n_skipped=n - len(results),
        hit_rate=top["hit_rate"], median_lag_s=top["median_lag_s"],
        p95_lag_s=top["p95_lag_s"], false_fires=ff,
        false_fires_per_quiet_hour=ff / quiet_h if quiet_h > 0 else None,
        wrong_dir_fires=sum(r.wrong_dir_fires for r in fine),
        late_fires=sum(r.late_fires for r in fine), n_neg=top["n_neg"],
        neg_fires=top["neg_fires"], neg_fire_rate=top["neg_fire_rate"],
        precision=top["precision"], median_move_left=top["median_move_left"],
        median_fwd_to_peak_pct=top["median_fwd_to_peak_pct"],
        median_fwd_30m_pct=top["median_fwd_30m_pct"], by_session=by, by_interval=by_iv,
        results=list(results))


def run_golden(cases: Optional[Sequence[GoldenCase]] = None, *,
               bar_files: Optional[Mapping[str, Mapping[str, Any]]] = None,
               params: Optional[DetectorParams] = None,
               tape_params: TapeParams = TapeParams(),
               score_params: ScoreParams = ScoreParams()) -> GoldenSummary:
    """Replay every golden case that has bars (any interval) and summarise.

    `cases` defaults to golden.load_golden() (positives + negatives); `bar_files`
    (case_id → dict) lets tests skip the disk."""
    if cases is None:
        from app.path_a.lab import golden
        cases = golden.load_golden()
    results = []
    for c in cases:
        bf = bar_files.get(c.case_id) if bar_files is not None else None
        if bar_files is not None and bf is None:
            continue
        r = replay_case(c, bar_file=bf, params=params, tape_params=tape_params,
                        score_params=score_params)
        if r is not None:
            results.append(r)
    return summarise(results, n_cases=len(cases))


def format_summary(s: GoldenSummary) -> str:
    """Plain-text report of a golden replay (for the lab run / the lead). Leads
    with the negative-fire rate and quiet-hour fires; precision is labelled
    set-mix, not live."""
    def f(x, unit="", nd=0, scale=1.0):
        return "n/a" if x is None else f"{x * scale:.{nd}f}{unit}"

    def row(name: str, d: Mapping[str, Any]) -> str:
        return (f"  [{name}] negatives fired {d['neg_fires']}/{d['n_neg']} "
                f"({f(d['neg_fire_rate'], '%', 0, 100)}) · quiet fires "
                f"{f(d['false_fires_per_quiet_hour'], '/h', 2)} ({d['false_fires']} in "
                f"{d['quiet_h']:.1f} h) · hits {d['hits']}/{d['n']} · lag median "
                f"{f(d['median_lag_s'], 's')} p95 {f(d['p95_lag_s'], 's')} · move left at "
                f"fire {f(d['median_move_left'], '%', 0, 100)} (to peak "
                f"{f(d['median_fwd_to_peak_pct'], '%', 2)}, +30 min "
                f"{f(d['median_fwd_30m_pct'], '%', 2)}) · late {d['late_fires']} · wrong-dir "
                f"{d['wrong_dir_fires']} · precision {f(d['precision'], '%', 0, 100)} (set-mix, not live)")

    lines = [f"cases {s.n_cases} · replayed {s.n_replayed} · skipped {s.n_skipped} (no bars)"]
    lines += [row(iv, d) for iv, d in s.by_interval.items()]
    for sess, d in s.by_session.items():
        lines.append(f"  1-min {sess}: {d['hits']}/{d['n']} hit · lag median "
                     f"{f(d['median_lag_s'], 's')} · p95 {f(d['p95_lag_s'], 's')}")
    for r in s.results:
        tag = ("NEG!" if r.neg_fired else "neg ") if r.negative else ("HIT " if r.hit else "miss")
        lines.append(f"  {r.case_id:<28} {r.interval:<5} {r.session:<9} {r.direction:<4} "
                     f"{tag} lag {f(r.detect_lag_s, 's'):>6} left {f(r.move_left, '%', 0, 100):>5} "
                     f"false {r.false_fires} wrong {r.wrong_dir_fires} late {r.late_fires}")
    return "\n".join(lines)


HELD_OUT_NOTE = (
    "Held-out = ET dates >= HELD_OUT_FROM, scored once after the 2026-12-20 defaults were "
    "frozen. Tuning used 5-min cases only (no 1-min case predates the cut), so the 5-min row "
    "is the like-for-like check and the 1-min row tests transfer to 1-min bars. Not fully "
    "clean: earlier defaults were fitted on the (now held-out) 1-min positives, and a "
    "diagnostic over all negatives shaped the day_move age guard.")


if __name__ == "__main__":                       # python -m app.path_a.lab.replay
    from app.path_a.lab import golden as _g
    _ins, _out = split_cases(_g.load_golden())
    print(f"== held out (ET dates ≥ {HELD_OUT_FROM}) ==")
    print(HELD_OUT_NOTE)
    print(format_summary(run_golden(_out)))
    print(f"\n== in sample (< {HELD_OUT_FROM}; thresholds tuned here) ==")
    print(format_summary(run_golden(_ins)))
