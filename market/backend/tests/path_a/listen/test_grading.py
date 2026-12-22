"""Stage 1 grading follow-ups and the report (spec §18.8)."""
from __future__ import annotations

from datetime import timedelta

from app.path_a.listen.grading import (
    FOLLOW_UPS_MIN, Grader, excursions, fill, first_move_at, price_before, summarize)
from app.path_a.listen.models import FlowItem
from app.path_a.listen.settings import DEFAULTS
from tests.path_a.listen.fakes_analyst import Clock, FakeStore, FakeTape, bar, bars_flat, et, news

T0 = et(2026, 12, 22, 10, 0)
PUB = T0 + timedelta(minutes=30)
HEARD = PUB + timedelta(seconds=45)


def series():
    return bars_flat(T0, 30) + [bar(T0 + timedelta(minutes=30), 100.6, 5000, high=100.7),
                                bar(T0 + timedelta(minutes=31), 101.2, 4000, high=101.5,
                                    low=100.5),
                                bar(T0 + timedelta(minutes=32), 100.9, 2000, low=99.8)]


def flow(direction="up", platform="benzinga"):
    f = FlowItem(id="i1", ticker="TSLA", day=T0.date(),
                 item=news("Tesla wins contract", HEARD, published=PUB, platform=platform))
    f.direction = direction
    return f


def test_first_move_and_price_before():
    bs = series()
    assert first_move_at(bs, PUB, 2.5, 0.4) == T0 + timedelta(minutes=30)
    assert first_move_at(bs, None, 2.5, 0.4) is None
    assert first_move_at(bars_flat(T0, 40), PUB, 2.5, 0.4) is None
    assert price_before(bs, HEARD) == 100.0               # the 10:30 bar is still open at 10:30:45


def test_excursions_direction_aware():
    bs = series()
    fav, adv = excursions(bs, HEARD, HEARD + timedelta(minutes=5), 100.0, "up")
    assert fav == 1.5 and adv == 0.2
    fav, adv = excursions(bs, HEARD, HEARD + timedelta(minutes=5), 100.0, "down")
    assert fav == 0.2 and adv == 1.5
    assert excursions([], HEARD, HEARD, 100.0, "up") == (None, None)


def test_fill_initial_and_follow_up():
    f = flow()
    g: dict = {}
    fill(g, f, series(), HEARD, None, 100.6, DEFAULTS)
    assert g["px0"] == 100.0 and g["lead_s"] == 45.0
    assert g["first_move_at"].startswith("2026-12-22T10:30") and g["move_lead_s"] == 45.0
    fill(g, f, series(), HEARD + timedelta(minutes=3), 3, 100.9, DEFAULTS)
    assert g["px"]["3"] == 100.9 and g["fav_pct"]["3"] is not None
    assert g["max_fav_pct"] == g["fav_pct"]["3"]
    f2 = flow(direction=None)
    g2: dict = {}
    fill(g2, f2, series(), HEARD, None, 100.6, DEFAULTS)
    assert g2["dir_assumed"] == "up"


async def test_grader_follows_every_horizon():
    clock = Clock(HEARD)
    store = FakeStore()
    tape = FakeTape({"TSLA": series()})
    g = Grader(tape, store, clock=clock, sleep=clock.sleep)
    f = flow()
    await g.track(f)
    assert sorted(f.grading["px"], key=int) == [str(m) for m in FOLLOW_UPS_MIN]
    assert len(store.saved) == 1 + len(FOLLOW_UPS_MIN)
    assert store.saved[-1]["grading"]["max_fav_pct"] is not None
    await g.stop()


async def test_grader_survives_a_bad_tape():
    class Bad(FakeTape):
        def bars(self, t):
            raise RuntimeError("x")
    clock = Clock(HEARD)
    g = Grader(Bad(), FakeStore(), clock=clock, sleep=clock.sleep)
    await g.track(flow())                                   # logs, never raises


def row(platform, outcome, lead, *, fav20=None, adv20=None, mat=0.8, fav10=None, adv10=None):
    gr = {"lead_s": lead}
    if fav20 is not None:
        gr["fav_pct"] = {"10": fav10 if fav10 is not None else fav20, "20": fav20}
        gr["adv_pct"] = {"10": adv10 if adv10 is not None else adv20, "20": adv20}
    return {"platform": platform, "outcome": outcome, "grading": gr,
            "verdict": {"relevant": True, "materiality": mat}}


def test_summarize_pass_fail():
    rows = [row("benzinga", "would_trade", 30, fav20=2.0, adv20=0.3),
            row("benzinga", "would_trade", 60, fav20=0.2, adv20=0.8),
            row("x", "unconfirmed", 20),
            row("wire", "weak", 400, mat=0.3),          # not material → not in lead stats
            row("edgar", "weak", 500),
            {"platform": "tape", "outcome": "dropped", "grading": {}}]
    r = summarize(rows)
    assert r["items"] == 6 and r["outcomes"]["would_trade"] == 2
    assert r["platforms"]["benzinga"]["median_lead_s"] == 45.0
    assert r["platforms"]["wire"]["material"] == 0
    assert r["platforms"]["edgar"]["heard_fast_share"] == 0.0
    wt = r["would_trade"]
    assert wt["count"] == 2 and wt["hits"] == 1 and wt["false_alarms"] == 1
    assert wt["median_fav_20"] == 1.1
    assert r["pass"]["heard_fast_share"] == 0.75 and r["pass"]["heard_fast"] is True
    assert r["pass"]["hit_share"] == 0.5 and r["pass"]["hits"] is True
    empty = summarize([])
    assert empty["pass"]["heard_fast"] is False and empty["would_trade"]["count"] == 0
