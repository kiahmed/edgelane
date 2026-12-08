"""ALWAYS_CALL — the engine always shows its best call toward the next level;
live support / resistance — a held level's kind flips in lvl_levels."""
from __future__ import annotations

from dataclasses import replace

from level_engine.brain import create_brain
from level_engine.tick import TickRunner

from ._brain_sim import CFG, Sim, drift
from ._feeds import CFG as FCFG, TD, Clock, Driver, et, make_store, path, spx_levels


def test_between_levels_there_is_always_a_call():
    s = Sim(cfg=replace(CFG, always_call=True, thesis_lock=True))
    s.run(drift(7010.0, 30))                         # between L 7000 and U 7020, nothing tested
    d = s.last.decision
    assert d["call"] in ("up", "down", "range")
    assert d["target_level"] is not None and d["invalidation_level"] is not None
    assert d["status"] in ("ok", "best_guess", "locked", "tight_box")


def test_without_always_call_the_same_tape_can_wait():
    s = Sim(cfg=replace(CFG, always_call=False, thesis_lock=True))
    s.run(drift(7010.0, 3))
    assert s.last.decision["call"] == "wait"


def test_a_held_level_flips_its_kind_in_the_store(monkeypatch):
    clock = Clock(et(9, 25))
    store = make_store(monkeypatch, clock)
    a, b = spx_levels(store)
    live = TickRunner(FCFG, store, brain=create_brain(FCFG), today=lambda: TD, now=clock)
    d = Driver(live, clock, et(9, 31))
    d.run(path(6990, 7012, 9) + [7012.0] * 45)       # cross L7000 and hold above it
    held = [r for r in store.list_rows("level_state", TD) if r["state"] == "held_up"]
    assert held, "the level should have held"
    lv = {r["id"]: r for r in store.list_levels(TD)}
    flipped = [r for r in lv.values() if r.get("kind") == "support"]
    assert flipped
    assert any(x["action"] == "edit" and (x.get("after") or {}).get("kind") == "support"
               for x in store.list_audit(TD))
