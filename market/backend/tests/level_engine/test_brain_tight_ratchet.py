"""Tight levels = range; grading follows the ratcheted invalidation; the tile
knows when a call is not graded (2026-12-03 loss audit)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from ._brain_sim import CFG, Sim, cl, drift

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


def test_grader_ratchets_the_open_leg_only_tighter():
    s = Sim(cfg=ON)
    _reclaim(s)
    g = s.brain.grader
    leg = g.current
    assert leg is not None and leg.inv_name == "U"
    upd = g.ratchet(cl(7026.0, "M"))
    assert upd == {"id": leg.id, "invalidation_level_id": "c:M",
                   "invalidation_level": {"price": 7026.0, "name": "M"}}
    assert g.current.inv_price == 7026.0
    assert g.ratchet(cl(7022.0, "N")) is None             # never loosens
    s.tick(7020.5)                                        # 7026 − 5.5: the raised floor broke
    assert s.leg(leg.id)["result"] == "loss"
    assert s.leg(leg.id)["close_reason"] == "invalidation"


def test_late_call_is_shown_as_not_graded():
    s = Sim(cfg=replace(ON, last_entry="09:40"),
            start=datetime(2026, 11, 20, 14, 40, tzinfo=timezone.utc))
    _reclaim(s)
    d = s.last.decision
    assert d["call"] == "up" and d["graded"] is False and d["ungraded_reason"] == "late"
    ok = Sim(cfg=ON)
    _reclaim(ok)
    assert ok.last.decision["graded"] is True and ok.last.decision["ungraded_reason"] is None
