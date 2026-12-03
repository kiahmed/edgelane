"""scorecard.py — grades a recorded day offline (replay into memory)."""
from __future__ import annotations

import io

from level_engine import scorecard
from level_engine.brain import create_brain
from level_engine.tick import TickRunner

from ._feeds import CFG, TD, Clock, Driver, et, make_store, path, spx_levels

UP_DAY = (path(6990, 7010, 9) + [7010.0] * 35 + path(7010, 7012, 9) + path(7012, 7048, 13)
          + [7056.0] * 32)


def _recorded(monkeypatch, spots):
    clock = Clock(et(9, 25))
    store = make_store(monkeypatch, clock)
    store.add_level(TD, {"symbol": "SPY", "price": 702.6, "name": "spy pm high"}, TD)
    spx_levels(store)
    live = TickRunner(CFG, store, brain=create_brain(CFG), today=lambda: TD, now=clock)
    d = Driver(live, clock, et(9, 31))
    d.run(spots, spy=700.5)
    d.ts = et(16, 0, 10)
    d.tick(spots[-1], spy=700.5)
    return store


def test_scorecard_grades_an_up_day(monkeypatch):
    store = _recorded(monkeypatch, UP_DAY)
    ticks_before = len(store.ticks)
    cards = scorecard.scorecard(store, CFG, 5)
    assert len(cards) == 1
    c = cards[0]
    assert c.trade_date == TD and c.direction == "up" and c.move_pts > 0
    assert c.destination is not None and c.destination in c.reached
    assert c.flips >= 0 and (c.on_side_pct is None or 0 <= c.on_side_pct <= 100)
    assert len(store.ticks) == ticks_before                 # replay wrote nothing back
    out = io.StringIO()
    scorecard.print_cards(cards, file=out)
    text = out.getvalue()
    assert str(TD) in text and "days · legs" in text


def test_no_recorded_days(monkeypatch):
    from level_engine.store import MemoryStore
    out = io.StringIO()
    scorecard.print_cards(scorecard.scorecard(MemoryStore(), CFG, 5), file=out)
    assert "no recorded days" in out.getvalue()
