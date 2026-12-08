"""Outside the level map (OUTSIDE_MAP_BACK): target the way back to the last
level, invalidated by the day's extreme beyond the map — never 'done'."""
from __future__ import annotations

from dataclasses import replace

from ._brain_sim import CFG, Sim, drift

ON = replace(CFG, thesis_lock=True, open_wait=True, invalidation_pts=5.0, outside_map_back=True)


def _below(s):
    s.run(drift(6990.0, 30))                         # between W 6980 and L 7000
    s.ramp(6990, 6975, 120)
    s.ramp(6975, 6962, 300)                          # broke below W, the lowest level
    s.flow[(6980.0, "call")] = (0.002, 60, "ask")    # W's calls bought
    s.stay(6962, 300)


def test_below_the_map_waits_until_price_turns_then_calls_back_to_the_level():
    s = Sim(cfg=ON)
    _below(s)
    d = s.last.decision
    assert d["call"] == "wait" and d["zone"]["kind"] == "below_all"
    assert "watching for a move back up to W" in d["reason"] or d["status"] != "done"
    s.ramp(6962, 6970, 600)                          # turned +8 off the low
    d = s.last.decision
    assert d["call"] == "up"
    assert d["target_level"]["name"] == "W"
    assert d["invalidation_level"]["id"] == "x:low" and d["invalidation_level"]["price"] == 6962.0
    s.ramp(6970, 6981, 300)
    legs = s.mem.rows["legs"]
    assert legs[0]["target_level_id"] == "c:W" and legs[0]["result"] == "win"


def test_a_new_low_past_the_extreme_ends_the_way_back():
    s = Sim(cfg=ON)
    _below(s)
    s.ramp(6962, 6970, 600)
    assert s.last.decision["call"] == "up"
    leg_id = s.legs_opened()[-1]["id"]
    s.ramp(6970, 6956, 120)                          # 6962 − 6: a fresh low by > 5
    assert s.last.decision["call"] != "up"               # the way-back thesis is over
    assert s.leg(leg_id)["result"] is None               # its entry runs on to the close (§12)


def test_never_done_outside_the_map_unless_switched_off():
    s = Sim(cfg=ON)
    _below(s)
    assert all(o.decision["call"] != "done" for o in s.outs)
    old = Sim(cfg=replace(ON, outside_map_back=False))
    _below(old)
    assert old.last.decision["call"] == "done"
