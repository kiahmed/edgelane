"""Path A breakout detector — the §5A step-1 rule (spec §5A, §5B, §5C row 5).

Pure rules + a small per-ticker state (debounce, once-a-day day-move). Input: a
`TapeSnapshot` from `app.path_a.tape` (bars or trades). Output: a `Breakout`
(contracts.py) or None. Two routes; thresholds are `DetectorParams` (lab
defaults, not owner numbers):

- **impulse** — regular session (09:30–16:00 ET) only: |move_z| ≥ `move_x` (the
  lookback move is ≥ X× its normal for the time of day) AND volume ≥
  `volume_y`× its pre-move baseline AND |ret_pct| ≥ `min_move_pct` (an
  absolute floor, so 3× a dead-calm normal is not a breakout). The volume
  baseline is the rolling pre-move window when it covers ≥ `min_premove_min`
  minutes of same-session data, else the time-of-day baseline (the first
  minutes after the open have no same-session pre-move window); neither → no
  fire. This is the "X× normal AND Y× pre-move volume" rule of §5A step 1.
- **day_move** — any open session: the name is ≥ `day_move_pct` % from its
  reference close (the prior session's close; after 16:00 today's close) and
  has **held** it for `TapeParams.hold_min` minutes of closes, on ≥ the share floor in
  the lookback window, with volume confirmation. This is the "≥ 3–5 % with a
  share-count floor" rule (Reflex's tested shape, copied not imported):
  pre-market/after-hours volume is a few % of the regular pace, so a couple of
  prints read as a surge — the share floor (`ext_min_shares`, per ticker
  overridable) and the hold are what stop that; price alone never fires.
  Volume confirmation: pre-market/after ≥ `ext_volume_multiple`× the pre-move
  pace (Reflex: 3) when there is a pre-move window (a gap at the session's
  first prints has none — then the floor alone); regular ≥ `day_volume_y`×
  either baseline. The run away from the close must have begun within
  `day_move_max_age_min` (a slow drift that finally crosses the line is
  stale — the main source of fires on fizzled bursts). Fires **once per
  ticker per ET date per direction** (a gap that
  stays a gap is one event, not one per debounce period).
- **Closed (20:00–04:00):** never fires.
- **Debounce:** no fire of any route for the same ticker within
  `debounce_min` minutes of its last fire.

`Breakout.move_start`: impulse → the extreme opposite the move inside the
lookback window; day_move → `TapeSnapshot.day_move_start` (the bar after the
last close within ~1 % of the reference close, or the session's first bar
for a gap).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal, Mapping, Optional

from app.path_a.contracts import Breakout
from app.path_a.tape import TapeSnapshot, to_et

Route = Literal["impulse", "day_move"]


@dataclass(frozen=True)
class DetectorParams:
    """§5A step-1 thresholds. Lab defaults, not owner numbers.

    Tuned 2026-12-20 on golden_v1 positives + negatives dated before
    `replay.HELD_OUT_FROM` — in practice 5-min cases only (no 1-min case
    predates the cut; 15-min cases were left out: coarse, no negatives).
    Objective: the best hit rate with the negative-fire rate ≤ 10 %. The
    held-out dates (mostly 1-min) were scored once after these were frozen —
    see `replay.HELD_OUT_NOTE` for what is not clean about that split (the
    earlier defaults and the grid were shaped by looking at the 1-min cases and
    all negatives). Re-check on forward shadow data."""
    move_x: float = 8.0                # impulse: |move| ≥ X × normal for the time of day
    volume_y: float = 3.0              # impulse: volume ≥ Y × baseline
    min_move_pct: float = 0.75         # impulse: absolute floor on the lookback move, %
    min_premove_min: int = 5           # same-session pre-move minutes to trust that baseline
    day_move_pct: float = 3.0          # day_move: % from the reference close (spec: 3–5 %)
    ext_volume_multiple: float = 3.0   # day_move pre-market/after: × pre-move pace (Reflex: 3)
    ext_min_shares: int = 1_000        # day_move pre-market/after: shares in the lookback window
    reg_min_shares: int = 10_000       # day_move regular: shares in the lookback window
    day_volume_y: float = 2.0          # day_move regular: volume ≥ this × either baseline
    min_shares_by_ticker: Mapping[str, int] = field(default_factory=dict)  # overrides both floors
    after_hours: bool = True           # day_move also after 16:00
    day_move_max_age_min: Optional[int] = 30    # day_move: the run away from the close must
                                       # have started within this many minutes (None = off)
    debounce_min: int = 15             # no re-fire per ticker within N min


def volume_ratio(snap: TapeSnapshot, params: DetectorParams) -> Optional[float]:
    """The impulse route's volume ratio: pre-move window when it covers enough
    same-session minutes, else the time-of-day baseline, else None (can't test)."""
    f = snap.features
    if snap.premove_minutes >= params.min_premove_min:
        return f.rel_volume_premove
    if snap.has_tod_volume:
        return f.rel_volume
    return None


def impulse_fires(snap: TapeSnapshot, params: DetectorParams) -> bool:
    f = snap.features
    if snap.session != "regular" or snap.direction == "none":
        return False
    vr = volume_ratio(snap, params)
    return (vr is not None and abs(f.move_z) >= params.move_x
            and vr >= params.volume_y and abs(f.ret_pct) >= params.min_move_pct)


def share_floor(snap: TapeSnapshot, ticker: str, params: DetectorParams) -> int:
    over = params.min_shares_by_ticker.get(ticker.upper())
    if over is not None:
        return over
    return params.reg_min_shares if snap.session == "regular" else params.ext_min_shares


def day_move_fires(snap: TapeSnapshot, ticker: str, params: DetectorParams) -> bool:
    """≥ day_move_pct from the reference close, held, on the share floor, with
    volume confirmation (see module doc)."""
    if snap.session == "closed" or (snap.session == "after" and not params.after_hours):
        return False
    sp = snap.session_pct
    if sp is None or abs(sp) < params.day_move_pct:
        return False
    if abs(snap.session_pct_hold) < params.day_move_pct or (snap.session_pct_hold > 0) != (sp > 0):
        return False
    if snap.window_shares < share_floor(snap, ticker, params):
        return False
    if (params.day_move_max_age_min is not None and snap.day_move_start is not None
            and snap.features.ts - snap.day_move_start
            > timedelta(minutes=params.day_move_max_age_min)):
        return False                   # a slow drift that finally crossed the line is stale
    f = snap.features
    if snap.session == "regular":
        ratios = [r for r, ok in ((f.rel_volume_premove,
                                   snap.premove_minutes >= params.min_premove_min),
                                  (f.rel_volume, snap.has_tod_volume)) if ok]
        return not ratios or max(ratios) >= params.day_volume_y
    if snap.premove_n == 0:
        return True                    # the session's first prints: the floor alone
    return f.rel_volume_premove >= params.ext_volume_multiple or (
        snap.has_tod_volume and f.rel_volume >= params.ext_volume_multiple)


def evaluate(snap: TapeSnapshot, ticker: str,
             params: DetectorParams = DetectorParams()) -> Optional[Route]:
    """The stateless §5A step-1 rule for one reading: which route fires, if any."""
    if snap.session == "closed":
        return None
    if impulse_fires(snap, params):
        return "impulse"
    if day_move_fires(snap, ticker, params):
        return "day_move"
    return None


def fires(snap: TapeSnapshot, ticker: str, params: DetectorParams = DetectorParams()) -> bool:
    return evaluate(snap, ticker, params) is not None


def breakout_direction(snap: TapeSnapshot, route: Route) -> str:
    if route == "day_move":
        return "up" if (snap.session_pct or 0) > 0 else "down"
    return snap.direction


def to_breakout(snap: TapeSnapshot, ticker: str, route: Route = "impulse") -> Breakout:
    if snap.session == "closed":
        raise ValueError("no breakout outside 04:00-20:00 ET")
    start = snap.day_move_start if route == "day_move" and snap.day_move_start else snap.move_start
    return Breakout(ticker=ticker.upper(), ts=snap.features.ts, move_start=start,
                    direction=breakout_direction(snap, route),  # type: ignore[arg-type]
                    features=snap.features,
                    session=snap.session)  # type: ignore[arg-type]


@dataclass
class Detector:
    """Debounce + once-a-day day-move around `evaluate` (deterministic; the only
    state is the last fire time per ticker and the day-moves already fired)."""
    params: DetectorParams = field(default_factory=DetectorParams)
    last_fire: dict[str, datetime] = field(default_factory=dict)
    day_fired: set[tuple[str, date, str]] = field(default_factory=set)
    last_route: Optional[Route] = None

    def step(self, ticker: str, snap: Optional[TapeSnapshot]) -> Optional[Breakout]:
        if snap is None:
            return None
        route = evaluate(snap, ticker, self.params)
        if route is None:
            return None
        key = ticker.upper()
        now = snap.features.ts
        day_key = (key, to_et(now).date(), breakout_direction(snap, "day_move"))
        if route == "day_move" and day_key in self.day_fired:
            return None
        prev = self.last_fire.get(key)
        if prev is not None and now - prev < timedelta(minutes=self.params.debounce_min):
            return None
        self.last_fire[key] = now
        if route == "day_move" or abs(snap.session_pct or 0) >= self.params.day_move_pct:
            self.day_fired.add(day_key)        # an impulse past the line also counts as the day's move
        self.last_route = route
        return to_breakout(snap, key, route)
