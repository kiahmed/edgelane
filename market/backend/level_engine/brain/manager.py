"""[7] Manager (§8.5) + the per-tick pipeline (§8) — the brain.

Pipeline per tick (all plain code, fixed order, deterministic):

  grade every open pick entry on this tick's spot (§12)
  [1] state-machine agent          → contested / lean posts
  [2] derivatives agent            → wall_pull / dex_skew / flow / pin
  [2b] premium tracker            → strike_pull / skew_drift (brain/premium.py)
  [3] up watcher, [4] down watcher → read [2]'s posts (derivatives_agreement) and
                                     each other's progress (stall)
      thin evidence (Σ|w| < THIN_FLOOR) → re-run [2]–[4] over a wider window,
      at most MAX_REPASS times
  [7] manager: decay → lean → evidence → softmax → decide
  [5]/[6] strategy.build_level_picks for the decided call (R/R lives in strategy.py)
  grading: the shown pick's entry (opened the first time a pick_id is shown, then
           tracked on its own to the close); session close → decide + §13 summary

Belief update (§8.5, exactly), per scenario s ∈ {up, down, range}:
  1. ℓ_s ← λ·ℓ_s,  λ = 0.5 ^ (dt / (EVIDENCE_HALF_LIFE_MIN·60))
  2. lean: ℓ_lean += LEAN_LOGODDS — ONCE per lean identity (count once, below)
  3. ℓ_s += EVIDENCE_SCALE · Σ c over the tick's applied evidence for s, where
     c = the post's NEW part (count once, below)
  4. p = softmax(ℓ)

Decisions (spec ambiguities, resolved conservatively)
-----------------------------------------------------
* DECAY uses the ACTUAL dt between this tick's ts and the previous tick's ts
  (not the nominal TICK_SEC): a 40 s gap decays twice as much as a 20 s one, a
  feed outage decays stale beliefs instead of freezing them. First tick: dt=0.
  A tick whose ts does not advance returns None (no double tick).
* RE-PASS: pass k uses window DETAIL_WINDOW_MIN·2^k (pass 1 = 2× as in the
  spec; a pass 2 at the same 2× window would repeat pass 1). Only ONE pass is
  applied in step 3 — the last one run — together with the state-machine posts:
  a re-pass is a wider view of the same agents, so adding every pass would count
  the same signal several times. All passes' rows are output (column `pass`);
  belief.logodds.applied_pass says which counted. Still thin after MAX_REPASS →
  status 'thin' and the call is kept (also no wait → call) — unless the scenario
  has a lean (the level map's structure is standing evidence, so a quiet tick
  with a lean is not "nothing to go on").
* COUNT ONCE (§8.5 de-dup, board.EvidenceLedger): step 3 and the thin sum use
  each post's NEW part — an evidence identity (agent, kind, scenario, detail
  key) adds its weight once while it persists, then only weight changes above
  EVIDENCE_DEDUP_EPS; re-passes add only identities not yet counted. A weak
  standing signal (dex_skew 0.15) re-posted every tick used to saturate ℓ at
  w/(1−λ) ≈ 10 (p ≈ 1.0). Every post is still output; detail.counted /
  weight_applied say what moved ℓ, ledger_ref lets a restart rebuild the ledger.
* LEAN COUNTED ONCE (revised 2026-12-07): the lean row (weight 0) is not
  counted in step 3 or in Σ|w|; step 2 adds LEAN_LOGODDS through the same
  ledger, keyed (lean scenario, reference level, reference event): a new lean
  adds it once, an unchanged one adds nothing (it decays with λ), a different
  scenario / level / event adds once more. Re-added every tick, the lean
  saturated ℓ at LEAN/(1−λ) ≈ 33 — every call read confidence ~1.00 and, once
  the thesis broke, the new direction needed ~15–20 min to out-wait the old
  pile-up. The lean row carries detail.counted / logodds_applied / ledger_ref.
* LEAN SUPERSEDED / FALSIFIED: the lean is ONE standing read of the level map,
  not an independent fact. A lean on another scenario withdraws what earlier
  leans left in ℓ (their decayed contribution, tracked per scenario), and a
  broken thesis invalidation (THESIS_LOCK) withdraws the broken call's lean —
  price contradicted it. Lean none / done leaves it to decay and keeps it as
  the standing read in the ledger, so a lean that flickers off and back (e.g.
  range → done → range at the map's edge) is not re-added. Without this a
  new lean (added once) sat under the residue of the old crossed + held leans
  for ~a half-life (replay: 25–100 ticks of 'no_structure' after a turn).
  Other evidence is untouched. belief.logodds carries lean_retracted and
  lean_contrib / lean_ref (restart rebuilds the lean's share and the standing
  lean from them).
* CALLING: wait → X when p_top − p_second ≥ DECIDE_MARGIN. Changing X → Y
  (Y ≠ X) needs p_Y − p_X ≥ FLIP_MARGIN, MIN_DWELL_MIN since the last change,
  AND p_Y − p_second ≥ DECIDE_MARGIN (a new call must itself be decisive). A
  call never decays back to 'wait' on its own (over-trading guard): it changes
  by flip, or to 'done'. A new call also needs its levels (up: up_target, down:
  down_target, range: both); otherwise the call is kept.
* THESIS LOCK (THESIS_LOCK, revised 2026-12): the goal is to commit to where
  the day is heading, not flip on every evidence wobble. A directional call
  freezes its invalidation level when it is made; while the call stands, that
  level only RATCHETS in the call's direction (up: the scenario's
  invalidation_up when it is higher — a reclaimed level becomes the new floor;
  down: mirror), so hitting a target rolls the call on to the next level with
  a tighter invalidation. The call can change only once spot breaks the frozen
  invalidation by BUFFER_PTS (up: spot < inv − buffer; down: spot > inv +
  buffer); then it goes to the decisive new call (lead ≥ DECIDE_MARGIN, its
  levels known — no dwell, the structure itself broke), else to 'wait'. A range
  call is locked between its bounds (frozen at the call) until spot leaves them
  by BUFFER_PTS. THESIS_LOCK=false restores the probability flip rules below.
* OPEN WAIT (OPEN_WAIT): no first call of the day until some level has
  settled (held / failed / broken) or turned contested — the open's first
  minutes lean on thin evidence.
* STRUCTURE (with THESIS_LOCK): from wait, a directional call also needs the
  scenario's lean on its side (status 'no_structure' otherwise), so a thesis
  the market just broke isn't re-entered on leftover probability.
* OUTSIDE THE MAP (OUTSIDE_MAP_BACK, revised 2026-12-07): above / below every
  level the call is not 'done' — the target is the way BACK to the last level
  (scenario.py) and the invalidation is the day's extreme beyond the map (a
  synthetic level the manager tracks; a new extreme by INVALIDATION_PTS past it
  ends the thesis). The back direction is exempt from the structure gate (there
  is no level event out there) and from TIGHT_BOX_PTS (the box is level ↔
  extreme, not two levels); every other rule — evidence margins, the premium
  tracker on that level's strikes, the thesis lock, grading — is unchanged.
* DONE (OUTSIDE_MAP_BACK=false, v1): zone above_all / below_all → call 'done' (no new call, no pick). Back
  inside the map the call restarts from 'wait' (no dwell — done is not a call).
  No clusters at all → 'wait', status 'no_levels'.
* Targets: up → (up_target, invalidation_up), down → (down_target,
  invalidation_down), range → target = upper bound, invalidation = lower bound.
  A pick's graded entry takes them as they are when the pick is first shown.
  Range bounds: when the range comes from a CONTESTED level E, E's neighbours
  (next below E, next above E) — scenario.py gives the zone's levels, and with
  spot just off E's band that zone has E itself as a bound, so ordinary chop
  around E would "leave" it. Otherwise the scenario's zone targets. The same
  bounds go to the strategy as (up_target, down_target) on range calls, so the
  condor's shorts and the graded zone agree. wait / done → none.
* GRADING (§12) is decoupled from the call: the thesis lock / ratchet / flips
  move the CALL only. Each pick_id shown is one entry graded on price alone
  (brain/grading.py); decision.leg / graded / ungraded_reason describe the
  shown pick's entry.
* confidence = p of the active call (= p_top except while a flip is pending);
  wait / done → None (no call, no confidence; `p` still carries the
  probabilities). The combined bias still gets p_top (its levels vote is 0 then).
* REASON: on a call, the top driver's reason; on wait / done, `wait_reason` —
  why there is no call, from the zone and scenario ("between pml 7,231 and
  yLOD 7,267 — no level tested yet", "testing …", "crossed above … — waiting
  for a hold", "above all levels … — done for the day", "no levels entered").
* TRACE: per (scenario, agent, kind) the brain keeps the decayed cumulative
  contribution to ℓ (the same linear decay as ℓ, so Σ per scenario = ℓ_s). The
  trace lists the top contributors by |contribution|, largest first, each with
  its latest reason — "the evidence that moved ℓ most". `reason` = the top one.
* GRID: the strategy's pick["strategies"] (C1 grid) is moved to
  decision["strategies"] — {} on wait / done / no pick — and is never part of
  the persisted pick (lvl_picks / lvl_legs stay compact).
* STRATEGY: [6] runs after the decision (the pick depends on the call). It is
  a lazy import of level_engine.strategy (a StrategyAgent owned by this brain
  when available); ImportError → no pick, so nothing is graded.
  Any exception inside it → pick None for that tick (logged), never a crash.
* RESTART: on the first tick of a day the brain rebuilds from ctx.day_memory,
  rows strictly before ctx.ts only: ℓ / call / call_since from the last
  lvl_beliefs row, pick entries from lvl_legs, board history + spot tape from
  lvl_evidence (progress rows carry `spot`). Watcher anchors / premium
  baselines and the derivatives' raw readings re-form from the next ticks.
  Replaying the same contexts into a fresh brain reproduces the day exactly.
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import replace as dc_replace
from datetime import datetime

from ..context import BrainOutput
from ..levels import Cluster
from ..state_machine import CONTESTED, SETTLE_STATES, TESTING
from . import derivatives, statemachine_agent
from .bias import CombinedBias
from .premium import PremiumTracker
from .board import SCENARIOS, Board, Evidence, EvidenceLedger, identity
from .day_summary import build_day_summary, merge_transitions
from .grading import Grader
from .watchers import Watcher

log = logging.getLogger("level_engine.brain")

CALLS = SCENARIOS
TRACE_TOP = 5
PRUNE = 1e-4


def _ts(v) -> datetime | None:
    if v is None or isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except ValueError:
        return None


def _lvl(c) -> dict | None:
    return None if c is None else {"id": c.id, "price": c.price, "name": c.name}


def _load_strategy():
    """(pick_fn, reprice_fn, agent) from level_engine.strategy, or Nones."""
    try:
        from .. import strategy as st
    except ImportError:
        return None, None, None
    agent = st.StrategyAgent() if hasattr(st, "StrategyAgent") else None
    pick_fn = agent.pick if agent is not None else getattr(st, "build_level_picks", None)
    return pick_fn, getattr(st, "reprice_pick", None), agent


class Beliefs:
    """Log-odds state + the decision rules of §8.5."""

    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.l = {s: 0.0 for s in SCENARIOS}
        self.contrib: dict[tuple[str, str, str], float] = {}
        self.reasons: dict[tuple[str, str, str], str] = {}
        self.call = "wait"
        self.call_since: datetime | None = None
        self.last_ts: datetime | None = None

    def decay(self, ts: datetime) -> tuple[float, float]:
        dt = 0.0 if self.last_ts is None else max((ts - self.last_ts).total_seconds(), 0.0)
        lam = 0.5 ** (dt / (self.cfg.evidence_half_life_min * 60.0))
        for s in SCENARIOS:
            self.l[s] *= lam
        for k in list(self.contrib):
            v = self.contrib[k] * lam
            if abs(v) < PRUNE:
                del self.contrib[k]
                self.reasons.pop(k, None)
            else:
                self.contrib[k] = v
        self.last_ts = ts
        return lam, dt

    def add(self, scenario: str, amount: float, agent: str, kind: str, reason: str) -> None:
        if amount == 0:
            return
        self.l[scenario] += amount
        k = (scenario, agent, kind)
        self.contrib[k] = self.contrib.get(k, 0.0) + amount
        self.reasons[k] = reason

    def retract(self, scenario: str, agent: str, kind: str) -> float:
        """Take a (scenario, agent, kind)'s decayed contribution back out of ℓ."""
        v = self.contrib.pop((scenario, agent, kind), 0.0)
        self.reasons.pop((scenario, agent, kind), None)
        self.l[scenario] -= v
        return v

    def probs(self) -> dict[str, float]:
        m = max(self.l.values())
        e = {s: math.exp(self.l[s] - m) for s in SCENARIOS}
        z = sum(e.values())
        return {s: e[s] / z for s in SCENARIOS}

    def drivers(self, n: int = TRACE_TOP) -> list[tuple[tuple[str, str, str], float, str]]:
        ranked = sorted(self.contrib.items(), key=lambda kv: (-abs(kv[1]), kv[0]))[:n]
        return [(k, v, self.reasons.get(k, "")) for k, v in ranked]


def px(v) -> str:
    """A level price for people: thousands separators, 0 decimals when whole, else 2."""
    x = float(v)
    return f"{x:,.0f}" if abs(x - round(x)) < 0.005 else f"{x:,.2f}"


def _nm(c) -> str:
    return f"{c.name} {px(c.price)}"


_EVENT_TXT = {
    "held_up": "{l} reclaimed and held", "held_down": "{l} lost and held below",
    "broken_up": "{l} broken upward", "broken_down": "{l} broken downward",
    "failed_down": "support {l} held", "failed_up": "resistance {l} held",
}


def wait_reason(ctx, call: str, status: str, p: dict) -> str:
    """Why there is no call (wait / done), from the zone and scenario — plain words,
    level names + prices: "between pml 7,231 and yLOD 7,267 — no level tested yet"."""
    sc, cfg = ctx.scenario, ctx.cfg
    z = sc.zone
    if z.kind == "none":
        return "no levels entered for today"
    if z.kind in ("above_all", "below_all"):
        edge = z.lower if z.kind == "above_all" else z.upper
        side = "above" if z.kind == "above_all" else "below"
        if not getattr(cfg, "outside_map_back", True):
            return f"{side} all levels ({_nm(edge)}) — done for the day" if edge is not None \
                else f"{side} all levels — done for the day"
        way = "back up" if z.kind == "below_all" else "back down"
        return (f"{side} all levels — watching for a move {way} to {_nm(edge)}"
                if edge is not None else f"{side} all levels")
    lm, ref = ctx.level_map, sc.reference_level

    def tracker(c):
        return lm.tracker(c.id) if (lm is not None and c is not None) else None

    # where price is relative to the levels
    if sc.lean in ("up", "down") and ref is not None:
        if sc.pending:
            tr = tracker(ref)
            held = (tr.hold_sec / 60.0) if tr is not None else 0.0
            side = "above" if sc.lean == "up" else "below"
            where = (f"crossed {side} {_nm(ref)} — waiting for a hold "
                     f"({held:.0f} of {cfg.hold_min:g} min)")
        else:
            where = _EVENT_TXT.get(sc.reference_event, "{l} " + str(sc.reference_event)) \
                .format(l=_nm(ref))
    elif sc.lean == "range" and ref is not None:
        where = f"{_nm(ref)} contested — chop around it"
    elif z.kind == "in_band":
        where = f"inside {z.lower.name} {px(z.lower.price)} band — waiting for a break or hold"
    else:
        testing = [c for c in (z.lower, z.upper)
                   if c is not None and getattr(tracker(c), "state", None) == TESTING]
        if testing:
            c = min(testing, key=lambda c: (abs(float(ctx.spot) - c.price), c.price))
            where = f"testing {_nm(c)} — waiting for a cross and hold"
        else:
            where = f"between {_nm(z.lower)} and {_nm(z.upper)} — no level tested yet"
    if sc.lean not in ("up", "down", "range"):
        return where                     # no lean: the zone says it all
    if sc.pending:
        return where                     # the hold timer is what we are waiting for
    why = {
        "session_close": "session closed",
        "open_wait": "waiting for the first level to settle",
        "invalidated": "the last call's invalidation broke — waiting for a fresh setup",
        "no_structure": "evidence leans the other way — waiting",
        "tight_box": "levels too close together for a direction",
        "thin": "no fresh evidence to act on",
    }.get(status)
    if why is None:
        top = max(SCENARIOS, key=lambda s: (p[s], -SCENARIOS.index(s)))
        why = f"evidence not decisive yet (p {top} {p[top]:.2f})"
    return f"{where}; {why}" if why else where


def range_bounds(sc, level_map):
    """(upper, lower) of a range call. Contested level E → E's neighbours (the
    chop is AROUND E, §9 "range between neighbours"); otherwise the zone's
    targets (scenario up_target / down_target)."""
    up, down = sc.up_target, sc.down_target
    e = sc.reference_level
    if sc.reference_event == CONTESTED and e is not None and level_map is not None:
        up = level_map.next_above(e) or up
        down = level_map.next_below(e) or down
    return up, down


def _targets(sc, call: str, level_map=None):
    if call == "up":
        return sc.up_target, sc.invalidation_up
    if call == "down":
        return sc.down_target, sc.invalidation_down
    if call == "range":
        return range_bounds(sc, level_map)
    return None, None


class LevelBrain:
    """`brain(ctx) -> BrainOutput | None`; `reset_day(trade_date)`."""

    def __init__(self, cfg, strategy="auto") -> None:
        self.cfg = cfg
        if strategy == "auto":
            self._pick_fn, self._reprice_fn, self._strategy_agent = _load_strategy()
        elif strategy is None:
            self._pick_fn = self._reprice_fn = self._strategy_agent = None
        else:                                    # (pick_fn, reprice_fn) — tests / replay
            self._pick_fn, self._reprice_fn = strategy
            self._strategy_agent = None
        self.day = None
        self.reset_day(None)

    # ---- day lifecycle ----
    def reset_day(self, trade_date) -> None:
        self.day = trade_date
        self.board = Board()
        self.beliefs = Beliefs(self.cfg)
        self.ledger = EvidenceLedger(getattr(self.cfg, "evidence_dedup_eps", 0.05))
        self.up, self.down = Watcher("up"), Watcher("down")
        self.premium = PremiumTracker(self.cfg)
        self.bias = CombinedBias(self.cfg)
        self.grader = Grader(self.cfg, self._reprice_fn)
        self.thesis: dict | None = None          # {"call", "inv"| "upper"/"lower": Cluster}
        self.out_extreme: float | None = None    # day's extreme since price left the map
        self.guessing = False                    # the standing call is a best_guess (not locked)
        self.resolved = False                    # a level settled today (OPEN_WAIT)
        self.transitions: list[dict] = []
        self.summary_done = False
        self._needs_restore = True
        if self._strategy_agent is not None and hasattr(self._strategy_agent, "reset_day"):
            self._strategy_agent.reset_day()

    def _memory(self, ctx, table: str, inclusive: bool = False) -> list[dict]:
        try:
            rows = list(ctx.day_memory(table) or [])
        except Exception:                        # unknown table / store down → no memory
            return []
        out = []
        for r in rows:
            t = _ts(r.get("ts") or r.get("opened_at"))
            if t is not None and (t < ctx.ts or (inclusive and t <= ctx.ts)):
                out.append(r)
        return out

    def _restore(self, ctx) -> None:
        beliefs = self._memory(ctx, "beliefs")
        if beliefs:
            last = beliefs[-1]
            lo = last.get("logodds") or {}
            if isinstance(lo, str):
                try:
                    lo = json.loads(lo)
                except ValueError:
                    lo = {}
            lean_c = lo.get("lean_contrib") or {}
            lr = lo.get("lean_ref")
            if lr:                               # the standing lean, even on a lean-none tick
                self.ledger.refs[(statemachine_agent.AGENT, "lean", *lr[0])] = float(lr[1])
            for s in SCENARIOS:
                v = float(lo.get(s) or 0.0)
                self.beliefs.l[s] = v
                lc = float(lean_c.get(s) or 0.0)
                if lc:                           # the lean's share, so a break can withdraw it
                    self.beliefs.contrib[(s, statemachine_agent.AGENT, "lean")] = lc
                    self.beliefs.reasons[(s, statemachine_agent.AGENT, "lean")] = "lean (restored)"
                if v - lc:
                    self.beliefs.contrib[(s, "restored", "prior")] = v - lc
                    self.beliefs.reasons[(s, "restored", "prior")] = "belief restored after restart"
            if last.get("call") in CALLS + ("wait", "done"):
                self.beliefs.call = last["call"]
            self.beliefs.call_since = _ts(lo.get("call_since"))
            self.beliefs.last_ts = _ts(last.get("ts"))
        by_id = {c.id: c for c in ctx.clusters or []}
        if beliefs:
            last = beliefs[-1]
            call = last.get("call")
            t, i = by_id.get(last.get("target_level_id")), by_id.get(last.get("invalidation_level_id"))
            if call in ("up", "down") and i is not None:
                self.thesis = {"call": call, "inv": i}
            elif call == "range" and t is not None and i is not None:
                self.thesis = {"call": call, "upper": t, "lower": i}
        if any(r.get("state") in SETTLE_STATES + (CONTESTED,)
               for r in self._memory(ctx, "level_state", inclusive=True)):
            self.resolved = True
        legs = self._memory(ctx, "legs")
        if legs:
            self.grader.restore(legs, ctx.clusters, self.beliefs.last_ts)
        ev_rows = self._memory(ctx, "evidence")
        last_ev_ts = max((t for t in (_ts(r.get("ts")) for r in ev_rows) if t is not None),
                         default=None)
        for r in ev_rows:
            t, ev = _ts(r.get("ts")), Evidence.from_row(r)
            if ev is None:
                continue
            ref = (ev.detail or {}).get("ledger_ref")
            if t == last_ev_ts and ref is not None:
                self.ledger.refs[identity(ev)] = float(ref)
            self.board.history.append((t, ev))
            sp = (ev.detail or {}).get("spot")
            if ev.kind == "progress" and sp is not None and (not self.board.tape
                                                             or self.board.tape[-1][0] < t):
                self.board.tape.append((t, float(sp)))

    # ---- the decision ----
    def _decide(self, ctx, thin: bool, p: dict) -> tuple[str, str]:
        cfg, sc, b = ctx.cfg, ctx.scenario, self.beliefs
        if sc.zone.kind == "none":
            return "wait", "no_levels"
        if sc.lean == "done":
            return "done", "done"
        cur = "wait" if b.call == "done" else b.call
        # a best guess is never locked: it is re-read from the evidence every
        # tick (2026-12-08 matrix: a coin-flip "up" locked by the thesis lock
        # read every chop / fall as up)
        if getattr(cfg, "always_call", False) and self.guessing and cur in CALLS:
            return self._best_call(ctx, p, keep=cur)
        ranked = sorted(SCENARIOS, key=lambda s: (-p[s], SCENARIOS.index(s)))
        top, second = ranked[0], ranked[1]
        lead = p[top] - p[second]
        tgt, inv = self._targets_for(ctx, top)
        has_levels = tgt is not None and inv is not None
        back = self._back_dir(ctx) == top
        # the lock holds DIRECTIONAL theses only (revised 2026-12-08): a range is
        # "no direction", so clear directional evidence ends it through the
        # normal flip rules below instead of waiting for price to leave a box
        if cfg.thesis_lock and cur in ("up", "down") and self.thesis is not None \
                and self.thesis.get("call") == cur:
            # a contested level is chop, not a held reclaim: it releases the lock
            if not self._thesis_broken(ctx) and sc.lean != "range":
                return cur, "locked"
            if not self._thesis_broken(ctx) and getattr(cfg, "always_call", False):
                return self._best_call(ctx, p)
            # the structure broke: the decisive new call, else wait (no dwell)
            if getattr(cfg, "always_call", False):
                nxt, st = self._best_call(ctx, p, exclude=cur)
                # nothing else has levels (e.g. a fresh extreme beyond the map
                # just broke the way back): one tick of wait, labelled as such
                return (nxt, st) if nxt != "wait" else ("wait", "invalidated")
            if top != cur and lead >= cfg.decide_margin and has_levels and not thin \
                    and (top == "range" or sc.lean == top or back):
                if top in ("up", "down") and not back and self._tight(tgt, inv, cfg):
                    return self._tight_call(sc, ctx, cur)
                return top, "ok"
            return "wait", "invalidated"
        if cur == "wait" and cfg.open_wait and not self.resolved:
            return "wait", "open_wait"
        if cur == "wait" and getattr(cfg, "always_call", False):
            return self._best_call(ctx, p)
        if thin:
            return cur, "thin"
        if cur == "wait":
            if cfg.thesis_lock and top in ("up", "down") and sc.lean != top and not back:
                # commit only with the structure: a directional call needs the
                # level map's lean on its side (a reclaim / loss), so a broken
                # thesis isn't re-entered on leftover probability
                return "wait", "no_structure"
            if top in ("up", "down") and lead >= cfg.decide_margin and has_levels \
                    and not back and self._tight(tgt, inv, cfg):
                return self._tight_call(sc, ctx, "wait")
            return (top if lead >= cfg.decide_margin and has_levels else "wait"), "ok"
        if top != cur and has_levels and lead >= cfg.decide_margin \
                and p[top] - p[cur] >= cfg.flip_margin:
            since = b.call_since
            if since is None or (ctx.ts - since).total_seconds() >= cfg.min_dwell_min * 60.0:
                return top, "ok"
            return cur, "dwell"
        return cur, "ok"

    def _best_call(self, ctx, p: dict, exclude: str | None = None,
                   keep: str | None = None) -> tuple[str, str]:
        """ALWAYS_CALL (2026-12-08, owner): levels are hypotheses, not a
        direction — the engine always shows its best read of where price goes
        next: the most probable scenario that has its levels (target +
        invalidation / range bounds), however slim the lead. `exclude` = the
        call whose thesis just broke. Wait only when no scenario has levels."""
        # near-ties go to range — "no direction" is the honest read when nothing
        # leans (a plain sort would hand a 1/3–1/3–1/3 tie to "up")
        pref = {"range": 0, "up": 1, "down": 2}
        ranked = sorted(SCENARIOS, key=lambda s: (-round(p[s], 2), pref[s]))
        back = self._back_dir(ctx)
        usable = []
        for s_ in ranked:
            if s_ == exclude:
                continue
            tgt, inv = self._targets_for(ctx, s_)
            if tgt is None or inv is None:
                continue
            # outside the map the way back is called only once price has turned
            # (the scenario leans back) — never mid-fall on a guess
            if s_ == back and ctx.scenario.lean != s_:
                continue
            usable.append((s_, tgt, inv))
        # a standing guess holds unless another read beats it by GUESS_MARGIN
        # (no flicker between near-equal guesses)
        top = usable[0][0] if usable else None
        if keep is not None and top is not None and keep != top and \
                any(u[0] == keep for u in usable) and \
                p[keep] >= p[top] - float(getattr(ctx.cfg, "guess_margin", 0.05)):
            usable.sort(key=lambda u: u[0] != keep)
        for s_, tgt, inv in usable:
            if s_ in ("up", "down") and self._back_dir(ctx) != s_ \
                    and self._tight(tgt, inv, ctx.cfg):
                up, dn = range_bounds(ctx.scenario, ctx.level_map)
                if up is not None and dn is not None and exclude != "range":
                    return "range", "tight_box"
                # no box to range in (e.g. in the band of the top / bottom
                # level): the direction is still the best read — not a wait
            lead = p[s_] - max(p[o] for o in SCENARIOS if o != s_)
            return s_, ("ok" if lead >= ctx.cfg.decide_margin else "best_guess")
        if back is not None:
            return "wait", "watching_back"
        return "wait", "no_levels"

    def _back_dir(self, ctx) -> str | None:
        """Outside the map, the direction back to it (below_all → up), else None."""
        if not getattr(ctx.cfg, "outside_map_back", True):
            return None
        k = ctx.scenario.zone.kind
        return "up" if k == "below_all" else "down" if k == "above_all" else None

    def _outside_lean(self, ctx):
        """Outside the map, once price has turned back by INVALIDATION_PTS off
        the day's extreme beyond it, the way back IS the standing structure:
        the scenario leans that way (counted once, like a level lean), so the
        back call can be made on evidence. Before the turn: no lean."""
        back = self._back_dir(ctx)
        self._track_outside(ctx)
        if back is None or self.out_extreme is None or ctx.scenario.lean != "none":
            return ctx
        s = 1 if back == "up" else -1
        if s * (float(ctx.spot) - self.out_extreme) < float(ctx.cfg.invalidation_pts):
            return ctx
        return dc_replace(ctx, scenario=dc_replace(ctx.scenario, lean=back))

    def _track_outside(self, ctx) -> None:
        k = ctx.scenario.zone.kind
        spot = float(ctx.spot)
        if k == "below_all":
            self.out_extreme = spot if self.out_extreme is None else min(self.out_extreme, spot)
        elif k == "above_all":
            self.out_extreme = spot if self.out_extreme is None else max(self.out_extreme, spot)
        else:
            self.out_extreme = None

    def _targets_for(self, ctx, call: str):
        """(target, invalidation) for `call`. Inside the map: the scenario's
        (_targets). Outside it: only the way back has a target — the last level,
        invalidated by the day's extreme beyond the map (a synthetic level)."""
        back = self._back_dir(ctx)
        if back is None:
            tgt, inv = _targets(ctx.scenario, call, ctx.level_map)
            z = ctx.scenario.zone
            if tgt is not None and inv is None and call in ("up", "down") and z.kind == "in_band":
                # in the band of the top / bottom level there is no level on the
                # far side: the level price sits on is the invalidation
                inv = z.lower
            return tgt, inv
        if call != back or self.out_extreme is None:
            return None, None
        sc = ctx.scenario
        tgt = sc.up_target if back == "up" else sc.down_target
        x = float(self.out_extreme)
        name = "day low beyond the levels" if back == "up" else "day high beyond the levels"
        inv = Cluster(id=f"x:{'low' if back == 'up' else 'high'}", price=x, name=name, kind=None,
                      level_ids=(), names=(), strike=x, low=x, high=x)
        return tgt, inv

    @staticmethod
    def _tight(target, inv, cfg) -> bool:
        """A directional call inside a box narrower than TIGHT_BOX_PTS (target to
        invalidation) is chop, not a trend (2026-12-02: pdc–yHOD 12 pts apart drew
        6 directional calls and most of the losses)."""
        tb = float(getattr(cfg, "tight_box_pts", 0.0) or 0.0)
        return tb > 0 and target is not None and inv is not None \
            and abs(float(target.price) - float(inv.price)) < tb

    def _tight_call(self, sc, ctx, cur: str) -> tuple[str, str]:
        """Inside a tight box: range between the zone's bounds when they exist,
        else stay as we are (wait)."""
        up, dn = range_bounds(sc, ctx.level_map)
        if up is not None and dn is not None and cur != "range":
            return "range", "tight_box"
        return ("wait" if cur not in CALLS else cur), "tight_box"

    def _coverage(self) -> dict:
        """How well the day was watched, from the spot tape (one point per tick):
        polls, first / last tick and the longest gap (the 4:15 email reads it)."""
        ts = [t for t, _ in self.board.tape]
        if not ts:
            return {"polls": 0, "first_ts": None, "last_ts": None, "max_gap_min": None}
        gap = max(((b - a).total_seconds() / 60.0 for a, b in zip(ts, ts[1:])), default=0.0)
        return {"polls": len(ts), "first_ts": ts[0].isoformat(), "last_ts": ts[-1].isoformat(),
                "max_gap_min": round(gap, 1)}

    def _thesis_broken(self, ctx) -> bool:
        th, spot = self.thesis, float(ctx.spot)
        buf = float(getattr(ctx.cfg, "invalidation_pts", ctx.cfg.buffer_pts))
        if th is None:
            return True
        if th["call"] == "up":
            return spot < th["inv"].price - buf
        if th["call"] == "down":
            return spot > th["inv"].price + buf
        return spot > th["upper"].price + buf or spot < th["lower"].price - buf

    def _set_thesis(self, ctx, call: str, target, inv) -> None:
        """Freeze a new call's invalidation (range: its bounds), or ratchet the
        standing call's in its own direction (never loosens)."""
        th = self.thesis
        if call in ("up", "down"):
            if inv is None:
                return
            if th is None or th.get("call") != call:
                self.thesis = {"call": call, "inv": inv}
            elif (call == "up" and inv.price > th["inv"].price) or \
                    (call == "down" and inv.price < th["inv"].price):
                th["inv"] = inv
        else:
            # range is never frozen: its bounds follow the live scenario so the
            # structure is struck at the CURRENT levels (2026-12-08)
            self.thesis = None

    def _thesis_levels(self, call, target, inv):
        """The levels a locked call is graded and shown against: the frozen /
        ratcheted invalidation (range: the frozen bounds)."""
        th = self.thesis
        if th is None or th.get("call") != call:
            return target, inv
        if call in ("up", "down"):
            return target, th["inv"]
        return target, inv

    def _trace(self, call, p, target, inv, status, applied_pass, window) -> tuple[str, str]:
        head = (f"call {call} · p up {p['up']:.2f} / down {p['down']:.2f} / range "
                f"{p['range']:.2f}")
        if target is not None:
            head += f" · target {target.name} {target.price:g}"
        if inv is not None:
            head += f" · invalidation {inv.name} {inv.price:g}"
        drv = self.beliefs.drivers()
        lines = [f"{i}) {k[0]} {v:+.2f} {k[1]}/{k[2]} — {r}"
                 for i, (k, v, r) in enumerate(drv, 1)]
        tail = []
        if applied_pass:
            tail.append(f"re-pass {applied_pass} applied ({window:g} min window)")
        if status == "thin":
            tail.append("evidence thin — call kept")
        elif status == "dwell":
            tail.append("flip held back by MIN_DWELL")
        elif status == "locked":
            tail.append("thesis held — invalidation not broken")
        elif status == "invalidated":
            tail.append("thesis invalidated — back to wait")
        elif status == "open_wait":
            tail.append("waiting for the first level to settle")
        elif status == "no_structure":
            tail.append("no level reclaimed / lost on that side yet")
        elif status == "best_guess":
            tail.append("best read — the evidence is not decisive yet")
        elif status == "tight_box":
            tail.append("levels too close for a direction — range")
        text = head + ". Drivers: " + ("; ".join(lines) if lines else "none")
        if tail:
            text += ". " + "; ".join(tail)
        reason = drv[0][2] if drv else "no evidence yet"
        return text + ".", reason

    def _evidence_rows(self, applied: list[tuple[Evidence, float]]) -> list[dict]:
        """Every post of the tick (all passes, for replay / debug), each marked with
        what it moved ℓ by: detail.counted / weight_applied (the de-dup'd part, in
        weight units before EVIDENCE_SCALE) and ledger_ref (the weight the ledger
        holds for its identity after this tick — restart rebuilds the ledger from
        it). The lean row is counted via step 2 (detail.logodds), not step 3."""
        got = {id(e): c for e, c in applied}
        refs = self.ledger.refs
        rows = []
        for e in self.board.posts:
            r = e.to_row()
            if e.kind == "lean":
                lc = got.get(id(e), 0.0)
                r["detail"].update(counted=lc != 0, weight_applied=0.0,
                                   logodds_applied=round(lc, 6))
                ref = refs.get(identity(e))
                if ref is not None:
                    r["detail"]["ledger_ref"] = ref
            else:
                c = got.get(id(e), 0.0)
                r["detail"].update(counted=c != 0, weight_applied=round(c, 6))
                ref = refs.get(identity(e))
                if ref is not None:
                    r["detail"]["ledger_ref"] = ref
            rows.append(r)
        return rows

    # ---- the tick ----
    def __call__(self, ctx) -> BrainOutput | None:
        if self.day != ctx.trade_date:
            self.reset_day(ctx.trade_date)
        if self._needs_restore:
            self._needs_restore = False
            self._restore(ctx)
        if self.beliefs.last_ts is not None and ctx.ts <= self.beliefs.last_ts:
            return None
        ctx = self._outside_lean(ctx)
        cfg, sc, board, b = ctx.cfg, ctx.scenario, self.board, self.beliefs
        board.begin_tick(ctx.ts, ctx.spot)
        self.transitions.extend(ctx.transitions or [])
        updates: list[dict] = list(self.grader.mark(ctx))

        # [1] state machine → [2] derivatives → [3] up, [4] down (+ re-passes)
        if any((tr.get("state") in SETTLE_STATES + (CONTESTED,)) for tr in (ctx.transitions or [])):
            self.resolved = True
        sm_posts = board.post_all(statemachine_agent.run(ctx))
        derivatives.observe(ctx, board)
        self.premium.observe(ctx)
        self.up.update(ctx, board)
        self.down.update(ctx, board)
        # count once (§8.5 de-dup): each post's NEW part vs the ledger; thin and
        # step 3 use the new parts only, so a standing fact can't saturate ℓ
        led = self.ledger
        sm_new = [(e, led.contribution(e)) for e in sm_posts if e.kind != "lean"]
        sm_sum = sum(abs(c) for _, c in sm_new)
        applied: list[tuple[Evidence, float]] = []
        applied_pass, window, sigma = 0, cfg.detail_window_min, sm_sum
        for k in range(cfg.max_repass + 1):
            window = cfg.detail_window_min * (2 ** k)
            posts = board.post_all(derivatives.run(ctx, board, window, k))
            posts += board.post_all(self.premium.run(ctx, board, window, k))
            posts += board.post_all(self.up.run(ctx, board, window, k))
            posts += board.post_all(self.down.run(ctx, board, window, k))
            applied = [(e, led.contribution(e, repass=k > 0)) for e in posts]
            applied_pass = k
            sigma = sm_sum + sum(abs(c) for _, c in applied)
            if sigma >= cfg.thin_floor:
                break
        thin = sigma < cfg.thin_floor
        applied = sm_new + applied
        # the §7.2 lean: LEAN_LOGODDS once per (lean, level, event) identity
        lean_post = next((e for e in sm_posts if e.kind == "lean"), None) \
            if sc.lean in SCENARIOS else None
        lean_c = led.contribution(lean_post, weight=cfg.lean_logodds) if lean_post else 0.0
        seen = {identity(e) for e in board.posts}
        if lean_post is None:                    # lean none / done: the last lean stays the
            seen |= {k for k in led.refs if k[1] == "lean"}   # standing read (no re-add on return)
        led.commit(applied + ([(lean_post, lean_c, cfg.lean_logodds)] if lean_post else []), seen)

        # [7] manager — §8.5 steps 1–4
        lam, dt = b.decay(ctx.ts)
        # the lean is ONE standing read of the level map: a lean on another
        # scenario supersedes it (contradicted, not merely unposted), so what an
        # earlier lean left in ℓ is withdrawn; lean none / done leaves it to decay
        retracted = 0.0
        if sc.lean in SCENARIOS:
            for s_ in SCENARIOS:
                if s_ != sc.lean:
                    retracted += b.retract(s_, statemachine_agent.AGENT, "lean")
        if lean_c:
            b.add(sc.lean, lean_c, statemachine_agent.AGENT, "lean", lean_post.reason)
        for e, c in applied:
            b.add(e.scenario, cfg.evidence_scale * c, e.agent, e.kind, e.reason)
        # the frozen invalidation broke: price falsified the thesis's structure,
        # so the lean that backed it is withdrawn (its other evidence stays)
        if cfg.thesis_lock and b.call in CALLS and self.thesis is not None \
                and self.thesis.get("call") == b.call and self._thesis_broken(ctx):
            retracted += b.retract(b.call, statemachine_agent.AGENT, "lean")
        p = b.probs()
        # thin keeps the call only when the board has no lean either: the lean
        # is standing structure (counted once, still in ℓ), so a quiet tick with
        # structure is not "nothing to go on" — and a wait must still act on it
        # (outside the map the way back is standing structure too: OUTSIDE_MAP_BACK)
        call, status = self._decide(
            ctx, thin and sc.lean not in SCENARIOS and self._back_dir(ctx) is None, p)
        self.guessing = status == "best_guess"
        if call != b.call:
            b.call, b.call_since = call, ctx.ts
        target, inv = self._targets_for(ctx, call)
        if cfg.thesis_lock:
            if call not in CALLS or self.thesis is None or self.thesis.get("call") != call \
                    or (call in ("up", "down") and sc.lean == call):
                self._set_thesis(ctx, call, target, inv)
            target, inv = self._thesis_levels(call, target, inv)
        conf = p[call] if call in SCENARIOS else max(p.values())
        trace, reason = self._trace(call, p, target, inv, status, applied_pass, window)
        if call not in CALLS:                    # wait / done: say why, in plain words
            reason = wait_reason(ctx, call, status, p)

        # [5]/[6] strategy (pass-through)
        pick, grid, no_trade = None, {}, None
        if call in CALLS and self._pick_fn is not None:
            try:
                up_t, dn_t = (target, inv) if call == "range" else (sc.up_target, sc.down_target)
                pick = self._pick_fn(ctx, call, up_t, dn_t, inv)
            except Exception:
                log.exception("strategy failed at %s", ctx.ts.isoformat())
                pick = None
            if pick:
                pick = {**pick, "source": "levels", "call": call, "target_level": _lvl(target),
                        "invalidation_level": _lvl(inv), "confidence": round(conf, 6),
                        "reason": reason}
                grid = pick.pop("strategies", None) or {}   # decision only, never persisted
                # The call stands, but a best structure the scorer itself marks
                # "do not trade" is not a pick (owner 2026-12-08: never force a
                # trade that contradicts its own verdict). The grid still shows
                # what was considered; nothing is graded.
                verdict = str((pick.get("composite_verdict") or {}).get("label") or "")
                if getattr(cfg, "no_trade_on_skip", True) and verdict == "do not trade":
                    no_trade = {"strategy": pick.get("strategy"), "name": pick.get("name"),
                                "composite": pick.get("composite_score"), "verdict": verdict}
                    pick = None
            else:
                pick = None

        # grading (§12): the shown pick's entry (opened on its first show)
        leg_open, upd = self.grader.on_call(ctx, call, target, inv, pick,
                                            allow_open=not ctx.session_close)
        updates += upd
        day_summary = None
        if ctx.session_close:
            updates += self.grader.close_session(ctx)
            if not self.summary_done:
                trs = merge_transitions(self._memory(ctx, "level_state", inclusive=True),
                                        self.transitions)
                day_summary = build_day_summary(ctx, self.grader.legs, trs)
                day_summary["coverage"] = self._coverage()
                day_summary["premium"] = self.premium.close_summary(ctx)
                self.summary_done = True
            status = "session_close"

        merged: dict[str, dict] = {}
        for u in updates:
            if u:
                merged.setdefault(u["id"], {}).update(u)

        try:
            combined = self.bias.compute(ctx, board, self.premium, call, conf)
        except Exception:
            log.exception("combined bias failed at %s", ctx.ts.isoformat())
            combined = None
        pr = {s: round(p[s], 6) for s in SCENARIOS}
        call_conf = round(conf, 6) if call in CALLS else None   # no call → no confidence
        belief = {"p_up": pr["up"], "p_down": pr["down"], "p_range": pr["range"],
                  "call": call, "target_level_id": target.id if target else None,
                  "invalidation_level_id": inv.id if inv else None,
                  "confidence": call_conf, "trace": trace,
                  "logodds": {**{s: round(b.l[s], 6) for s in SCENARIOS},
                              "lambda": round(lam, 9), "dt_sec": dt, "applied_pass": applied_pass,
                              "window_min": window, "thin": thin, "sigma": round(sigma, 6),
                              "lean_retracted": round(retracted, 6),
                              "lean_ref": next(([list(k[2:]), v] for k, v in led.refs.items()
                                                if k[1] == "lean"), None),
                              "lean_contrib": {s: round(b.contrib[(s, statemachine_agent.AGENT, "lean")], 6)
                                               for s in SCENARIOS
                                               if (s, statemachine_agent.AGENT, "lean") in b.contrib},
                              "call_since": b.call_since.isoformat() if b.call_since else None}}
        leg = self.grader.current if call in CALLS else None
        graded = leg is not None and leg.result != "void"
        ungraded = None if (graded or call not in CALLS) else \
            (leg.ungraded_reason if leg is not None else (self.grader.skip_reason or "no_pick"))
        decision = {"ts": ctx.ts.isoformat(), "symbol": cfg.symbol, "spot": float(ctx.spot),
                    "call": call, "confidence": call_conf, "target_level": _lvl(target),
                    "invalidation_level": _lvl(inv), "zone": sc.zone.to_dict(), "lean": sc.lean,
                    "reason": reason, "pick": pick, "strategies": grid, "p": pr, "status": status, "trace": trace,
                    "no_trade": no_trade,
                    "premium": self.premium.view, "bias": combined,
                    "leg": leg.summary() if leg else None,
                    "graded": graded, "ungraded_reason": ungraded}
        lean_row = [(lean_post, lean_c)] if lean_post else []
        out = BrainOutput(evidence=self._evidence_rows(applied + lean_row), belief=belief, pick=pick,
                          leg_open=leg_open, leg_updates=list(merged.values()),
                          day_summary=day_summary, decision=decision)
        board.end_tick()
        return out
