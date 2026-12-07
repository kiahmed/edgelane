"""Tight levels = range (2026-12-03 loss audit); the thesis ratchet moves the
call only, never the graded entry; the tile knows when a call is not graded."""
from __future__ import annotations

from dataclasses import replace

from ._brain_sim import CFG, Sim, drift

ON = replace(CFG, thesis_lock=True, open_wait=True)


def _reclaim(s, hold_sec=600):
    s.run(drift(7010.0, 30))
    s.run([7012, 7014, 7016, 7018, 7019])
    s.tick(7023)
    s.ramp(7023, 7028, hold_sec)


def test_a_tight_box_is_range_not_a_direction():
    s = Sim(cfg=replace(ON, tight_box_pts=25.0))          # U → Y is 20 pts < 25
    _reclaim(s)
    d = s.last.decision
    assert d["call"] in ("range", "wait") and d["call"] != "up"
    assert any(o.decision["status"] == "tight_box" for o in s.outs)
    wide = Sim(cfg=replace(ON, tight_box_pts=15.0))       # 20 ≥ 15: a real box
    _reclaim(wide)
    assert wide.last.decision["call"] == "up"


def test_the_thesis_ratchet_moves_the_call_not_the_graded_entry():
    # grading is decoupled from the call (§12, 2026-12-07): the thesis may raise
    # its floor, but the pick's entry keeps the levels it opened with and is
    # never stopped out on the invalidation
    s = Sim(cfg=ON)
    _reclaim(s)
    g = s.brain.grader
    leg = g.current
    assert leg is not None and leg.inv_name == "U" and not hasattr(g, "ratchet")
    s.ramp(7028, 7016, 120)                               # through U − 5: the thesis broke
    assert s.last.decision["call"] != "up"
    assert s.leg(leg.id)["result"] is None                # the entry runs to the close
    s.tick(7016.0, session_close=True)
    assert s.leg(leg.id)["result"] == "loss" and s.leg(leg.id)["close_reason"] == "session_close"


def test_a_call_without_a_pick_is_shown_as_not_graded():
    s = Sim(cfg=ON, strategy=None)
    _reclaim(s)
    d = s.last.decision
    assert d["call"] == "up" and d["graded"] is False and d["ungraded_reason"] == "no_pick"
    ok = Sim(cfg=ON)
    _reclaim(ok)
    assert ok.last.decision["graded"] is True and ok.last.decision["ungraded_reason"] is None
