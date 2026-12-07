"""§12 grading — the true outcome of every pick (revised 2026-12-07) — and the
§13 day summary.

One entry per pick_id shown, opened on its first show, tracked on its own to
the close: directional wins within HIT_TOL_PTS of its target (else loss at the
close); range loses on leaving [lower − tol, upper + tol] (else win at the
close). Counted only if shown ≥ MIN_PICK_SHOWN_MIN (until decided / the close)
or decided while shown (target hit / zone exit) — symmetric. Already at target / outside the zone when first shown → not graded.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone

from level_engine import state_machine as sm
from level_engine.brain import create_brain
from level_engine.brain.day_summary import leg_stats
from level_engine.brain.grading import Grader, entry_id
from level_engine.config import LevelConfig, from_mapping
from level_engine.store import MemoryStore

from ._brain_sim import CFG, TD, Sim, drift, level_picks, reclaim_upper

RULE = LevelConfig()                       # defaults: HIT_TOL_PTS 5, MIN_PICK_SHOWN_MIN 15
T0 = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)


# ============================================================================
# Grader driven directly (exact spots, 20 s ticks)
# ============================================================================
@dataclass(frozen=True)
class Lvl:
    id: str
    price: float
    name: str


@dataclass
class Ctx:
    spot: float
    ts: datetime
    cfg: LevelConfig = RULE
    trade_date: date = TD
    feed: dict = field(default_factory=dict)
    session_close: bool = False


W, L, U, Y = Lvl("c:W", 6980.0, "W"), Lvl("c:L", 7000.0, "L"), Lvl("c:U", 7020.0, "U"), \
    Lvl("c:Y", 7040.0, "Y")
SHOWS = {"A": ("up", Y, U), "B": ("down", L, U), "R": ("range", U, L), "D": ("down", W, L)}


class G:
    """One tick = mark (grade on spot) → on_call (the shown pick) [→ close]."""

    def __init__(self, cfg=RULE):
        self.g, self.cfg, self.ts = Grader(cfg), cfg, T0
        self.rows: dict[str, dict] = {}

    def tick(self, spot, show=None, close=False):
        self.ts += timedelta(seconds=20)
        c = Ctx(spot=spot, ts=self.ts, cfg=self.cfg, session_close=close)
        ups = self.g.mark(c)
        call, tgt, inv = SHOWS[show] if show else ("wait", None, None)
        row, u = self.g.on_call(c, call, tgt, inv, {"pick_id": show} if show else None,
                                allow_open=not close)
        ups += u
        if close:
            ups += self.g.close_session(c)
        if row:
            self.rows[row["id"]] = dict(row)
        for x in ups:
            self.rows[x["id"]].update(x)
        return row

    def run(self, spot, minutes, show=None):
        for _ in range(int(minutes * 3)):
            self.tick(spot, show)

    def e(self, pid):
        return self.g.by_id.get(entry_id(TD, pid))

    def row(self, pid):
        return self.rows[entry_id(TD, pid)]


def test_hit_within_tolerance_is_a_win():
    g = G()
    g.tick(7025.0, "A")                                     # up, target Y 7040
    g.run(7034.9, 1, "A")                                   # 5.1 short: open
    assert g.e("A").open
    g.tick(7035.0, "A")                                     # exactly HIT_TOL_PTS
    r = g.row("A")
    assert (r["result"], r["close_reason"], r["exit_spot"]) == ("win", "target", 7035.0)
    assert r["time_to_target_min"] is not None and r["ungraded_reason"] is None


def test_never_hit_is_a_loss_at_the_close():
    g = G()
    g.tick(7025.0, "A")
    g.run(7030.0, 20, "A")
    g.tick(7031.0, "A", close=True)
    r = g.row("A")
    assert (r["result"], r["close_reason"], r["exit_spot"]) == ("loss", "session_close", 7031.0)
    assert r["shown_min"] >= 15


def test_entries_are_tracked_independently_across_flips_and_both_can_win():
    g = G()
    g.tick(7025.0, "A")                                     # pick A: up to Y
    g.run(7022.0, 20, "A")
    g.tick(7012.0, "B")                                     # flip: pick B down to L
    g.run(7012.0, 20, "B")
    assert g.e("A").open and g.e("B").open                  # a flip closes nothing
    g.run(7036.0, 1, "B")                                   # A's target hit (A not shown)
    assert g.row("A")["result"] == "win" and g.e("B").open  # A lasted 20 min → counts
    g.run(7004.0, 1, "B")
    assert g.row("B")["result"] == "win"
    assert [x.id for x in g.g.legs] == [entry_id(TD, "A"), entry_id(TD, "B")]


def test_same_pick_reshown_is_one_entry_and_shown_time_adds_up():
    g = G()
    g.tick(7025.0, "A")
    g.run(7025.0, 10, "A")
    g.run(7015.0, 5, "B")
    assert g.tick(7025.0, "A") is None                      # re-shown: no new row
    g.run(7025.0, 6, "A")
    assert len(g.g.legs) == 2
    assert 15.9 < g.e("A").shown_min < 16.5                 # 10 + 6 min on screen
    g.tick(7025.0, "A", close=True)
    assert g.row("A")["result"] == "loss"                   # lasted: counted


def test_range_exit_is_a_loss_and_held_to_the_close_is_a_win():
    g = G()
    g.tick(7010.0, "R")                                     # range L 7000 – U 7020
    g.run(7024.9, 16, "R")                                  # inside the widened zone
    assert g.e("R").open
    g.tick(7025.1, "R")                                     # U + 5.1: out
    r = g.row("R")
    assert (r["result"], r["close_reason"]) == ("loss", "zone_exit") and r["mae_pts"] > 5

    h = G()
    h.tick(7010.0, "R")
    h.run(7012.0, 16, "R")
    h.tick(7011.0, "R", close=True)
    assert (h.row("R")["result"], h.row("R")["close_reason"]) == ("win", "zone_held")


def test_already_at_target_when_first_shown_is_not_graded():
    g = G()
    g.tick(7036.0, "A")                                     # Y − 4: within tol already
    r = g.row("A")
    assert r["result"] == "void" and r["ungraded_reason"] == "at_target"
    assert r["close_reason"] is None and r["closed_at"] is not None
    g.run(7030.0, 20, "A")                                  # re-shown: still the void entry
    g.tick(7030.0, "A", close=True)
    assert len(g.g.legs) == 1 and g.row("A")["result"] == "void"

    h = G()
    h.tick(7026.0, "R")                                     # range, spot U + 6: outside
    assert h.row("R")["ungraded_reason"] == "outside_zone" and h.row("R")["result"] == "void"


def test_flicker_pick_shown_under_15_min_is_not_counted():
    g = G()
    g.tick(7025.0, "A")
    g.run(7025.0, 5, "A")                                   # shown 5 min
    g.run(7015.0, 20, "B")                                  # replaced
    g.run(7037.0, 1, "B")                                   # A's target hit, not shown
    r = g.row("A")
    assert r["result"] == "void" and r["ungraded_reason"] == "short" and r["close_reason"] is None
    # never hits either → void at the close
    h = G()
    h.tick(7025.0, "A")
    h.run(7025.0, 5, "A")
    h.run(7015.0, 20, "B")
    h.tick(7015.0, "B", close=True)
    assert h.row("A")["result"] == "void" and h.row("B")["result"] == "loss"


def test_quick_hit_while_shown_counts_as_a_win():
    g = G()
    g.tick(7025.0, "A")
    g.run(7030.0, 8, "A")                                   # 8 min on screen
    g.tick(7036.0, "A")                                     # hit while shown
    r = g.row("A")
    assert r["result"] == "win" and r["close_reason"] == "target" and r["shown_min"] < 15


def test_pick_that_lasted_15_min_then_loses_counts_as_a_loss():
    g = G()
    g.tick(7025.0, "A")
    g.run(7025.0, 15, "A")                                  # lasted
    g.run(7010.0, 30, "B")                                  # replaced; A never hits
    g.tick(7010.0, "B", close=True)
    assert g.row("A")["result"] == "loss" and g.row("A")["close_reason"] == "session_close"


def test_quick_range_exit_while_shown_counts_as_a_loss():
    # symmetric with the quick directional win: decided while shown → counted
    g = G()
    g.tick(7010.0, "R")
    g.run(7012.0, 10, "R")                                  # 10 min shown
    g.tick(7026.0, "R")                                     # exits while shown
    r = g.row("R")
    assert (r["result"], r["close_reason"]) == ("loss", "zone_exit") and r["shown_min"] < 15
    shown = r["shown_min"]
    g.run(7012.0, 20, "R")                                  # the same pick shown again later
    g.tick(7012.0, "R", close=True)
    assert len(g.g.legs) == 1 and g.row("R")["result"] == "loss"   # decided at the exit
    assert g.row("R")["shown_min"] == shown


def test_flicker_range_pick_exiting_after_it_was_replaced_is_not_counted():
    g = G()
    g.tick(7010.0, "R")
    g.run(7012.0, 10, "R")                                  # shown 10 min
    g.run(7012.0, 10, "B")                                  # replaced
    g.tick(7026.0, "B")                                     # R's zone exit, R not shown
    r = g.row("R")
    assert r["result"] == "void" and r["ungraded_reason"] == "short" and r["close_reason"] is None


def test_directional_shown_time_accrues_until_the_close():
    g = G()
    g.tick(7025.0, "A")
    g.run(7025.0, 10, "A")                                  # 10 min
    g.run(7015.0, 20, "B")
    g.run(7025.0, 6, "A")                                   # re-shown: 16 min in all
    g.run(7015.0, 5, "B")
    g.tick(7015.0, "B", close=True)
    assert g.row("A")["result"] == "loss" and g.row("A")["shown_min"] > 15


def test_no_pick_grades_nothing():
    g = G()
    g.tick(7025.0, None)
    row, _ = g.g.on_call(Ctx(spot=7025.0, ts=g.ts + timedelta(seconds=1)), "up", Y, U, None)
    assert row is None and g.g.legs == [] and g.g.skip_reason == "no_pick"


def test_no_entry_opens_on_the_close_tick():
    g = G()
    assert g.tick(7025.0, "A", close=True) is None and g.g.legs == []


# ============================================================================
# through the brain (thesis lock / call changes never close an entry)
# ============================================================================
def _entries(s, call=None):
    return [r for r in s.mem.rows["legs"] if call is None or r["call"] == call]


def test_invalidation_and_flip_do_not_stop_the_entry():
    s = Sim()
    reclaim_upper(s, hold_sec=120)
    up = _entries(s, "up")[-1]["id"]
    s.tick(7016)                                            # through U − BUFFER: old stop
    s.stay(7016, 600)
    assert s.leg(up)["result"] is None                      # still tracked
    s.ramp(7016, 7039, 300)                                 # later reaches Y − 1
    assert s.leg(up)["result"] == "win" and s.leg(up)["close_reason"] == "target"


def test_brain_decision_points_at_the_shown_picks_entry():
    s = Sim()
    s.run(drift(7010.0, 10))
    assert s.last.decision["leg"] is None and s.last.decision["ungraded_reason"] is None
    reclaim_upper(s, hold_sec=120)
    d = s.last.decision
    assert d["call"] == "up" and d["graded"] is True
    assert d["leg"]["pick_id"] == d["pick"]["pick_id"] == "up-Y"
    assert d["leg"]["id"] == entry_id(TD, "up-Y")

    n = Sim(strategy=None)                                  # no strategy → no pick
    reclaim_upper(n, hold_sec=120)
    nd = n.last.decision
    assert nd["call"] == "up" and nd["graded"] is False and nd["ungraded_reason"] == "no_pick"
    assert n.mem.rows["legs"] == []


def test_brain_marks_a_pick_already_at_target_as_not_graded():
    # HIT_TOL_PTS 18 (grading only): the up pick's target Y 7040 is within tol of
    # spot when it is first shown → not graded, and its re-shows stay that entry
    s = Sim(cfg=replace(CFG, hit_tol_pts=18.0))       # first up call at 7023: Y − 17
    reclaim_upper(s, hold_sec=120)
    d = s.last.decision
    assert d["call"] == "up" and d["graded"] is False and d["ungraded_reason"] == "at_target"
    rows = _entries(s, "up")
    assert len(rows) == 1 and rows[0]["result"] == "void" and rows[0]["ungraded_reason"] == "at_target"


def test_restart_rebuilds_open_entries_and_shown_clock():
    def script(s, restart_at=None):
        reclaim_upper(s, hold_sec=300)
        for i, spot in enumerate([7027.0] * 30 + [7031.0] * 30):
            if i == restart_at:
                s.brain = create_brain(s.cfg, strategy=level_picks())   # same store
            s.tick(spot)
        s.tick(7031.0, session_close=True)
        return s

    cfg = replace(CFG, min_pick_shown_min=15.0)
    a = script(Sim(cfg=cfg))
    b = script(Sim(cfg=cfg), restart_at=20)
    assert a.mem.rows["legs"] == b.mem.rows["legs"]
    assert a.mem.rows["legs"] and all(r["result"] in ("win", "loss", "void")
                                      for r in a.mem.rows["legs"])


def test_grading_is_deterministic():
    def run():
        s = Sim(cfg=replace(CFG, min_pick_shown_min=15.0))
        reclaim_upper(s, hold_sec=600)
        s.ramp(7028, 7016, 300)
        s.stay(7016, 900)
        s.ramp(7016, 7041, 300)
        s.tick(7041, session_close=True)
        return s.mem.rows["legs"]
    assert run() == run()


# ============================================================================
# config, stats, store
# ============================================================================
def test_config_rule_keys():
    d = LevelConfig()
    assert (d.hit_tol_pts, d.min_pick_shown_min, d.invalidation_pts) == (5.0, 15.0, 5.0)
    assert not hasattr(d, "min_target_pts") and not hasattr(d, "last_entry")
    old = from_mapping({"MIN_TARGET_PTS": "10", "LAST_ENTRY": "15:45", "MIN_PICK_SHOWN_MIN": "7"})
    assert old.min_pick_shown_min == 7.0                     # old keys in a file are ignored


def test_day_summary_and_store_leave_void_out():
    g = G()
    g.tick(7025.0, "A")
    g.run(7025.0, 5, "A")                                   # A flickers
    g.tick(7015.0, "B")
    g.run(7015.0, 16, "B")
    g.tick(7002.0, "B")                                     # B wins while shown
    g.tick(7002.0, "B", close=True)
    st = leg_stats(g.g.legs)
    assert (st["total"]["n"], st["total"]["win"], st["total"]["loss"]) == (1, 1, 0)
    assert st["not_counted"] == {"short": 1}
    m = MemoryStore()
    for r in g.rows.values():
        m.insert("legs", {**r, "trade_date": TD})
    assert [r["id"] for r in m.list_recent_legs(50)] == [entry_id(TD, "B")]


# ---- §13 day summary ----
def test_day_summary_levels_outcome_and_leg_stats():
    s = Sim()
    reclaim_upper(s, hold_sec=600)                            # U held as support
    s.ramp(7028, 7041, 120)                                   # up pick wins at Y
    s.ramp(7041, 7034, 60)                                    # Y: crossed then failed back
    s.stay(7032, 120)
    out = s.tick(7031, session_close=True)
    ds = out.day_summary
    lo = ds["levels_outcome"]
    assert lo["c:U"]["outcome"] == "held_support"
    assert lo["c:W"]["outcome"] == "untested"
    assert lo["c:Y"]["outcome"] in ("failed", "held_resistance", "contested")
    assert ds["close"] == 7031 and ds["trade_date"] == TD
    assert ds["final_zone"]["kind"] == "between"
    t = ds["legs"]["total"]
    assert t["n"] == len(s.mem.rows["legs"]) and t["win"] >= 1
    assert ds["legs"]["by_call"]["up"]["hit_rate"] is not None
    assert "Y" in ds["legs"]["by_level"]
    assert "picks graded:" in ds["notes"]


def test_day_summary_broken_and_contested():
    s = Sim()
    s.run(drift(7006.0, 30))
    s.tick(7005)
    s.tick(6993)                                              # knife through L
    s.stay(6992, 60)
    out = s.tick(6992, session_close=True)
    assert out.day_summary["levels_outcome"]["c:L"]["outcome"] == "broken"

    z = Sim()
    z.run(drift(7010.0, 10))
    z.run([7014, 7017, 7019, 7023, 7024, 7020, 7016, 7015, 7019, 7023, 7024])
    assert z.state("U") == sm.CONTESTED
    out = z.tick(7023, session_close=True)
    assert out.day_summary["levels_outcome"]["c:U"]["outcome"] == "contested"


def test_day_summary_only_once():
    s = Sim()
    s.run(drift(7010.0, 5))
    assert s.tick(7010, session_close=True).day_summary is not None
    assert s.tick(7010, session_close=True).day_summary is None
