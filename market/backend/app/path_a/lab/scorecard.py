"""Scorecard for one rule / prompt version over the golden set (spec §7.4, §8.1, §10).

``score(decisions, cases, version) -> contracts.Score``. Decisions are **aligned
with cases** (same order, one per case); a ``{case_id: Decision}`` dict is accepted
too. All math is code (C5). Definitions, each documented where it is computed:

* **call** — a decision with ``state`` in (watch, go) and a direction up/down.
  Direction "none" (or state quiet) is an **abstain**: excluded from the hit rate,
  reported as coverage (agreed with *decide*, 2026-12-20).
* **direction hit-rate (headline) — forward return** — for each call, the price
  from the decision time to +15 min (and +30 min) from the case's bars: price at t
  = close of the last bar that has **ended** by t (no look-ahead). Hit = the sign of
  that return matches the call (a flat return is a miss). Calls whose bars don't
  reach t + horizon are left out (reported as "scorable"). ``Score.direction_hit_rate``,
  "beats coin" and "beats regime" use the +15 min hit (review, 2026-12-20).
* **hit vs labelled move (circular)** — call direction == ``case.direction``. Kept
  for comparison only: the label is the move the case was picked for, so a rule
  that reads the same move scores well by construction.
* **calibration error** — conviction/100 is the predicted P(+15 min forward hit).
  Calls are bucketed by conviction (``CALIBRATION_BUCKETS``); a bucket with fewer
  than ``CALIBRATION_MIN_N`` scorable calls shows n/a, and the error is the
  count-weighted mean |mean predicted − observed| over the buckets with enough
  calls (None when none has). Too few calls to rank versions by it.
* **false-alarm rate** — with golden's negatives in the set: ``go`` on a negative /
  number of negatives (how often a fizzled breakout triggers a ``go``), and
  **precision** = gos on positives / all gos. Without negatives (fallback): among
  ``go`` decisions, the share with no follow-through:
  the stock's ``15m`` forward return (``30m`` when 15m is missing) is not at least
  ``follow_through_pct`` (default 1 %) in the called direction. 15m because the trade
  is the first-minutes impulse and the TP ladder fills there (decide, 2026-12-20).
* **median lead** — for ``go`` decisions, ``case.move_start − decision.ts`` in
  seconds (positive = called before the move started). None when nothing went.
* **stale-source rate** — from the explanations: dropped / (dropped + kept) cited
  sources (§7.3). 0 when no explanation cited anything.
* **cost per case** — total ``Explanation.cost_usd`` / n cases.
* **vs 50 % (continuation-selected set)** — one-sided exact binomial test of +15 min
  forward hits among scorable calls against p = 0.5 (``Score.beats_coin_flip``).
  The golden set is picked on big moves, so continuation alone beats 50 %; this is
  NOT the bar a rule must clear.
* **beats tape momentum** (the bar) — the same paired sign test as below, against
  ``baselines.tape_momentum`` evaluated at the rule's own decision timestamps
  (direction of the last N min of completed bars), both judged by the +15 min
  forward hit (reviewer, 2026-12-20).
* **beats follow-regime** — paired against the follow-the-regime baseline on the
  cases where **both made a call** (``case.regime`` when no baseline decisions are
  given): an exact one-sided sign test (McNemar) on the discordant cases — where
  exactly one of the two was right by its +15 min forward return (each side from
  its own decision time). Abstains on either side are left out, so
  coverage alone can't win or lose it (coverage is reported next to it). Beats when the rule wins more
  discordant cases and the p-value < ``alpha``. Small golden sets will rarely pass
  either test; that is the honest answer, not a bug.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Callable, Mapping, Optional, Sequence, Union

from ..contracts import Decision, Explanation, GoldenCase, Score

#: Conviction buckets [lo, hi) for calibration; aligned with the §8.2 states
#: (watch 50–69, go ≥ 70).
CALIBRATION_BUCKETS: list[tuple[int, int]] = [(0, 50), (50, 70), (70, 85), (85, 101)]
FOLLOW_THROUGH_PCT = 1.0
ALPHA = 0.05
CALIBRATION_MIN_N = 10
HEADLINE_H = 15                       # minutes; 30 is shown next to it
HORIZONS = (15, 30)

#: ``fwd(case, t, minutes) -> % return from t to t + minutes`` (None = can't tell).
FwdFn = Callable[[GoldenCase, datetime, int], Optional[float]]

Decisions = Union[Sequence[Decision], Mapping[str, Decision]]


# ------------------------------------------------------------------ statistics

def binom_sf(k: int, n: int, p: float = 0.5) -> float:
    """P(X ≥ k) for X ~ Binomial(n, p) — the one-sided exact p-value."""
    if n <= 0 or k <= 0:
        return 1.0
    if k > n:
        return 0.0
    return min(1.0, sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k, n + 1)))


# ------------------------------------------------------------------ alignment helpers

def align(decisions: Decisions, cases: Sequence[GoldenCase]) -> list[Optional[Decision]]:
    """One decision (or None) per case, in case order."""
    if isinstance(decisions, Mapping):
        return [decisions.get(c.case_id) for c in cases]
    ds = list(decisions)
    if len(ds) != len(cases):
        raise ValueError(f"{len(ds)} decisions for {len(cases)} cases — must align 1:1")
    return ds


def is_call(d: Optional[Decision]) -> bool:
    return d is not None and d.state in ("watch", "go") and d.direction in ("up", "down")


def is_hit(d: Optional[Decision], c: GoldenCase) -> bool:
    """Hit vs the labelled move (circular — see the module docstring)."""
    return is_call(d) and d.direction == c.direction


# ------------------------------------------------------------------ forward returns

def price_at(bars: Sequence, t: datetime, interval_min: int) -> Optional[float]:
    """Close of the last bar that has ended by ``t`` (bar end = ts + interval)."""
    step = timedelta(minutes=interval_min)
    px: Optional[float] = None
    for b in bars:
        if b.ts + step <= t:
            px = b.close
        else:
            break
    return px


def bars_forward_return(bars: Sequence, interval_min: int, t: datetime,
                        minutes: int) -> Optional[float]:
    """% return from ``t`` to ``t + minutes`` using only bars ended by each time.
    None when there is no price at ``t`` or the bars stop before ``t + minutes``."""
    if not bars or interval_min <= 0:
        return None
    end = t + timedelta(minutes=minutes)
    if bars[-1].ts + timedelta(minutes=interval_min) < end:
        return None
    p0 = price_at(bars, t, interval_min)
    p1 = price_at(bars, end, interval_min)
    if not p0 or p1 is None:
        return None
    return (p1 / p0 - 1.0) * 100.0


@lru_cache(maxsize=1024)
def _case_bars(case_id: str) -> tuple[tuple, int]:
    from . import golden                      # Path A's own lab module (lazy)
    try:
        d = golden.load_bar_file(case_id)
    except (FileNotFoundError, OSError, ValueError):
        return (), 0
    bars = tuple(sorted((golden.bar_from_dict(b) for b in d.get("bars") or []),
                        key=lambda b: b.ts))
    iv = d.get("interval") or ""
    digits = "".join(ch for ch in str(iv) if ch.isdigit())
    return bars, int(digits) if digits else golden.infer_interval_min(bars)


def golden_forward_return(c: GoldenCase, t: datetime, minutes: int) -> Optional[float]:
    """Default ``FwdFn``: from the case's stored bar file (``golden.load_bar_file``)."""
    bars, iv = _case_bars(c.case_id)
    return bars_forward_return(bars, iv, t, minutes)


def fwd_hit(d: Optional[Decision], c: GoldenCase, minutes: int,
            fwd: FwdFn) -> Optional[bool]:
    """True/False = the price moved / didn't move the called way from ``d.ts`` to
    ``d.ts + minutes``; None = not a call, or not scorable."""
    if not is_call(d):
        return None
    r = fwd(c, d.ts, minutes)
    if r is None:
        return None
    return r > 0 if d.direction == "up" else r < 0


def forward_return(c: GoldenCase) -> Optional[float]:
    """The follow-through horizon: 15m, falling back to 30m."""
    for k in ("15m", "30m"):
        v = (c.fwd_ret_pct or {}).get(k)
        if v is not None:
            return float(v)
    return None


def is_false_alarm(d: Decision, c: GoldenCase,
                   follow_through_pct: float = FOLLOW_THROUGH_PCT) -> bool:
    """A ``go`` with no follow-through in its direction (missing forward data = alarm)."""
    r = forward_return(c)
    if r is None or d.direction not in ("up", "down"):
        return True
    signed = r if d.direction == "up" else -r
    return signed < follow_through_pct


@dataclass
class Bucket:
    lo: int
    hi: int
    n: int
    mean_pred: float
    observed: float
    enough: bool = False               # n ≥ CALIBRATION_MIN_N


def calibration_table(pairs: Sequence[tuple[Decision, Optional[bool]]],
                      buckets: Sequence[tuple[int, int]] = CALIBRATION_BUCKETS,
                      min_n: int = CALIBRATION_MIN_N) -> list[Bucket]:
    """Per-bucket predicted vs observed hit-rate over scorable calls.

    ``pairs`` = (decision, hit) with hit None for unscorable calls (left out)."""
    out: list[Bucket] = []
    for lo, hi in buckets:
        rows = [(d, h) for d, h in pairs
                if h is not None and is_call(d) and lo <= d.conviction < hi]
        if not rows:
            out.append(Bucket(lo, hi, 0, float("nan"), float("nan"), False))
            continue
        pred = statistics.fmean(max(0, min(100, d.conviction)) / 100 for d, _ in rows)
        obs = sum(bool(h) for _, h in rows) / len(rows)
        out.append(Bucket(lo, hi, len(rows), pred, obs, len(rows) >= min_n))
    return out


def calibration_error(table: Sequence[Bucket]) -> Optional[float]:
    """Count-weighted |pred − observed| over buckets with enough calls; None if none."""
    ok = [b for b in table if b.enough]
    n = sum(b.n for b in ok)
    if n == 0:
        return None
    return sum(b.n * abs(b.mean_pred - b.observed) for b in ok) / n


def regime_decisions(cases: Sequence[GoldenCase]) -> list[Decision]:
    """Fallback follow-the-regime baseline built from ``case.regime`` (decide's
    ``baselines.follow_regime`` is preferred when available)."""
    out = []
    for c in cases:
        r = c.regime if c.regime in ("up", "down") else "none"
        out.append(Decision(ticker=c.ticker, ts=c.move_start,
                            state="watch" if r != "none" else "quiet", direction=r,
                            conviction=50 if r != "none" else 0, character="unclear",
                            expected_move_pct=0.0, horizon_min=0,
                            reasons=[f"case:{c.case_id}", "follow regime"],
                            rule_version="baseline_regime"))
    return out


@dataclass
class Fwd:
    """Forward-return hit tally at one horizon."""
    minutes: int
    scorable: int = 0                  # calls whose bars reach t + minutes
    hits: int = 0
    mean_signed_pct: Optional[float] = None   # mean return in the called direction

    @property
    def rate(self) -> Optional[float]:
        return self.hits / self.scorable if self.scorable else None


@dataclass
class Detail:
    """Everything ``score`` computed, for the report (``Score`` is the summary).

    ``hits`` / ``label_hit_rate`` are vs the labelled move (circular); the headline
    is ``fwd[15]``."""
    score: Score
    calls: int
    hits: int
    coverage: float
    p_coin: float
    regime_hit_rate: Optional[float]
    discordant_wins: int
    discordant_losses: int
    p_regime: float
    gos: int
    false_alarms: int
    buckets: list[Bucket]
    sources_kept: int
    sources_dropped: int
    sources_verified: int
    neg_n: int = 0                     # negative cases (fired, never became a move)
    neg_calls: int = 0                 # watch/go on them
    neg_gos: int = 0                   # go on them = a false alarm
    precision: Optional[float] = None  # gos on positives / all gos
    pos_n: int = 0
    fwd: dict[int, Fwd] = field(default_factory=dict)
    regime_fwd: Optional[Fwd] = None   # baseline's +15 min forward hit
    momentum_fwd: Optional[Fwd] = None
    momentum_wins: int = 0             # discordant cases vs tape momentum
    momentum_losses: int = 0
    p_momentum: float = 1.0
    beats_momentum: bool = False
    label_hit_rate: Optional[float] = None
    calibration_error: Optional[float] = None   # None = too few calls per bucket


def paired_sign_test(a: Sequence[Optional[bool]], b: Sequence[Optional[bool]]
                     ) -> tuple[int, int, float]:
    """Exact one-sided sign test (McNemar) on cases where both sides made a scorable
    call: ``(wins, losses, p)`` with wins = only ``a`` right, losses = only ``b`` right."""
    both = [(x, y) for x, y in zip(a, b) if x is not None and y is not None]
    wins = sum(x and not y for x, y in both)
    losses = sum(y and not x for x, y in both)
    return wins, losses, binom_sf(wins, wins + losses, 0.5)


def is_negative(c: GoldenCase) -> bool:
    """A false breakout from golden's negative set (``source == "negative"``)."""
    return c.source == "negative"


def score_detail(decisions: Decisions, cases: Sequence[GoldenCase], version: str, *,
                 explanations: Optional[Sequence[Optional[Explanation]]] = None,
                 regime: Optional[Decisions] = None,
                 follow_through_pct: float = FOLLOW_THROUGH_PCT,
                 alpha: float = ALPHA, fwd: Optional[FwdFn] = None,
                 momentum: Optional[Decisions] = None) -> Detail:
    """Compute the scorecard and its working (see the module docstring).

    ``fwd`` gives a case's forward return from a time (default: its golden bar
    file); tests pass their own. ``momentum``: tape-momentum decisions at this
    rule's timestamps, for the "beats tape momentum" test.

    ``cases`` may mix positives with golden's **negatives** (fired, never became a
    move; ``source == "negative"``, ``direction`` = what the stock actually did).
    Hit-rate, calibration and both baseline tests run over **all** cases
    (lead, 2026-12-20). With negatives present, the false-alarm rate is
    ``go`` on a negative / negatives and ``precision`` = gos on positives / all gos;
    without them, the follow-through rule below is the fallback. Lead time uses
    ``go``s on positives only (a negative has no move to lead).
    """
    fwd = fwd or golden_forward_return
    ds = align(decisions, cases)
    rds_all = align(regime, cases) if regime is not None else regime_decisions(cases)
    pairs = [(d, c) for d, c in zip(ds, cases) if d is not None]
    n = len(cases)
    calls = sum(is_call(d) for d in ds)
    hits = sum(is_hit(d, c) for d, c in zip(ds, cases))           # circular
    label_rate = hits / calls if calls else None

    tallies: dict[int, Fwd] = {}
    fh: dict[int, list[Optional[bool]]] = {}
    for h in HORIZONS:
        f = Fwd(h)
        signed: list[float] = []
        fh[h] = []
        for d, c in zip(ds, cases):
            hit = fwd_hit(d, c, h, fwd)
            fh[h].append(hit)
            if hit is None:
                continue
            f.scorable += 1
            f.hits += int(hit)
            r = fwd(c, d.ts, h)
            signed.append(r if d.direction == "up" else -r)
        f.mean_signed_pct = statistics.fmean(signed) if signed else None
        tallies[h] = f
    head = tallies[HEADLINE_H]
    hit_rate = head.rate or 0.0
    p_coin = binom_sf(head.hits, head.scorable, 0.5)

    table = calibration_table([(d, h) for d, h in zip(ds, fh[HEADLINE_H]) if d is not None])
    cal = calibration_error(table)

    pos_gos = [(d, c) for d, c in pairs if d.state == "go" and not is_negative(c)]
    neg_pairs = [(d, c) for d, c in pairs if is_negative(c)]
    neg_n = sum(1 for c in cases if is_negative(c))
    neg_gos = [(d, c) for d, c in neg_pairs if d.state == "go"]
    if neg_n:
        fa_rate = len(neg_gos) / neg_n
        fas = len(neg_gos)
    else:
        fas = sum(is_false_alarm(d, c, follow_through_pct) for d, c in pos_gos)
        fa_rate = fas / len(pos_gos) if pos_gos else 0.0
    all_gos = len(pos_gos) + len(neg_gos)
    precision = len(pos_gos) / all_gos if all_gos else None
    leads = [(c.move_start - d.ts).total_seconds() for d, c in pos_gos]

    rds = rds_all
    r_hits_fwd = [fwd_hit(b, c, HEADLINE_H, fwd) for b, c in zip(rds, cases)]
    rf = Fwd(HEADLINE_H, scorable=sum(h is not None for h in r_hits_fwd),
             hits=sum(bool(h) for h in r_hits_fwd))
    # Only where BOTH made a scorable call. Counting either side's abstain as
    # "wrong" rewards coverage alone: the first golden run had the always-calling
    # coin "beating" the regime, and a selective rule "losing" every case it sat
    # out. Coverage is reported separately.
    wins, losses, p_regime = paired_sign_test(fh[HEADLINE_H], r_hits_fwd)

    mf: Optional[Fwd] = None
    mw = ml = 0
    pm = 1.0
    if momentum is not None:
        mds = align(momentum, cases)
        m_hits = [fwd_hit(b, c, HEADLINE_H, fwd) for b, c in zip(mds, cases)]
        mf = Fwd(HEADLINE_H, scorable=sum(h is not None for h in m_hits),
                 hits=sum(bool(h) for h in m_hits))
        mw, ml, pm = paired_sign_test(fh[HEADLINE_H], m_hits)

    kept = dropped = verified = 0
    cost = 0.0
    for e in explanations or []:
        if e is None:
            continue
        kept += len(e.sources)
        verified += sum(1 for s in e.sources if s.verified)
        dropped += e.dropped_sources
        cost += e.cost_usd
    cited = kept + dropped

    s = Score(
        version=version, n=n,
        direction_hit_rate=round(hit_rate, 4),
        calibration_error=round(cal, 4) if cal is not None else float("nan"),
        false_alarm_rate=round(fa_rate, 4),
        median_lead_s=statistics.median(leads) if leads else None,
        stale_source_rate=round(dropped / cited, 4) if cited else 0.0,
        cost_per_case_usd=round(cost / n, 6) if n else 0.0,
        beats_coin_flip=bool(head.scorable) and hit_rate > 0.5 and p_coin < alpha,
        beats_follow_regime=wins > losses and p_regime < alpha,
    )
    return Detail(score=s, calls=calls, hits=hits, coverage=calls / n if n else 0.0,
                  p_coin=p_coin, regime_hit_rate=rf.rate,
                  discordant_wins=wins, discordant_losses=losses, p_regime=p_regime,
                  gos=len(pos_gos), false_alarms=fas, buckets=table,
                  sources_kept=kept, sources_dropped=dropped, sources_verified=verified,
                  neg_n=neg_n, neg_calls=sum(is_call(d) for d, _ in neg_pairs),
                  neg_gos=len(neg_gos), precision=precision,
                  pos_n=n - neg_n, fwd=tallies, regime_fwd=rf, label_hit_rate=label_rate,
                  calibration_error=cal, momentum_fwd=mf, momentum_wins=mw,
                  momentum_losses=ml, p_momentum=pm,
                  beats_momentum=mw > ml and pm < alpha)


def score(decisions: Decisions, cases: Sequence[GoldenCase], version: str, *,
          explanations: Optional[Sequence[Optional[Explanation]]] = None,
          regime: Optional[Decisions] = None,
          follow_through_pct: float = FOLLOW_THROUGH_PCT, alpha: float = ALPHA,
          fwd: Optional[FwdFn] = None) -> Score:
    """The §7.4 scorecard for one version. See the module docstring for definitions."""
    return score_detail(decisions, cases, version, explanations=explanations,
                        regime=regime, follow_through_pct=follow_through_pct,
                        alpha=alpha, fwd=fwd).score
