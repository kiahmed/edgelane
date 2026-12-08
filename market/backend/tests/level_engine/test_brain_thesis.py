"""Manager — thesis lock, open wait, level-to-level continuation (THESIS_LOCK /
OPEN_WAIT on, as in production). The probability / dwell mechanics underneath
are tested elsewhere with both off (_brain_sim.CFG)."""
from __future__ import annotations

from dataclasses import replace

from level_engine import state_machine as sm

from ._brain_sim import CFG, LEVELS, Sim, drift

ON = replace(CFG, thesis_lock=True, open_wait=True)
LEVELS5 = LEVELS + ((7060.0, "Z"),)


def _names(d):
    t, i = d.get("target_level"), d.get("invalidation_level")
    return d["call"], (t or {}).get("name"), (i or {}).get("name")


def _reclaim(s, hold_sec=600):
    s.run(drift(7010.0, 30))
    s.run([7012, 7014, 7016, 7018, 7019])
    s.tick(7023)
    s.ramp(7023, 7028, hold_sec)


def test_open_wait_no_call_until_a_level_settles():
    s = Sim(cfg=ON)
    s.run(drift(7010.0, 30))
    s.run([7012, 7014, 7016, 7018, 7019])
    s.tick(7023)
    s.ramp(7023, 7027, 300)                          # crossed U, not yet held
    assert s.state("U") == sm.CROSSED_UP
    assert s.last.decision["call"] == "wait" and s.last.decision["status"] == "open_wait"
    s.ramp(7027, 7028, 320)                          # 10-min hold completes
    assert s.state("U") == sm.HELD_UP
    assert _names(s.last.decision) == ("up", "Y", "U")


def test_locked_call_holds_through_chop_and_put_buying():
    s = Sim(cfg=ON)
    _reclaim(s)
    assert s.last.decision["call"] == "up"
    for k in (7020.0, 7015.0, 7010.0, 7005.0):
        s.flow[(k, "put")] = (0.002, 60, "ask")
    s.ramp(7028, 7019, 120)
    s.run([7020, 7019, 7020, 7021, 7019, 7018.5] * 60)   # never below U − buffer (7017.5)
    calls = {o.decision["call"] for o in s.outs[-360:]}
    assert calls == {"up"}, "chop above the invalidation must not flip the thesis"
    assert s.last.decision["status"] == "locked"
    assert "thesis held" in s.last.belief["trace"]


def test_breaking_the_invalidation_ends_the_thesis():
    s = Sim(cfg=ON)
    _reclaim(s)
    leg_id = s.legs_opened()[-1]["id"]
    s.ramp(7028, 7019, 120)
    s.run([7017.0, 7016.0])                          # below U − 2.5
    d = s.last.decision
    assert d["call"] in ("wait", "down") and d["call"] != "up"
    assert s.leg(leg_id)["result"] is None           # the call ended, the entry runs on (§12)


def test_target_hit_rolls_on_to_the_next_level_with_a_ratcheted_invalidation():
    s = Sim(levels=LEVELS5, cfg=ON)
    _reclaim(s)
    assert _names(s.last.decision) == ("up", "Y", "U")
    first = s.legs_opened()[-1]["id"]
    s.ramp(7028, 7044, 120)                          # through Y (target hit) …
    s.ramp(7044, 7046, 620)                          # … and Y holds
    assert s.leg(first)["result"] == "win"
    assert s.state("Y") == sm.HELD_UP
    assert _names(s.last.decision) == ("up", "Z", "Y")   # next level, floor raised to Y
    legs = s.legs_opened()
    assert legs[-1]["target_level_id"] == "c:Z" and legs[-1]["id"] != first


def test_ratchet_never_loosens():
    s = Sim(levels=LEVELS5, cfg=ON)
    _reclaim(s)
    s.ramp(7028, 7044, 120)
    s.ramp(7044, 7046, 620)
    assert _names(s.last.decision)[2] == "Y"
    s.ramp(7046, 7041, 60)                           # back toward Y, still above Y − buffer
    assert _names(s.last.decision)[2] == "Y" and s.last.decision["call"] == "up"
    s.run([7037.0, 7036.0])                          # below Y − buffer: the raised floor broke
    assert s.last.decision["call"] != "up"


def test_range_is_locked_between_its_bounds():
    s = Sim(cfg=ON)
    s.run(drift(7010.0, 10))
    s.run([7014, 7017, 7019, 7023, 7024, 7020, 7016, 7015, 7019, 7023, 7024])
    s.stay(7023, 120)
    assert s.state("U") == sm.CONTESTED
    assert s.last.decision["call"] == "range"
    s.run([7030, 7035, 7038] * 10)                   # inside the range bounds (L … Y)
    assert {o.decision["call"] for o in s.outs[-30:]} == {"range"}


def test_open_wait_is_off_by_default():
    """2026-12-08 owner: decide from the levels available at any moment — no
    open wait (it sat out a 35-pt trend waiting for a 10-min hold)."""
    from level_engine.config import LevelConfig
    assert LevelConfig().open_wait is False
