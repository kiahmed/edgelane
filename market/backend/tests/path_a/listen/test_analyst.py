"""TickerAnalyst + DayStory (spec §18.3–§18.5)."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta

from app.path_a.listen.analyst import AnalystDeps, DayStory, TickerAnalyst, passes
from app.path_a.listen.models import StoryLine
from app.path_a.listen.settings import DEFAULTS
from tests.path_a.listen.fakes_analyst import (
    Clock, FakeLLM, FakeOptions, FakeStore, FakeTape, bar, bars_flat, et, news, snap, verdict)

T0 = et(2026, 12, 22, 10, 0)
HEARD = T0 + timedelta(minutes=30, seconds=20)


def series_with_move(direction: str = "up") -> list:
    # Real-sized volumes: the stock_only floors (≥ 50k shares, ≥ $2M) must be met.
    bs = bars_flat(T0, 30, vol=20_000)
    step = 1 if direction == "up" else -1
    return bs + [bar(T0 + timedelta(minutes=30), 100 + 0.3 * step, 150_000),
                 bar(T0 + timedelta(minutes=31), 100 + 0.8 * step, 120_000),
                 bar(T0 + timedelta(minutes=32), 100 + 1.0 * step, 100_000)]


def make(llm, *, tape=None, options=None, clock=None, settings=DEFAULTS, regular=True):
    clock = clock or Clock(HEARD)
    store = FakeStore()
    deps = AnalystDeps(settings=lambda: settings, llm=llm, tape=tape or FakeTape(),
                       options=options or FakeOptions(), store=store, clock=clock,
                       sleep=clock.sleep, is_regular=lambda t: regular)
    return TickerAnalyst("tsla", "Tesla", deps), store, clock


def confirming_options(direction="up"):
    o = FakeOptions()
    o.baselines["TSLA"] = [snap("TSLA", T0, 100, call_vol=100, put_vol=100)]
    if direction == "up":
        o.next = [snap("TSLA", HEARD + timedelta(minutes=2), 101, call_mid=2.5, call_vol=600)]
    else:
        o.next = [snap("TSLA", HEARD + timedelta(minutes=2), 99, put_mid=2.5, put_vol=600)]
    return o


async def run_one(a, item):
    a.start()
    a.submit(item)
    await a.drain()
    await a.stop()
    return a.items[-1]


def test_passes_rule():
    ok, _ = passes(verdict(), DEFAULTS)
    assert ok
    assert not passes(verdict(sentiment=0.3), DEFAULTS)[0]
    assert not passes(verdict(materiality=0.2), DEFAULTS)[0]
    assert not passes(verdict("none"), DEFAULTS)[0]
    assert "not new" in passes(verdict(is_new=False), DEFAULTS)[1]


async def test_full_flow_would_trade():
    llm = FakeLLM(verdict(), verdict(tier="paid", gist="Tesla wins $5B robotaxi contract"))
    tape = FakeTape({"TSLA": series_with_move("up")})
    a, store, clock = make(llm, tape=tape, options=confirming_options())
    f = await run_one(a, news("Tesla wins robotaxi contract", HEARD,
                              published=HEARD - timedelta(seconds=40)))
    assert [s.name for s in f.steps] == ["filter", "judge", "verdict", "stock", "options",
                                         "decision"]
    assert all(s.ok for s in f.steps), [(s.name, s.reason) for s in f.steps]
    assert f.outcome == "would_trade" and f.direction == "up"
    dec = f.step("decision").data
    assert dec["play"] == "long call" and dec["strike"] in (100, 102) and "not traded" in dec["note"]
    assert llm.calls == ["judge", "verdict"]
    assert store.saved[-1]["outcome"] == "would_trade" and len(store.saved) >= 5
    assert a.story.lines[0].gist == "Tesla wins $5B robotaxi contract"   # paid read refines it
    assert not clock.slept                       # early fire: the move is already there
    assert dec["tier"] == "strong" and dec["confirm_s"] == 0
    assert f.step("stock").data["checks"] == 1
    assert f.cost_usd > 0


async def test_down_flow_long_put():
    llm = FakeLLM(verdict("down", sentiment=-0.9), verdict("down", sentiment=-0.9))
    a, _, _ = make(llm, tape=FakeTape({"TSLA": series_with_move("down")}),
                   options=confirming_options("down"))
    f = await run_one(a, news("Tesla recalls 2M cars", HEARD, published=HEARD))
    assert f.outcome == "would_trade" and f.step("decision").data["play"] == "long put"


async def test_unconfirmed_when_tape_flat():
    llm = FakeLLM(verdict(), verdict())
    a, _, _ = make(llm, tape=FakeTape({"TSLA": bars_flat(T0, 40)}), options=confirming_options())
    f = await run_one(a, news("Tesla wins contract", HEARD, published=HEARD))
    assert f.outcome == "unconfirmed" and f.step("stock").ok is False
    assert "stock" in f.step("decision").reason


async def test_options_closed_outside_regular_hours():
    llm = FakeLLM(verdict(), verdict())
    a, _, _ = make(llm, tape=FakeTape({"TSLA": series_with_move()}), options=FakeOptions(),
                   regular=False)
    f = await run_one(a, news("Tesla wins contract", HEARD, published=HEARD))
    # A big stock move (+1.0% ≥ 2× 0.4%) fires stock_only while options are shut.
    assert f.step("options").ok is None and "closed" in f.step("options").reason
    dec = f.step("decision")
    assert f.outcome == "would_trade" and dec.data["tier"] == "stock_only"
    assert dec.data["entry_note"] == "options open 09:33 ET"


async def test_no_baseline_takes_snapshot_when_heard():
    o = FakeOptions()
    o.next = [snap("TSLA", HEARD, 100, call_vol=100, put_vol=100),
              snap("TSLA", HEARD + timedelta(minutes=2), 101, call_mid=2.5, call_vol=600)]
    llm = FakeLLM(verdict(), verdict())
    a, _, _ = make(llm, tape=FakeTape({"TSLA": series_with_move()}), options=o)
    f = await run_one(a, news("Tesla wins contract", HEARD, published=HEARD))
    assert o.snap_calls == 2 and f.step("options").ok
    assert f.step("options").data["baseline"] == "taken when heard"


async def test_weak_and_not_new():
    a, _, _ = make(FakeLLM(verdict(sentiment=0.2)))
    f = await run_one(a, news("Tesla holds event", HEARD, published=HEARD))
    assert f.outcome == "weak" and [s.name for s in f.steps] == ["filter", "judge"]
    assert len(a.story.lines) == 1                       # relevant + new → a story line
    a2, _, _ = make(FakeLLM(verdict(is_new=False)))
    f2 = await run_one(a2, news("Tesla holds event", HEARD, published=HEARD))
    assert f2.outcome == "repeat" and not a2.story.lines


async def test_paid_verdict_can_veto():
    a, _, _ = make(FakeLLM(verdict(), verdict(materiality=0.3)))
    f = await run_one(a, news("Tesla news", HEARD, published=HEARD))
    assert f.outcome == "weak" and f.step("verdict").ok is False


async def test_stale_and_empty_dropped():
    a, _, _ = make(FakeLLM(verdict()))
    f = await run_one(a, news("Old Tesla news", HEARD, published=HEARD - timedelta(minutes=40)))
    assert f.outcome == "dropped" and "stale" in f.steps[0].reason
    a2, _, _ = make(FakeLLM(verdict()))
    f2 = await run_one(a2, news("   ", HEARD))
    assert f2.outcome == "dropped" and f2.steps[0].reason == "empty headline"
    a3, _, _ = make(FakeLLM(verdict(sentiment=0.1)))
    f3 = await run_one(a3, news("Tesla news without time", HEARD))
    assert "no publish time" in f3.steps[0].reason


async def test_duplicate_is_repeat_and_weights_story():
    llm = FakeLLM(verdict(sentiment=0.3))
    a, _, _ = make(llm)
    a.start()
    a.submit(news("Tesla wins giant robotaxi contract with the city", HEARD, published=HEARD))
    a.submit(news("Tesla wins giant robotaxi contract with the city - Reuters", HEARD,
                  published=HEARD, key="k2", platform="wire"))
    await a.drain()
    await a.stop()
    assert [x.outcome for x in a.items] == ["weak", "repeat"]
    assert llm.calls == ["judge"]                         # the repeat never reaches the LLM
    assert a.story.public()[0]["weight"] == 2


async def test_llm_failure_and_exception_are_errors():
    a, _, _ = make(FakeLLM(None))
    f = await run_one(a, news("Tesla news", HEARD, published=HEARD))
    assert f.outcome == "error"
    a2, store, _ = make(FakeLLM(raise_judge=True))
    f2 = await run_one(a2, news("Tesla news", HEARD, published=HEARD))
    assert f2.outcome == "error" and "RuntimeError" in f2.steps[-1].reason
    assert store.saved[-1]["outcome"] == "error"


async def test_tape_item_without_reason_dropped():
    llm = FakeLLM(why=None)
    a, _, _ = make(llm)
    item = news("TSLA +1.0% on 4.0× volume", HEARD, published=HEARD, platform="tape",
                meta={"direction": "up"})
    f = await run_one(a, item)
    assert f.outcome == "dropped" and "could be a fund" in f.step("verdict").reason
    assert llm.calls == ["why"]


async def test_tape_item_with_reason_continues():
    llm = FakeLLM(why=verdict(gist="Tesla added to index"))
    a, _, _ = make(llm, tape=FakeTape({"TSLA": series_with_move()}), options=confirming_options())
    f = await run_one(a, news("TSLA +1.0% on 4.0× volume", HEARD, published=HEARD,
                              platform="tape", meta={"direction": "up"}))
    assert f.outcome == "would_trade" and f.step("verdict").data["why"] is True
    assert a.story.lines[0].gist == "Tesla added to index"


async def test_tape_item_explained_by_live_story():
    llm = FakeLLM(verdict(sentiment=0.3))
    a, _, _ = make(llm)
    a.start()
    a.submit(news("Tesla wins contract", HEARD, published=HEARD))
    a.submit(news("TSLA +1.0% on 4.0× volume", HEARD, published=HEARD, platform="tape",
                  key="t1", meta={"direction": "up"}))
    await a.drain()
    await a.stop()
    assert a.items[-1].outcome == "repeat" and llm.calls == ["judge"]


async def test_queue_keeps_moving_while_confirming():
    llm = FakeLLM(verdict(), verdict())
    a, _, clock = make(llm, tape=FakeTape({"TSLA": bars_flat(T0, 40)}),
                       options=confirming_options())
    gate = asyncio.Event()

    async def slow_sleep(s):
        await gate.wait()
        await clock.sleep(s)
    a.d.sleep = slow_sleep
    a.start()
    a.submit(news("Tesla wins contract", HEARD, published=HEARD))
    a.submit(news("Totally different Tesla factory story", HEARD, published=HEARD, key="k2"))
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(a.items) == 2 and a.snapshot()["confirming"] == 2
    gate.set()
    await a.drain()
    await a.stop()


async def test_day_roll_resets_story():
    a, _, clock = make(FakeLLM(verdict(sentiment=0.3)))
    await run_one(a, news("Tesla news", HEARD, published=HEARD))
    assert a.story.lines
    clock.t = HEARD + timedelta(days=1)
    a.tick()
    assert not a.story.lines and a.story.day.isoformat() == "2026-12-23"


def test_momentum_spends_a_quiet_line():
    st = DayStory(T0.date())
    line = StoryLine(at=T0, platform="x", gist="g", direction="up", materiality=0.8, item_id="i1")
    st.add_line(line, baseline_vol=1000)
    busy = [bar(T0 + timedelta(minutes=m), 101, 3000) for m in range(15)]
    st.update_momentum(busy, T0 + timedelta(minutes=15), 10)
    assert line.live
    quiet = busy + [bar(T0 + timedelta(minutes=m), 101, 800) for m in range(15, 30)]
    st.update_momentum(quiet, T0 + timedelta(minutes=30), 10)
    assert not line.live
    assert st.live_lines() == []


async def test_grader_is_called_and_snapshot_shape():
    calls = []

    class G:
        def track(self, f):
            calls.append(f.id)
    a, _, _ = make(FakeLLM(verdict(sentiment=0.3)))
    a.d.grader = G()
    await run_one(a, news("Tesla news", HEARD, published=HEARD))
    await run_one(a, news("Old", HEARD, published=HEARD - timedelta(hours=2)))
    assert len(calls) == 1                              # only items past the filter
    snapv = a.snapshot()
    assert snapv["ticker"] == "TSLA" and snapv["items"][0]["outcome"] == "dropped"
    assert snapv["counters"] == {"weak": 1, "dropped": 1} and snapv["story"]


async def test_settings_thresholds_are_live():
    s = replace(DEFAULTS, min_sentiment=0.1, min_materiality=0.1)
    a, _, _ = make(FakeLLM(verdict(sentiment=0.2, materiality=0.2), None), settings=s)
    f = await run_one(a, news("Tesla news", HEARD, published=HEARD))
    assert f.step("judge").ok and f.outcome == "error"          # paid tier failed
