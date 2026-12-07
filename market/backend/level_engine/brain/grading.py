"""Grading (§12, revised 2026-12-07): the TRUE OUTCOME of every engine pick.

Every distinct pick (pick_id) the manager shows on a call (up / down / range)
is ONE graded entry, opened the first time it is shown; the same pick_id shown
again later is the same entry. Each entry is tracked on its own until the
session close — later picks, call changes and flips don't touch it (a 0DTE
trade held to the close). Levels are fixed at open:

  directional (σ = +1 up, −1 down)
    win  / target         spot comes within HIT_TOL_PTS of the target
                          (σ·(spot − target) ≥ −HIT_TOL_PTS)
    loss / session_close  no hit by the close
  range [lower, upper] (the call's bounds at open)
    loss / zone_exit      spot leaves [lower − HIT_TOL_PTS, upper + HIT_TOL_PTS]
    win  / zone_held      still inside at the close

COUNTED ONLY IF IT LASTED (symmetric — no win bias): an entry's win / loss
counts when (a) it was the shown pick for a cumulative ≥ MIN_PICK_SHOWN_MIN
(shown time up to the moment its outcome is decided, or up to the close), or
(b) its outcome was decided while it was still the shown pick — a directional
target hit (win) or a range zone exit (loss). Otherwise it is `void` with
ungraded_reason "short" — kept, but no win / loss, out of every stat.

NOT GRADED AT OPEN (`void` at once, closed on the opening tick): a directional
pick whose target is already within HIT_TOL_PTS of spot (or behind it) —
"at_target"; a range pick with spot already outside its widened bounds —
"outside_zone"; a pick without the levels to grade it — "no_levels". No pick →
nothing is graded (the decision says "no_pick").

Decisions
---------
* Price is graded BEFORE the tick's decision: an entry opened on tick t is
  first graded on tick t+1. "While shown" = it was the shown pick on the
  previous tick (it stays on screen until this tick's decision replaces it).
* Shown time: each tick adds (ts − previous tick's ts) to the open entry that
  was shown on the previous tick — the time it was on screen. Whether it lasted
  is judged when its outcome is decided; showing it again after that (the same
  pick_id can come back on a later call) changes nothing.
* Entry id = f"{trade_date}:p{pick_id}" — deterministic across replay / restart
  (the "p" keeps an all-digit hash out of the store's numeric id suffix).
* No entry opens on the session-close tick (it could only close at once).
* Recorded (informational only): exit_spot, progress_pct (directional, toward
  the target, capped at 100), mae_pts (range: max points outside the zone),
  time_to_target_min (wins), strategy_pnl ($ per 1-lot from the feed's marks:
  debit (mark − entry) × 100, credit (entry − mark) × 100; entry mark taken at
  open, not stored — a restored entry keeps its last persisted pnl).
* Restart: entries are rebuilt from lvl_legs (levels from the row's stored
  target_level / invalidation_level, i.e. as fixed at open); the shown entry is
  the one whose last_shown_at is the previous tick.
* leg_updates: on close; the shown entry every tick (shown_min / last_shown_at);
  other open entries only when their MAE grows (a new extreme).
* Old rows (pre-binary 'flipped' / 'unresolved', old close reasons) are
  tolerated on restore and counted as losses by the stats.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

DIRECTIONAL = ("up", "down")
CALLS = ("up", "down", "range")
VOID = "void"


@dataclass
class Leg:
    id: str
    call: str
    opened_at: datetime
    entry_spot: float
    target_id: str | None
    target_price: float | None
    target_name: str | None
    inv_id: str | None
    inv_price: float | None
    inv_name: str | None
    pick: dict | None = None
    entry_mark: float | None = None
    closed_at: datetime | None = None
    result: str | None = None
    close_reason: str | None = None
    exit_spot: float | None = None
    progress_pct: float | None = None
    mae_pts: float = 0.0
    time_to_target_min: float | None = None
    strategy_pnl: float | None = None
    shown_min: float = 0.0
    last_shown_at: datetime | None = None
    ungraded_reason: str | None = None
    _emitted: tuple | None = None

    @property
    def open(self) -> bool:
        return self.result is None

    @property
    def pick_id(self) -> str | None:
        return (self.pick or {}).get("pick_id")

    def fields(self) -> dict:
        return {"closed_at": self.closed_at, "result": self.result,
                "close_reason": self.close_reason, "exit_spot": self.exit_spot,
                "progress_pct": self.progress_pct, "mae_pts": self.mae_pts,
                "time_to_target_min": self.time_to_target_min,
                "strategy_pnl": self.strategy_pnl, "shown_min": round(self.shown_min, 4),
                "last_shown_at": self.last_shown_at, "ungraded_reason": self.ungraded_reason}

    def row(self, trade_date) -> dict:
        """lvl_legs row (insert)."""
        return {"id": self.id, "trade_date": trade_date, "opened_at": self.opened_at,
                "call": self.call, "target_level_id": self.target_id,
                "invalidation_level_id": self.inv_id, "entry_spot": self.entry_spot,
                "target_level": _lv(self.target_price, self.target_name),
                "invalidation_level": _lv(self.inv_price, self.inv_name),
                "pick": self.pick, **self.fields()}

    def summary(self) -> dict:
        return {"id": self.id, "pick_id": self.pick_id, "call": self.call,
                "result": self.result, "close_reason": self.close_reason,
                "exit_spot": self.exit_spot, "target": self.target_name,
                "invalidation": self.inv_name, "progress_pct": self.progress_pct,
                "mae_pts": self.mae_pts, "time_to_target_min": self.time_to_target_min,
                "strategy_pnl": self.strategy_pnl, "shown_min": round(self.shown_min, 2),
                "ungraded_reason": self.ungraded_reason}


def _lv(price, name) -> dict | None:
    return None if price is None and name is None else {"price": price, "name": name}


def _num(v) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _obj(v) -> dict | None:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return None
    return v if isinstance(v, dict) else None


def _ts(v) -> datetime | None:
    if v is None or isinstance(v, datetime):
        return v
    return datetime.fromisoformat(str(v))


def _is_credit(pick: dict | None) -> bool:
    return bool(pick) and (pick.get("spread_type") or pick.get("type")) == "credit"


def entry_id(trade_date, pick_id: str) -> str:
    return f"{trade_date.isoformat()}:p{pick_id}"


class Grader:
    def __init__(self, cfg, reprice=None) -> None:
        self.cfg = cfg
        self.reprice = reprice          # strategy.reprice_pick or None
        self.legs: list[Leg] = []       # every entry today, in open order
        self.by_id: dict[str, Leg] = {}
        self.shown_id: str | None = None   # entry of the pick shown on the last tick
        self.last_ts: datetime | None = None
        # why the standing call has no graded entry (no pick shown): "no_pick"
        self.skip_reason: str | None = None

    @property
    def current(self) -> Leg | None:
        """The shown pick's entry (open or decided), else None."""
        return self.by_id.get(self.shown_id) if self.shown_id else None

    def _lasted(self, leg: Leg) -> bool:
        # shown_min is kept at 4 decimals (as stored); 1e-3 min absorbs the rounding
        return leg.shown_min >= float(getattr(self.cfg, "min_pick_shown_min", 0.0) or 0.0) - 1e-3

    # ---- marks ----
    def _mark(self, leg: Leg, contracts) -> float | None:
        if leg.pick is None or self.reprice is None:
            return None
        try:
            v = self.reprice(leg.pick, contracts)
        except Exception:               # a strategy bug must not stop grading
            return None
        return None if v is None else float(v)

    def _pnl(self, leg: Leg, contracts) -> float | None:
        if leg.entry_mark is None:
            return leg.strategy_pnl
        m = self._mark(leg, contracts)
        if m is None:
            return leg.strategy_pnl
        d = (leg.entry_mark - m) if _is_credit(leg.pick) else (m - leg.entry_mark)
        return round(d * 100.0, 2)

    def _decide(self, leg: Leg, ctx, result: str, reason: str, counted: bool) -> None:
        """The entry's outcome is known: win / loss when it counts, else void."""
        ts = ctx.ts
        leg.closed_at, leg.exit_spot = ts, float(ctx.spot)
        if counted:
            leg.result, leg.close_reason = result, reason
            if result == "win" and leg.call in DIRECTIONAL:
                leg.time_to_target_min = round((ts - leg.opened_at).total_seconds() / 60.0, 4)
        else:
            leg.result, leg.close_reason, leg.ungraded_reason = VOID, None, "short"

    def _update_row(self, leg: Leg, force: bool = False) -> dict | None:
        shown = leg.id == self.shown_id
        if shown:
            key = (leg.result, round(leg.shown_min, 4), leg.last_shown_at,
                   None if leg.progress_pct is None else round(leg.progress_pct, 1),
                   round(leg.mae_pts, 2),
                   None if leg.strategy_pnl is None else round(leg.strategy_pnl, 2))
        else:
            key = (leg.result, round(leg.mae_pts, 2))
        if not force and key == leg._emitted:
            return None
        leg._emitted = key
        return {"id": leg.id, **leg.fields()}

    def mark(self, ctx) -> list[dict]:
        """Accrue shown time, then grade every open entry on this tick's spot
        (before the decision)."""
        spot, tol = float(ctx.spot), float(ctx.cfg.hit_tol_pts)
        shown = self.current
        if shown is not None and shown.open and self.last_ts is not None:
            dt = max((ctx.ts - self.last_ts).total_seconds(), 0.0) / 60.0
            shown.shown_min = round(shown.shown_min + dt, 4)    # as stored: restart-exact
        self.last_ts = ctx.ts
        contracts = (ctx.feed or {}).get("contracts") or []
        out = []
        for leg in self.legs:
            if not leg.open:
                continue
            lasted = self._lasted(leg)
            if leg.target_price is None or (leg.call == "range" and leg.inv_price is None):
                pass                    # restored entry without its levels: close only
            elif leg.call in DIRECTIONAL:
                s = 1 if leg.call == "up" else -1
                span = abs(leg.target_price - leg.entry_spot) or tol or 1.0
                leg.progress_pct = round(min(100.0, 100.0 * s * (spot - leg.entry_spot) / span), 4)
                leg.mae_pts = round(max(leg.mae_pts, s * (leg.entry_spot - spot)), 4)
                if s * (spot - leg.target_price) >= -tol:
                    self._decide(leg, ctx, "win", "target", lasted or leg is shown)
            else:
                lo, hi = leg.inv_price, leg.target_price
                leg.mae_pts = round(max(leg.mae_pts, spot - hi, lo - spot, 0.0), 4)
                if spot > hi + tol or spot < lo - tol:
                    self._decide(leg, ctx, "loss", "zone_exit", lasted or leg is shown)
            leg.strategy_pnl = self._pnl(leg, contracts)
            row = self._update_row(leg, force=not leg.open)
            if row:
                out.append(row)
        return out

    # ---- decisions ----
    def on_call(self, ctx, call: str, target, invalidation, pick: dict | None,
                allow_open: bool = True) -> tuple[dict | None, list[dict]]:
        """The pick shown on this tick. Opens its entry the first time it is
        shown. Returns (leg_open row, updates)."""
        pid = (pick or {}).get("pick_id") if call in CALLS else None
        if not pid:
            self.shown_id = None
            self.skip_reason = "no_pick" if call in CALLS else None
            return None, []
        self.skip_reason = None
        eid = entry_id(ctx.trade_date, pid)
        leg = self.by_id.get(eid)
        if leg is not None:                      # re-shown: the same entry
            self.shown_id = eid
            if not leg.open:
                return None, []                  # already decided: nothing changes
            leg.last_shown_at = ctx.ts
            row = self._update_row(leg)
            return None, [row] if row else []
        if not allow_open:
            self.shown_id = None
            return None, []
        spot = float(ctx.spot)
        leg = Leg(id=eid, call=call, opened_at=ctx.ts, entry_spot=spot,
                  target_id=getattr(target, "id", None), target_price=_num(getattr(target, "price", None)),
                  target_name=getattr(target, "name", None),
                  inv_id=getattr(invalidation, "id", None),
                  inv_price=_num(getattr(invalidation, "price", None)),
                  inv_name=getattr(invalidation, "name", None), pick=pick,
                  progress_pct=0.0 if call in DIRECTIONAL else None, last_shown_at=ctx.ts)
        tol = float(ctx.cfg.hit_tol_pts)
        why = None
        if leg.target_price is None or (call == "range" and leg.inv_price is None):
            why = "no_levels"
        elif call in DIRECTIONAL:
            s = 1 if call == "up" else -1
            if s * (leg.target_price - spot) <= tol:
                why = "at_target"               # a free win: not graded
        elif spot > leg.target_price + tol or spot < leg.inv_price - tol:
            why = "outside_zone"
        if why is not None:
            leg.result, leg.ungraded_reason = VOID, why
            leg.closed_at, leg.exit_spot = ctx.ts, spot
        else:
            leg.entry_mark = self._mark(leg, (ctx.feed or {}).get("contracts") or [])
            if leg.entry_mark is not None:
                leg.strategy_pnl = 0.0
        self.legs.append(leg)
        self.by_id[eid] = leg
        self.shown_id = eid
        row = leg.row(ctx.trade_date)
        self._update_row(leg)                   # remember what the insert carried
        return row, []

    def close_session(self, ctx) -> list[dict]:
        """Session close: every open entry is decided (directional → loss,
        range → win), counted only if it was shown long enough."""
        out = []
        for leg in self.legs:
            if not leg.open:
                continue
            lasted = self._lasted(leg)
            if leg.call == "range":
                self._decide(leg, ctx, "win", "zone_held", lasted)
            else:
                self._decide(leg, ctx, "loss", "session_close", lasted)
            out.append(self._update_row(leg, force=True))
        return out

    # ---- restart ----
    def restore(self, rows: list[dict], clusters=None, prev_ts: datetime | None = None) -> None:
        """Rebuild from the day's lvl_legs rows (restart). Levels come from the
        row's stored target_level / invalidation_level (fixed at open), else
        today's clusters, else the pick's. The shown entry is the one last shown
        on the previous tick (`prev_ts`)."""
        by_cl = {c.id: c for c in clusters or []}
        for r in rows:
            pick = _obj(r.get("pick"))

            def price(lid, key):
                lv = _obj(r.get(key))
                if lv and lv.get("price") is not None:
                    return lv.get("price"), lv.get("name")
                c = by_cl.get(lid)
                if c is not None:
                    return c.price, c.name
                lv = (pick or {}).get(key) or {}
                return lv.get("price"), lv.get("name")

            tp, tn = price(r.get("target_level_id"), "target_level")
            ip, iname = price(r.get("invalidation_level_id"), "invalidation_level")
            leg = Leg(id=str(r.get("id")), call=r.get("call"), opened_at=_ts(r.get("opened_at")),
                      entry_spot=_num(r.get("entry_spot")) or 0.0,
                      target_id=r.get("target_level_id"), target_price=_num(tp), target_name=tn,
                      inv_id=r.get("invalidation_level_id"), inv_price=_num(ip), inv_name=iname,
                      pick=pick, closed_at=_ts(r.get("closed_at")), result=r.get("result"),
                      close_reason=r.get("close_reason"), exit_spot=_num(r.get("exit_spot")),
                      progress_pct=_num(r.get("progress_pct")),
                      mae_pts=_num(r.get("mae_pts")) or 0.0,
                      time_to_target_min=_num(r.get("time_to_target_min")),
                      strategy_pnl=_num(r.get("strategy_pnl")),
                      shown_min=_num(r.get("shown_min")) or 0.0,
                      last_shown_at=_ts(r.get("last_shown_at")),
                      ungraded_reason=r.get("ungraded_reason"))
            self.legs.append(leg)
            self.by_id[leg.id] = leg
        self.last_ts = prev_ts
        if prev_ts is not None:
            self.shown_id = next((g.id for g in self.legs if g.last_shown_at == prev_ts), None)
