"""Baseline predictors the decision rules must beat (spec §8.1 (c), §7.4, §17).

A rule version ships only if it beats **all three** on the golden set:
- `coin_flip`     — up/down at random (seeded, so a run is reproducible);
- `follow_regime` — "just follow the market": `case.regime`, QQQ's move from
  the prior regular close to the last bar before `move_start` (±0.4 %; golden's
  `regime_at`) — what was knowable then, not the day's close-to-close;
- `tape_momentum` — "the move keeps going": the sign of the stock's price over the
  last N minutes (completed bars only) at the same timestamps decide used. The
  golden set is selected on 3–5 %+ moves, so continuation is the bar a rule must
  clear to show the news/explain step adds anything (reviewer, 2026-12-20).
Path B's per-name LLM direction read was ~47 % — a coin flip — which is why
these two are the bar.

Both return `contracts.Decision` so the scorecard treats them like any rule.
Conviction/100 is read as P(direction right) for calibration: the coin is 50;
the regime follower uses a fixed `REGIME_CONVICTION`. Direction "none" =
abstain (state quiet, conviction 0). Pure, offline, no Path B imports.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Callable, Mapping, Optional, Sequence

from app.path_a.contracts import Bar, Decision, GoldenCase

COIN_VERSION = "baseline_coin"
REGIME_VERSION = "baseline_regime"
MOMENTUM_VERSION = "baseline_tape_momentum"
MOMENTUM_CONVICTION = 55
MOMENTUM_DEFAULTS = {
    "lookback_min": 5,         # N: price change over the last N minutes
    "flat_pct": 0.05,          # |change| below this % → abstain
}
COIN_CONVICTION = 50
REGIME_CONVICTION = 60


def coin_flip(case: GoldenCase, seed: int = 0) -> Decision:
    """Seeded coin: the same (case_id, seed) always gives the same call.

    Seeds `random.Random` with a string, which is stable across processes
    (unlike `hash()`, which PYTHONHASHSEED randomises).
    """
    rng = random.Random(f"{seed}:{case.case_id}")
    direction = "up" if rng.random() < 0.5 else "down"
    return Decision(
        ticker=case.ticker, ts=case.move_start, state="watch", direction=direction,
        conviction=COIN_CONVICTION, character="unclear", expected_move_pct=0.0,
        horizon_min=30, reasons=[f"case:{case.case_id}", f"coin flip (seed {seed})"],
        rule_version=COIN_VERSION)


def follow_regime(case: GoldenCase) -> Decision:
    """Call the market's direction as of move_start; abstain when unknown/flat."""
    reg = case.regime if case.regime in ("up", "down") else "none"
    called = reg != "none"
    return Decision(
        ticker=case.ticker, ts=case.move_start,
        state="watch" if called else "quiet", direction=reg,
        conviction=REGIME_CONVICTION if called else 0, character="unclear",
        expected_move_pct=0.0, horizon_min=30,
        reasons=[f"case:{case.case_id}",
                 f"follow the regime ({case.regime or 'unknown'})"],
        rule_version=REGIME_VERSION)


def _interval(bars: Sequence[Bar]) -> timedelta:
    """Bar length: the smallest gap between consecutive bar starts (1 min default)."""
    gaps = [b.ts - a.ts for a, b in zip(bars, bars[1:]) if b.ts > a.ts]
    return min(gaps) if gaps else timedelta(minutes=1)


def _close_as_of(bars: Sequence[Bar], t: datetime, step: timedelta) -> Optional[float]:
    """Close of the last bar *completed* by t (bar start + length ≤ t)."""
    done = [b for b in bars if b.ts + step <= t]
    return max(done, key=lambda b: b.ts).close if done else None


def tape_momentum(case: GoldenCase, bars: Sequence[Bar], at: datetime,
                  settings: Optional[dict] = None) -> Decision:
    """Call the direction of the price over the last N minutes before `at`.

    Uses completed bars only (a bar counts once start + length ≤ at), so nothing
    after `at` is read. Price now = the last completed close; price then = the
    last close completed by at − N min. Abstains (direction "none", quiet, 0) when
    either is missing or the change is under `flat_pct`.
    """
    s = {**MOMENTUM_DEFAULTS, **(settings or {})}
    n = s["lookback_min"]
    ordered = sorted(bars, key=lambda b: b.ts)
    step = _interval(ordered)
    now_px = _close_as_of(ordered, at, step)
    then_px = _close_as_of(ordered, at - timedelta(minutes=n), step)
    chg = ((now_px / then_px - 1.0) * 100.0) if now_px and then_px else None
    if chg is None or abs(chg) < s["flat_pct"]:
        direction, state, conv = "none", "quiet", 0
        why = "no completed bars" if chg is None else f"flat ({chg:+.2f} %)"
    else:
        direction = "up" if chg > 0 else "down"
        state, conv, why = "watch", MOMENTUM_CONVICTION, f"{chg:+.2f} %"
    return Decision(
        ticker=case.ticker, ts=at, state=state, direction=direction, conviction=conv,
        character="unclear", expected_move_pct=0.0, horizon_min=30,
        reasons=[f"case:{case.case_id}", f"tape momentum over {n} min: {why}"],
        rule_version=MOMENTUM_VERSION)


BASELINES: dict[str, Callable[..., Decision]] = {
    COIN_VERSION: coin_flip,
    REGIME_VERSION: follow_regime,
    MOMENTUM_VERSION: tape_momentum,
}


def run_baseline(name: str, cases: Sequence[GoldenCase], seed: int = 0, *,
                 bars: Optional[Mapping[str, Sequence[Bar]]] = None,
                 at: Optional[Mapping[str, datetime]] = None,
                 settings: Optional[dict] = None) -> list[Decision]:
    """One baseline over every case, in case order.

    `tape_momentum` needs `bars` and `at` keyed by case_id (`at` = the timestamp
    decide used for that case; default case.move_start). A case with no bars
    abstains.
    """
    if name == COIN_VERSION:
        return [coin_flip(c, seed) for c in cases]
    if name == REGIME_VERSION:
        return [follow_regime(c) for c in cases]
    if name == MOMENTUM_VERSION:
        bars, at = bars or {}, at or {}
        return [tape_momentum(c, bars.get(c.case_id, ()), at.get(c.case_id, c.move_start),
                              settings) for c in cases]
    raise KeyError(f"unknown baseline {name!r}; known: {sorted(BASELINES)}")
