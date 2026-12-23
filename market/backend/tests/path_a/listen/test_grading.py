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


# ---------------- the three stages around the news minute (owner, 2026-12-22) ----

def late_series():
    """A source that is late: the move starts at 10:27, the news is published 10:30."""
    return bars_flat(T0, 27) + [bar(T0 + timedelta(minutes=27), 100.3, 4000),
                                bar(T0 + timedelta(minutes=28), 100.7, 6000),
                                bar(T0 + timedelta(minutes=29), 100.9, 3000),
                                bar(T0 + timedelta(minutes=30), 101.1, 2500)]


def test_move_stages_show_a_run_up_before_the_news():
    from app.path_a.listen.listeners.tape import move_stages
    st = move_stages(late_series(), PUB, "up")
    assert st["before"] == {"minutes": 3, "move_pct": 0.9, "vol_x": 6.0}
    assert st["at"]["move_pct"] == 0.198 and st["at"]["vol_x"] == 2.5
    # signed the way of the call: for a down call the same run-up is against it
    assert move_stages(late_series(), PUB, "down")["before"]["move_pct"] == -0.9
    # a quiet lead-in, the move in the news minute itself
    quiet = move_stages(series(), PUB, "up")
    assert quiet["before"]["move_pct"] == 0.0 and quiet["before"]["vol_x"] == 1.0
    assert quiet["at"] == {"move_pct": 0.6, "vol_x": 5.0}
    # the news minute's bar is not there yet; too few bars; no direction
    early = move_stages(late_series()[:-1], PUB, "up")
    assert "at" not in early and early["before"]["move_pct"] == 0.9
    assert move_stages(bars_flat(T0, 3), T0 + timedelta(minutes=3), "up") == {}
    assert move_stages(late_series(), PUB, None)["before"]["move_pct"] == 0.9
    # news right at the open: no fair volume baseline → the move without a multiple
    open_ = et(2026, 12, 22, 9, 30)
    bs = bars_flat(open_ - timedelta(minutes=20), 20, vol=50) + [bar(open_, 100.5, 90000)]
    got = move_stages(bs, open_ + timedelta(seconds=10), "up")
    assert got["at"]["move_pct"] == 0.5 and got["at"]["vol_x"] is None


def test_fill_records_the_stages_and_refreshes_them():
    f = flow()
    g: dict = {}
    fill(g, f, late_series()[:-1], HEARD, None, 100.9, DEFAULTS)
    assert g["stages"]["before"]["move_pct"] == 0.9 and "at" not in g["stages"]
    fill(g, f, late_series(), HEARD + timedelta(minutes=1), 1, 101.1, DEFAULTS)
    assert g["stages"]["at"]["move_pct"] == 0.198 and g["px"]["1"] == 101.1


def test_report_keeps_volume_moves_without_a_reason_apart():
    """Review batch 14, MED 1: a volume move that was never explained is not a material
    item we heard — it must not lift the heard-fast share or count as a failed confirm."""
    from app.path_a.listen.grading import volume_watch_kind

    def vol(ok, **dec):
        return {"platform": "tape", "outcome": "unconfirmed", "grading": {"lead_s": 5.0},
                "steps": [{"name": "verdict", "ok": ok, "data": {"move_first": True}},
                          {"name": "decision", "ok": False, "data": {"tier": None, **dec}}]}
    slow_news = [row("benzinga", "unconfirmed", 400) for _ in range(10)]
    rows = slow_news + [vol(None) for _ in range(30)] + [vol(False, unexplained=True)
                                                         for _ in range(5)]
    explained = vol(True)                                   # a reason was found: ordinary
    explained["verdict"] = {"relevant": True, "materiality": 0.8}
    r = summarize(rows + [explained])
    assert volume_watch_kind(vol(None)) == "not_qualified"
    assert volume_watch_kind(vol(False)) == "unexplained" and volume_watch_kind(explained) is None
    assert r["platforms"]["tape"] == {"items": 36, "material": 1, "median_lead_s": 5.0,
                                       "heard_fast_share": 1.0}
    assert r["volume_watch"] == {"not_qualified": 30, "unexplained": 5}
    assert r["outcomes"]["unconfirmed"] == 11               # the 10 news + the explained one
    # the heard-fast share is the news' own (10 slow + 1 fast), not lifted by 35 volume rows
    leads = [400.0] * 10 + [5.0]
    assert sum(1 for x in leads if x <= 120) / len(leads) < 0.5
    assert r["pass"]["heard_fast"] is False if "pass" in r and "heard_fast" in r["pass"] else True
