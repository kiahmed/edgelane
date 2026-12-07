"""Manager — the §7.2 lean counted ONCE per (lean, level, event) (§8.5, 2026-12-07).

Re-added every tick, LEAN_LOGODDS saturated ℓ at LEAN/(1−λ) ≈ 33 log-odds:
every call read confidence ~1.00, the bias chip's levels vote sat at full
weight, and after a thesis broke the new direction had to out-wait the old
pile-up (~15–20 min late to turn).
"""
from __future__ import annotations

from dataclasses import replace

from level_engine import state_machine as sm
from level_engine.brain import derivatives
from level_engine.brain.board import EvidenceLedger, identity
from level_engine.brain.premium import PremiumTracker
from level_engine.brain.watchers import Watcher

from ._brain_sim import CFG, Sim, drift

ON = replace(CFG, thesis_lock=True, open_wait=True)


def _lean_only(monkeypatch):
    """Only the state machine on the board: watchers, derivatives and premium silenced."""
    monkeypatch.setattr(Watcher, "run", lambda self, ctx, board, window_min, pass_no: [])
    monkeypatch.setattr(derivatives, "run", lambda ctx, board, window_min, pass_no: [])
    monkeypatch.setattr(PremiumTracker, "run", lambda self, ctx, board, window_min, pass_no: [])


def _reclaim(s):
    s.run(drift(7010.0, 30))
    s.run([7012, 7014, 7016, 7018, 7019])
    s.tick(7023)                                     # cross U
    s.ramp(7023, 7028, 640)                          # hold 10 min → held_up


def test_ledger_counts_the_lean_once_per_identity():
    led = EvidenceLedger(eps=0.05)
    from level_engine.brain import Evidence
    lean = lambda sc, lvl, ev: Evidence("statemachine", sc, 0.0, "lean",
                                        {"level": {"id": lvl}, "event": ev})
    a = lean("up", "c:U", sm.CROSSED_UP)
    assert led.contribution(a, weight=1.0) == 1.0
    led.commit([(a, 1.0, 1.0)], {identity(a)})
    assert led.contribution(a, weight=1.0) == 0.0                  # unchanged → nothing
    b = lean("up", "c:U", sm.HELD_UP)                              # new event → once more
    assert identity(b) != identity(a) and led.contribution(b, weight=1.0) == 1.0
    c = lean("down", "c:U", sm.CROSSED_DOWN)                       # new scenario → once
    assert led.contribution(c, weight=1.0) == 1.0


def test_lean_alone_does_not_saturate(monkeypatch):
    _lean_only(monkeypatch)
    s = Sim(cfg=ON)
    _reclaim(s)
    assert s.state("U") == sm.HELD_UP and s.last.decision["call"] == "up"
    n0 = len(s.outs)
    s.ramp(7028, 7030, 60 * ON.tick_sec)             # 60 more ticks, held, nothing else
    held = s.outs[n0:]
    assert len(held) == 60 and {o.decision["call"] for o in held} == {"up"}
    assert max(o.decision["confidence"] for o in s.outs
               if o.decision["confidence"] is not None) < 0.9
    leans = [e for o in s.outs for e in o.evidence if e["kind"] == "lean"]
    counted = [e for e in leans if e["detail"]["counted"]]
    assert len(leans) > 50 and len(counted) == 2                  # crossed_up, held_up
    assert [e["detail"]["event"] for e in counted] == [sm.CROSSED_UP, sm.HELD_UP]
    assert all(e["detail"]["logodds_applied"] == ON.lean_logodds for e in counted)
    assert s.last.belief["logodds"]["up"] < 2 * ON.lean_logodds   # and decaying
    # the bias chip's levels vote follows the (moderate) confidence
    v = s.last.decision["bias"]["votes"]["levels"]["vote"]
    assert 0 < v < 0.9


def test_new_call_lands_within_three_ticks_after_the_invalidation_breaks():
    s = Sim(cfg=ON)
    _reclaim(s)
    assert s.last.decision["call"] == "up"
    inv = s.last.decision["invalidation_level"]["price"]
    s.stay(7028, 300)                                # the call stands a while
    s.run([7026, 7024, 7022, 7020, 7019])
    i_break = None
    for spot in (7016, 7013, 7011, 7010, 7009, 7008):
        o = s.tick(spot)
        if i_break is None and spot < inv - ON.invalidation_pts:
            i_break = len(s.outs) - 1
    assert i_break is not None and s.outs[i_break].decision["call"] != "up"
    after = [o.decision["call"] for o in s.outs[i_break:i_break + 3]]
    assert "down" in after, after
    d = next(o.decision for o in s.outs[i_break:] if o.decision["call"] == "down")
    assert d["lean"] == "down" and 0.5 < d["confidence"] < 0.9


def test_a_lean_on_another_scenario_withdraws_the_old_one(monkeypatch):
    # cross U then fall back: lean up (crossed_up) → lean down (failed_up). The
    # down lean is added once and the up lean's decayed share leaves ℓ, so the
    # turn isn't buried under the old lean.
    _lean_only(monkeypatch)
    s = Sim(cfg=ON)
    s.run(drift(7010.0, 30))
    s.run([7012, 7014, 7016, 7018, 7019])
    s.tick(7023)
    s.ramp(7023, 7024, 120)
    up_share = s.last.belief["logodds"]["lean_contrib"]["up"]
    assert 0 < up_share < ON.lean_logodds
    s.run([7021, 7019, 7016])
    assert s.state("U") == sm.FAILED_UP and s.last.decision["lean"] == "down"
    lo = s.last.belief["logodds"]
    turn = next(o for o in s.outs if o.decision["lean"] == "down")
    assert turn.belief["logodds"]["lean_retracted"] > 0
    assert "up" not in lo["lean_contrib"] and abs(lo["up"]) < 1e-6
    assert lo["down"] > 0.9 * ON.lean_logodds


def test_lean_flickering_off_and_back_is_not_re_added(monkeypatch):
    # at the top of the map spot flickers across Y: lean up (crossed_up Y) ↔
    # done. The standing lean survives the done ticks, so it is added once.
    _lean_only(monkeypatch)
    s = Sim(cfg=ON)
    _reclaim(s)
    s.ramp(7028, 7038, 100)
    s.run([7039, 7041, 7043, 7044, 7043, 7041, 7039, 7038, 7040, 7042, 7044, 7045, 7044, 7042])
    seq = [o.decision["lean"] for o in s.outs[-14:]]
    assert seq.count("done") >= 4 and seq[-1] == "up" and "up" in seq[:seq.index("done", 6)]
    y = [e for o in s.outs for e in o.evidence if e["kind"] == "lean"
         and (e["detail"]["level"] or {}).get("id") == "c:Y"]
    assert len(y) >= 5 and sum(e["detail"]["counted"] for e in y) == 1
