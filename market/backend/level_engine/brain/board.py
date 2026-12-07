"""The shared board (§8): Evidence rows, this tick's posts, and the day memory.

Agents are plain functions/objects run in a fixed order each tick. Each one
READS the board (posts made earlier this tick, by this pass, plus the day's
memory: spot tape, raw observations, earlier evidence) and POSTS Evidence.
Ordering is what makes one agent's output the next agent's input — e.g. the
watchers read the derivatives agent's posts (§8.2 derivatives_agreement), and
the second watcher reads the first one's `progress` post to decide `stall`.

WEIGHTS is the single table of default evidence weights. Every number is a
starting point to tune in replay (§14, §17); all weights are clipped to [−1, 1]
when an Evidence is built.

Weight formulas (per tick, per post)
------------------------------------
statemachine  contested            range  +contested (0.6)                         §8.5
              lean                 lean   weight 0 — the §7.2 lean enters ℓ as
                                          LEAN_LOGODDS in manager step 2, counted
                                          ONCE per (lean, level, event) identity
                                          through the ledger (log-odds, not weight)
derivatives   wall_pull            up/dn  ±wall_pull_max · strength_mult · _reach(|K−spot|/spot)
                                          (+ magnet: net GEX > 0, − barrier: net GEX < 0)
              dex_skew             up/dn  +dex_skew toward −sign(net DEX)
              flow                 up/dn  +flow_max · |flow score|/100 (compute_flow_direction_score)
              pin                  range  +pin
watchers      progress             side   progress_max · clip(½·progress_frac + ½·pace_ratio·reach)
              hold                 side   hold_max · f  (f = timer/HOLD_MIN while crossed,
                                          1 held/broken, ½ for the opposite failed_*)
              retouch              side   −retouch
              derivatives_agreement side  D · (confirm·(1+agree_amp) − 1)  — D = net
                                          derivatives weight for the side this pass,
                                          confirm ∈ [0,1] from price (pace, hold)
              stall                range  +stall (both paces < stall_ratio over a full window)
premium       strike_pull          up/dn  premium_max · score of the target's strike (fade < 0)
  (2b)        skew_drift           dn/up  skew_max · |tanh(put-skew drift / scale)|

Count once (§8.5 de-dup, EvidenceLedger)
----------------------------------------
Agents re-post a standing fact every tick (net DEX positive, a stall, a wall in
the path). Summing every re-post into ℓ made a weak signal saturate at
w/(1−λ) ≈ 65·w (p ≈ 1.0 on a 0.15 weight). The ledger counts an evidence's
IDENTITY — (agent, kind, scenario, detail key from IDENTITY_DETAIL) — once:
new → its weight; same sign and |Δw| ≤ EVIDENCE_DEDUP_EPS → nothing (the
earlier contribution decays with λ); larger change or a sign flip → only
Δw (so what the identity has added stays its current weight, before decay). An identity not posted this tick (in any pass)
is forgotten, so a fact that comes back counts again. Re-passes (wider window)
only add identities the ledger has not seen — a wider view of a known fact is
the same fact.

The §7.2 lean goes through the same ledger (revised 2026-12-07): its identity
is (statemachine, lean, scenario, reference level, reference event) and its
value is LEAN_LOGODDS (log-odds, passed as `weight=`). Added every tick it
saturated ℓ at LEAN/(1−λ) ≈ 33 (confidence ~1.00 on every call, and a flip
after the thesis broke had to out-wait a ~15-min pile-up). Now a new lean adds
LEAN_LOGODDS once and then decays; a different lean / level / event (crossed_up
→ held_up included) adds once more.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

SCENARIOS = ("up", "down", "range")

WEIGHTS: dict = {
    # [1] state-machine agent
    "contested": 0.6,
    # [2] derivatives agent
    "wall_pull_max": 0.5,
    "wall_strength": {"high": 1.0, "medium": 0.6, "low": 0.3},
    "dex_skew": 0.15,
    "flow_max": 0.4,
    "pin": 0.3,
    # [3]/[4] watchers
    "progress_max": 0.4,
    "min_needed_ppm": 0.05,      # floor on the pace needed to reach T (pts/min)
    "min_pace_min": 2.0,         # need ≥ this many minutes of tape to measure pace
    "hold_max": 0.4,
    "hold_failed_opposite": 0.5,
    "premium_max": 0.4,          # [2b] premium tracker: strike_pull = premium_max · score
    "skew_max": 0.3,             # [2b] premium tracker: skew_drift
    "retouch": 0.4,
    "agree_amp": 0.5,
    "stall": 0.3,
    "stall_ratio": 0.25,         # pace floor, as a fraction of the pace needed to reach T
}


def clip(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return lo if x < lo else hi if x > hi else x


@dataclass(frozen=True)
class Evidence:
    agent: str
    scenario: str
    weight: float
    kind: str
    detail: dict = field(default_factory=dict)
    reason: str = ""
    pass_no: int = 0

    def __post_init__(self) -> None:
        if self.scenario not in SCENARIOS:
            raise ValueError(f"scenario must be one of {SCENARIOS}: {self.scenario!r}")
        try:
            w = float(self.weight)
        except (TypeError, ValueError):
            w = 0.0
        if not math.isfinite(w):
            w = 0.0
        object.__setattr__(self, "weight", round(clip(w), 6))

    def to_row(self) -> dict:
        """lvl_evidence row (the runtime adds trade_date / ts)."""
        return {"agent": self.agent, "scenario": self.scenario, "weight": self.weight,
                "kind": self.kind, "detail": dict(self.detail), "reason": self.reason,
                "pass": self.pass_no}

    @classmethod
    def from_row(cls, row: dict) -> "Evidence | None":
        try:
            return cls(agent=str(row.get("agent") or ""), scenario=row.get("scenario"),
                       weight=float(row.get("weight") or 0.0), kind=str(row.get("kind") or ""),
                       detail=dict(row.get("detail") or {}), reason=str(row.get("reason") or ""),
                       pass_no=int(row.get("pass") or 0))
        except (TypeError, ValueError):
            return None


# detail fields that tell two posts of one (agent, kind, scenario) apart: a
# different wall / strike / level is a different fact, not a re-post
IDENTITY_DETAIL: dict[str, tuple[str, ...]] = {
    "wall_pull": ("wall", "strike"),
    "pin": ("strike",),
    "strike_pull": ("side", "strike"),
    "contested": ("level",),
    "progress": ("target",),
    "hold": ("origin", "state"),
    "retouch": ("origin",),
    "lean": ("level", "event"),
}


def _ident_val(v):
    if isinstance(v, dict):
        return v.get("id", v.get("price"))
    return v


def identity(ev: Evidence) -> tuple:
    """(agent, kind, scenario, *detail key) — what makes a re-post the same fact."""
    d = ev.detail or {}
    return (ev.agent, ev.kind, ev.scenario) + tuple(
        _ident_val(d.get(k)) for k in IDENTITY_DETAIL.get(ev.kind, ()))


class EvidenceLedger:
    """Count-once bookkeeping (§8.5 de-dup): identity → the weight last counted."""

    def __init__(self, eps: float) -> None:
        self.eps = float(eps)
        self.refs: dict[tuple, float] = {}

    def contribution(self, ev: Evidence, repass: bool = False,
                     weight: float | None = None) -> float:
        """The part of `ev.weight` (or of `weight`, e.g. the lean's LEAN_LOGODDS)
        that is NEW relative to what ℓ already holds."""
        w = ev.weight if weight is None else float(weight)
        ref = self.refs.get(identity(ev))
        if ref is None:
            return w
        if repass:                       # a wider view of a fact already counted
            return 0.0
        d = w - ref                      # only the change: the identity's total stays w
        return d if (abs(d) > self.eps or ref * w < 0) else 0.0

    def commit(self, applied: list[tuple], seen: set) -> None:
        """After step 3: counted posts set their reference weight; uncounted ones
        keep the old one; identities posted in no pass this tick are forgotten.
        `applied` items are (ev, c) or (ev, c, value) — value overrides ev.weight
        (the lean's log-odds)."""
        refs = {k: v for k, v in self.refs.items() if k in seen}
        for item in applied:
            ev, c = item[0], item[1]
            k = identity(ev)
            if k not in refs or c != 0:
                refs[k] = ev.weight if len(item) < 3 else float(item[2])
        self.refs = refs


class Board:
    """This tick's posts + the day's memory. Owned by the brain, one per day."""

    def __init__(self) -> None:
        self.ts: datetime | None = None
        self.spot: float | None = None
        self.posts: list[Evidence] = []
        self.tape: list[tuple[datetime, float]] = []          # (ts, spot), whole day
        self.history: list[tuple[datetime, Evidence]] = []   # earlier ticks' posts
        self.obs: dict[str, list[tuple[datetime, float]]] = {}

    # ---- tick lifecycle ----
    def begin_tick(self, ts: datetime, spot: float) -> None:
        self.ts, self.spot = ts, float(spot)
        self.posts = []
        if not self.tape or self.tape[-1][0] < ts:
            self.tape.append((ts, float(spot)))

    def end_tick(self) -> None:
        self.history.extend((self.ts, e) for e in self.posts)
        self.posts = []

    # ---- writes ----
    def post(self, ev: Evidence) -> Evidence:
        self.posts.append(ev)
        return ev

    def post_all(self, evs) -> list[Evidence]:
        out = list(evs)
        self.posts.extend(out)
        return out

    def observe(self, name: str, value: float) -> None:
        """Record a raw per-tick reading (an agent's own memory, e.g. flow score)."""
        series = self.obs.setdefault(name, [])
        if series and series[-1][0] == self.ts:
            series[-1] = (self.ts, float(value))
        else:
            series.append((self.ts, float(value)))

    # ---- reads: this tick ----
    def this_tick(self, agent: str | None = None, kind: str | tuple | None = None,
                  scenario: str | None = None, pass_no: int | None = None) -> list[Evidence]:
        kinds = (kind,) if isinstance(kind, str) else kind
        return [e for e in self.posts
                if (agent is None or e.agent == agent)
                and (kinds is None or e.kind in kinds)
                and (scenario is None or e.scenario == scenario)
                and (pass_no is None or e.pass_no == pass_no)]

    # ---- reads: day memory, windowed ----
    def _since(self, minutes: float) -> datetime | None:
        if self.ts is None:
            return None
        return self.ts - timedelta(minutes=minutes)

    def spots(self, minutes: float) -> list[tuple[datetime, float]]:
        """Tape samples within the last `minutes` (current tick included)."""
        t0 = self._since(minutes)
        return [x for x in self.tape if t0 is None or x[0] >= t0]

    def observations(self, name: str, minutes: float) -> list[float]:
        t0 = self._since(minutes)
        return [v for t, v in self.obs.get(name, []) if t0 is None or t >= t0]

    def recent(self, minutes: float, agent: str | None = None, kind: str | None = None,
               scenario: str | None = None) -> list[tuple[datetime, Evidence]]:
        """Earlier ticks' posts within the last `minutes`."""
        t0 = self._since(minutes)
        return [(t, e) for t, e in self.history
                if (t0 is None or t >= t0)
                and (agent is None or e.agent == agent)
                and (kind is None or e.kind == kind)
                and (scenario is None or e.scenario == scenario)]
