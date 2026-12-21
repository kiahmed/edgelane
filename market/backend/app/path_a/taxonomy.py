"""Event taxonomy and reaction profiles (spec §5C rows 1–3, §5A step 4).

Each `EventType` carries a *reaction profile*: how big its moves typically are,
how often they continue, how long the impulse lasts and how much it gives back.
The decision (decide.py) starts its projection from this base rate.

Two sources, in order of trust:
1. **Learned** from graded golden cases (`learn_profiles`), per event type, once a
   type has at least `min_samples` cases — blended toward the default so a small
   sample can't swing the profile (shrinkage).
2. **Defaults** (`DEFAULT_PROFILES`) — conservative, hand-set priors used until
   the golden set is big enough. They lean small (moves, continuation) on
   purpose: an over-optimistic prior would over-trade (spec §17 "over-trading on
   noise"). Research anchors: news moves tend to continue, no-news moves tend to
   reverse (Jiang, Li & Wang); the market digests news in ~30 min (Gao, Han, Li &
   Zhou) — so impulses are set at 10–30 min with 35–60 % give-back.

Also here: the **novelty rule** (§5C row 1) — repeats of an old story score low
novelty and can't trigger.

Pure module: no I/O, no Path B imports (§3 C1).
"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Iterable, Optional, Sequence

from app.path_a.contracts import EventType, GoldenCase, NewsItem


@dataclass(frozen=True)
class ReactionProfile:
    """How a stock typically reacts to one event type (spec §5C row 2).

    typical_move_pct  median absolute move from start to the impulse peak, %
    continuation_rate share of moves still held / extended at +60 min (0…1)
    impulse_min       median minutes from move start to the impulse peak
    giveback_pct      median retrace from the peak by +30 min, % of the move
    trend_day_rate    share of moves that became a sustained trend day (0…1)
    stock_specific    True when the event is about this company (not macro)
    n                 graded cases behind the numbers (0 = pure default)
    source            "default" | "learned"
    """
    event_type: EventType
    typical_move_pct: float
    continuation_rate: float
    impulse_min: int
    giveback_pct: float
    trend_day_rate: float
    stock_specific: bool = True
    n: int = 0
    source: str = "default"


def _p(et: EventType, move: float, cont: float, imp: int, give: float,
       trend: float, specific: bool = True) -> ReactionProfile:
    return ReactionProfile(et, move, cont, imp, give, trend, specific)


# Conservative priors (see module docstring). Tuned on the golden set (§7.4).
DEFAULT_PROFILES: dict[EventType, ReactionProfile] = {
    p.event_type: p for p in (
        _p(EventType.EARNINGS, 5.0, 0.55, 30, 35.0, 0.35),
        _p(EventType.GUIDANCE, 4.0, 0.55, 30, 35.0, 0.35),
        _p(EventType.ANALYST, 2.5, 0.40, 15, 50.0, 0.15),
        _p(EventType.MNA, 6.0, 0.60, 15, 20.0, 0.40),
        _p(EventType.REGULATORY, 5.0, 0.50, 20, 35.0, 0.30),
        _p(EventType.CONTRACT, 3.0, 0.45, 15, 45.0, 0.20),
        _p(EventType.PRODUCT, 3.0, 0.45, 15, 45.0, 0.20),
        _p(EventType.EXEC_CHANGE, 3.0, 0.40, 15, 50.0, 0.15),
        _p(EventType.LEGAL, 3.0, 0.40, 20, 45.0, 0.20),
        _p(EventType.OFFERING, 4.0, 0.55, 20, 35.0, 0.30),
        _p(EventType.BUYBACK, 2.0, 0.40, 15, 50.0, 0.15),
        _p(EventType.INDEX, 3.0, 0.45, 20, 45.0, 0.20),
        _p(EventType.MACRO, 1.5, 0.45, 20, 50.0, 0.25, specific=False),
        _p(EventType.KEY_PERSON, 3.0, 0.35, 10, 55.0, 0.15),
        _p(EventType.OTHER, 2.5, 0.35, 10, 55.0, 0.15, specific=False),
        _p(EventType.NONE, 2.0, 0.30, 10, 60.0, 0.10, specific=False),
    )
}

# Event types that are *about the company* — the only kind that may justify a
# call against the market regime (spec §8.1 (a)).
STOCK_SPECIFIC_TYPES = frozenset(
    et for et, p in DEFAULT_PROFILES.items() if p.stock_specific)

LEARN_DEFAULTS = {
    "min_samples": 8,          # below this a type keeps its default profile
    "prior_weight": 4,         # shrinkage: learned = (n·obs + k·prior)/(n + k)
    "continuation_hold_frac": 0.5,  # held ≥ half the move at +60 min = continued
    "continuation_horizon": "60m",
}


def default_profile(event_type: EventType) -> ReactionProfile:
    """The default profile for a type (OTHER when the type is unknown)."""
    return DEFAULT_PROFILES.get(event_type, DEFAULT_PROFILES[EventType.OTHER])


def is_stock_specific(event_type: EventType) -> bool:
    return event_type in STOCK_SPECIFIC_TYPES


def held_share(case: GoldenCase, horizon: str = "60m") -> Optional[float]:
    """Share of the move still held at `horizon` (1 = at the peak, 0 = back at the
    pre-move price), signed by direction; None when unknown.

    Built golden cases measure `move_pct` from the pre-move anchor but
    `fwd_ret_pct` from the first tradable price, so for those (anchor/start in
    the case notes) golden's `held_fraction` does the conversion. A case without
    those prices is taken as anchor == start.
    """
    from app.path_a.lab.golden import case_prices, held_fraction   # lazy: lab → core only at call
    px = case_prices(case)
    if "anchor" in px and "start" in px:
        return held_fraction(case, horizon)
    fwd = (case.fwd_ret_pct or {}).get(horizon)
    if fwd is None or case.direction not in ("up", "down") or not case.move_pct:
        return None
    sign = 1.0 if case.direction == "up" else -1.0
    return fwd * sign / abs(case.move_pct)


def _continued(case: GoldenCase, hold_frac: float, horizon: str) -> Optional[bool]:
    """Did the move hold at least `hold_frac` of itself at `horizon`? None = unknown."""
    held = held_share(case, horizon)
    return None if held is None else held >= hold_frac


def _blend(obs: Optional[float], prior: float, n: int, k: float) -> float:
    if obs is None or n <= 0:
        return prior
    return (n * obs + k * prior) / (n + k)


def _median(xs: list[float]) -> Optional[float]:
    return statistics.median(xs) if xs else None


def _rate(xs: list[bool]) -> Optional[float]:
    return (sum(xs) / len(xs)) if xs else None


def learn_profile(event_type: EventType, cases: Sequence[GoldenCase],
                  settings: Optional[dict] = None) -> ReactionProfile:
    """Learn one type's profile from its golden cases (§5C "event study").

    Uses medians (robust to one wild case). Below `min_samples` the default is
    returned untouched (with `n` set); above it each field is shrunk toward the
    default by `prior_weight` pseudo-cases. A field missing on a case is skipped
    for that field only.
    """
    s = {**LEARN_DEFAULTS, **(settings or {})}
    prior = default_profile(event_type)
    mine = [c for c in cases if c.event_type == event_type]
    n = len(mine)
    if n < s["min_samples"]:
        return replace(prior, n=n)
    k = float(s["prior_weight"])

    moves = [abs(c.move_pct) for c in mine if c.move_pct is not None]
    peaks = [float(c.peak_min) for c in mine if c.peak_min is not None]
    gives = [c.giveback_pct for c in mine if c.giveback_pct is not None]
    conts = [x for x in (_continued(c, s["continuation_hold_frac"],
                                    s["continuation_horizon"]) for c in mine)
             if x is not None]
    trends = [c.character == "trend_day" for c in mine]
    return ReactionProfile(
        event_type=event_type,
        typical_move_pct=round(_blend(_median(moves), prior.typical_move_pct, len(moves), k), 3),
        continuation_rate=round(_blend(_rate(conts), prior.continuation_rate, len(conts), k), 3),
        impulse_min=int(round(_blend(_median(peaks), prior.impulse_min, len(peaks), k))),
        giveback_pct=round(_blend(_median(gives), prior.giveback_pct, len(gives), k), 3),
        trend_day_rate=round(_blend(_rate(trends), prior.trend_day_rate, len(trends), k), 3),
        stock_specific=prior.stock_specific,
        n=n,
        source="learned",
    )


def learn_profiles(cases: Iterable[GoldenCase], settings: Optional[dict] = None,
                   ticker: Optional[str] = None) -> dict[EventType, ReactionProfile]:
    """Profiles for every event type; `ticker` narrows to one name's history.

    Types with too few cases fall back to `DEFAULT_PROFILES` (§5C). In the lab,
    learn on the *training* cases only — never on the cases being scored.
    """
    pool = [c for c in cases if ticker is None or c.ticker.upper() == ticker.upper()]
    return {et: learn_profile(et, pool, settings) for et in EventType}


# ---------------------------------------------------------------- novelty ----

NOVELTY_DEFAULTS = {
    "min_novelty": 0.5,          # below this an item can't trigger
    "repeat_similarity": 0.5,    # Jaccard on headline words → same story
    "repeat_novelty": 0.15,      # novelty a repeat is capped at
    "lookback_h": 72,            # how far back a story counts as "already told"
    "stale_after_h": 24,         # an item older than this is old news by itself
}

_STOP = frozenset("""a an and as at by for from in into is it its of on or the to
with after over says said report reports reported shares stock stocks inc corp
co ltd new""".split())


def story_words(headline: str) -> frozenset[str]:
    """Normalised content words of a headline (lower-case, no stop words)."""
    words = (w.strip(".") for w in re.findall(r"[a-z0-9$%.]+", (headline or "").lower()))
    return frozenset(w for w in words if w and w not in _STOP)


def similarity(a: str, b: str) -> float:
    """Jaccard similarity of two headlines' content words (0…1)."""
    wa, wb = story_words(a), story_words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def _before(a: Optional[datetime], b: Optional[datetime]) -> bool:
    """True when a < b; unknown or incomparable (naive vs aware) times → False."""
    if a is None or b is None:
        return False
    try:
        return a < b
    except TypeError:
        return False


def is_repeat(item: NewsItem, earlier: Iterable[NewsItem],
              settings: Optional[dict] = None) -> bool:
    """Did an earlier item (same ticker, within the lookback) tell this story?"""
    s = {**NOVELTY_DEFAULTS, **(settings or {})}
    for e in earlier:
        if e is item or e.ticker.upper() != item.ticker.upper():
            continue
        if not _before(e.published_at, item.published_at):
            continue
        if item.published_at - e.published_at > timedelta(hours=s["lookback_h"]):
            continue
        if similarity(e.headline, item.headline) >= s["repeat_similarity"]:
            return True
    return False


def rescore_novelty(items: Sequence[NewsItem], now: Optional[datetime] = None,
                    settings: Optional[dict] = None,
                    history: Sequence[NewsItem] = ()) -> list[NewsItem]:
    """Copies of `items` with novelty lowered for repeats and stale stories.

    A repeat (the same story told earlier, in `items` or `history`) or an item
    older than `stale_after_h` at `now` is capped at `repeat_novelty` (§5C row 1).
    Never raises novelty; order is preserved; inputs are not mutated.
    """
    s = {**NOVELTY_DEFAULTS, **(settings or {})}
    pool = list(history) + list(items)
    out = []
    for it in items:
        nov = it.novelty
        stale = (now is not None
                 and _before(it.published_at, now - timedelta(hours=s["stale_after_h"])))
        if stale or is_repeat(it, pool, s):
            nov = min(nov, s["repeat_novelty"])
        out.append(replace(it, novelty=nov) if nov != it.novelty else it)
    return out


def can_trigger(item: NewsItem, settings: Optional[dict] = None) -> bool:
    """Novelty gate: only a fresh story may trigger (§5C row 1)."""
    s = {**NOVELTY_DEFAULTS, **(settings or {})}
    return item.novelty >= s["min_novelty"] and item.event_type != EventType.NONE
