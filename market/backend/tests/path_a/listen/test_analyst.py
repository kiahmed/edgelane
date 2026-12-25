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
    assert [s.name for s in f.steps] == ["filter", "verdict", "stock", "options", "decision"]
    assert llm.calls == ["verdict"]                       # one read, not two
    assert all(s.ok for s in f.steps), [(s.name, s.reason) for s in f.steps]
    assert f.outcome == "would_trade" and f.direction == "up"
    dec = f.step("decision").data
    assert dec["play"] == "long call" and dec["strike"] in (100, 102) and "not traded" in dec["note"]
    assert store.saved[-1]["outcome"] == "would_trade" and len(store.saved) >= 4
    assert a.story.lines[0].gist == "Tesla wins $5B robotaxi contract"   # the read's own gist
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
    assert f.outcome == "weak" and [s.name for s in f.steps] == ["filter", "verdict"]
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
    assert llm.calls == ["verdict"]                       # the repeat never reaches the LLM
    assert a.story.public()[0]["weight"] == 2


async def test_llm_failure_and_exception_are_errors():
    a, _, _ = make(FakeLLM(None))
    f = await run_one(a, news("Tesla news", HEARD, published=HEARD))
    assert f.outcome == "error"
    a2, store, _ = make(FakeLLM(raise_judge=True))
    f2 = await run_one(a2, news("Tesla news", HEARD, published=HEARD))
    assert f2.outcome == "error" and "RuntimeError" in f2.steps[-1].reason
    assert store.saved[-1]["outcome"] == "error"


# ---- the volume watch: the move first, the reason second (owner, 2026-12-22) ----

def tape_item(direction="up"):
    return news("TSLA +1.0% on 4.0× volume", HEARD, published=HEARD, platform="tape",
                meta={"direction": direction})


async def test_tape_move_that_does_not_qualify_is_never_searched():
    llm = FakeLLM(why=verdict(gist="Tesla added to index"))
    a, _, _ = make(llm)                                   # no bars: the stock can't confirm
    f = await run_one(a, tape_item())
    v = f.step("verdict")
    assert f.outcome == "unconfirmed" and llm.calls == []
    assert v.ok is None and v.reason == "not searched: the move did not qualify"
    assert v.data["move_first"] is True and v.data["searched"] is False
    assert [x.name for x in f.steps] == ["filter", "verdict", "stock", "options", "decision"]
    assert f.verdict is None and f.cost_usd == 0


async def test_tape_qualifying_move_with_no_reason_is_unexplained():
    llm = FakeLLM(why=None)
    a, _, _ = make(llm, tape=FakeTape({"TSLA": series_with_move()}), options=confirming_options())
    f = await run_one(a, tape_item())
    assert f.outcome == "unconfirmed" and llm.calls == ["why"]
    assert f.step("verdict").ok is False and "could be a fund" in f.step("verdict").reason
    assert f.step("stock").ok is True                     # the move itself did qualify
    d = f.step("decision")
    assert d.data["unexplained"] is True and "no public reason found" in d.reason


async def test_tape_reason_must_point_the_way_the_stock_moved_and_pass_the_bar():
    kw = dict(tape=FakeTape({"TSLA": series_with_move()}), options=confirming_options())
    a, _, _ = make(FakeLLM(why=verdict("down", gist="Tesla recall")), **kw)
    f = await run_one(a, tape_item("up"))
    assert f.outcome == "unconfirmed" and f.step("verdict").data["fail"] == "direction"
    assert "other way" in f.step("decision").reason and f.verdict is None
    kw = dict(tape=FakeTape({"TSLA": series_with_move()}), options=confirming_options())
    a, _, _ = make(FakeLLM(why=verdict(sentiment=0.3, gist="Tesla minor note")), **kw)
    f = await run_one(a, tape_item("up"))
    assert f.outcome == "unconfirmed" and f.step("verdict").data["fail"] == "weak"
    assert "too weak" in f.step("decision").reason and not a.story.lines


async def test_tape_move_that_fades_during_the_search_is_not_traded():
    tape = FakeTape({"TSLA": series_with_move()})

    class SlowLLM(FakeLLM):
        async def why(self, *a):
            tape.set("TSLA", bars_flat(T0, 33, vol=20_000))      # the move is gone
            return await super().why(*a)
    a, _, _ = make(SlowLLM(why=verdict(gist="Tesla added to index")), tape=tape,
                   options=confirming_options())
    f = await run_one(a, tape_item())
    st = f.step("stock")
    assert f.outcome == "unconfirmed" and f.step("verdict").ok is True
    assert st.ok is False and st.data["rechecked"] is True and "re-checked" in st.reason
    assert "stock did not confirm" in f.step("decision").reason


class LiveTape(FakeTape):
    """A tape whose cache is stale until it is read again (like the 60–120 s poller)."""
    def __init__(self, bars, later):
        super().__init__(bars)
        self.later, self.refreshed = later, 0

    async def refresh_bars(self, sym):
        self.refreshed += 1
        self.set(sym, self.later)
        return True


async def test_tape_recheck_reads_fresh_prices_and_holds_the_stock_only_bar():
    """Review batch 14, MED 2: after the search the entry test must hold on prices read
    then — for stock_only that is the big bar, not the small one."""
    # the move fades from +1.0 % to +0.45 %: still a small confirm, no longer a big one
    faded = bars_flat(T0, 30, vol=20_000) + [bar(T0 + timedelta(minutes=30), 100.3, 150_000),
                                             bar(T0 + timedelta(minutes=31), 100.45, 120_000),
                                             bar(T0 + timedelta(minutes=32), 100.45, 100_000),
                                             bar(T0 + timedelta(minutes=33), 100.45, 30_000)]
    tape = LiveTape({"TSLA": series_with_move()}, faded)
    clock = Clock(HEARD + timedelta(minutes=3))               # two finished bars since the item
    a, _, _ = make(FakeLLM(why=verdict(gist="Tesla added to index")), tape=tape, clock=clock)
    f = await run_one(a, news("TSLA +1.0% on 4.0× volume", HEARD + timedelta(minutes=3),
                              published=HEARD, platform="tape", meta={"direction": "up"}))
    st = f.step("stock")
    assert tape.refreshed == 1 and f.step("verdict").ok is True
    assert f.outcome == "unconfirmed" and st.ok is False and st.data["rechecked"] is True
    assert "big move no longer holds" in st.reason
    # the same item with the move still there trades (stock_only)
    held = series_with_move() + [bar(T0 + timedelta(minutes=33), 101.1, 90_000)]
    tape2 = LiveTape({"TSLA": series_with_move()}, held)
    a2, _, _ = make(FakeLLM(why=verdict(gist="Tesla added to index")), tape=tape2,
                    clock=Clock(HEARD + timedelta(minutes=3)))
    f2 = await run_one(a2, news("TSLA +1.0% on 4.0× volume", HEARD + timedelta(minutes=3),
                                published=HEARD, platform="tape", meta={"direction": "up"}))
    assert f2.outcome == "would_trade" and f2.step("decision").data["tier"] == "stock_only"
    assert tape2.refreshed == 1


async def test_tape_recheck_with_no_fresh_prices_does_not_trade():
    """Review batch 15, LOW 1: a failed re-read must not fall back to the old bars."""
    class Down(LiveTape):
        async def refresh_bars(self, sym):
            self.refreshed += 1
            return False
    tape = Down({"TSLA": series_with_move()}, None)
    a, _, _ = make(FakeLLM(why=verdict(gist="Tesla added to index")), tape=tape,
                   options=confirming_options())
    f = await run_one(a, tape_item())
    st = f.step("stock")
    assert tape.refreshed == 1 and f.outcome == "unconfirmed"
    assert st.ok is False and "could not be re-read" in st.reason

    class Boom(LiveTape):
        async def refresh_bars(self, sym):
            raise RuntimeError("x")
    a2, _, _ = make(FakeLLM(why=verdict(gist="Tesla added to index")),
                    tape=Boom({"TSLA": series_with_move()}, None), options=confirming_options())
    assert (await run_one(a2, tape_item())).outcome == "unconfirmed"


async def test_tape_move_already_called_today_is_not_searched_again():
    """(With a live story the filter already ends it as a repeat; this is the case
    where the earlier call has no story line any more.)"""
    llm = FakeLLM(why=verdict(gist="should not be asked"))
    a, _, _ = make(llm, tape=FakeTape({"TSLA": series_with_move()}), options=confirming_options())
    a._fires.append((HEARD - timedelta(minutes=5), "up", "earlier-id", "Tesla wins contract"))
    f = await run_one(a, tape_item())
    assert f.outcome == "repeat" and llm.calls == []
    assert f.step("verdict").reason.startswith("not searched: the same move")
    assert f.step("decision").data["same_move_of"] == "earlier-id"


async def test_volume_moves_with_no_reason_never_fill_the_related_news_slots():
    llm = FakeLLM(verdict(sentiment=0.3))
    a, _, _ = make(llm)
    a.start()
    a.submit(tape_item())                                     # ends unconfirmed, no reason
    await a.drain()
    a.submit(news("Tesla opens a plant", HEARD, published=HEARD, key="n1"))
    await a.drain()
    await a.stop()
    assert a.items[0].outcome == "unconfirmed"
    assert a._related(a.items[1]) == []


async def test_market_items_after_the_trade_cutoff_are_recorded_not_analysed():
    from app.path_a.listen.models import RawItem
    for item in (tape_item(),
                 RawItem(platform="options", item_key="flow-1", headline="TSLA call buying",
                         heard_at=HEARD, published_at=HEARD, symbols=("TSLA",),
                         meta={"direction": "up"})):
        llm = FakeLLM(why=verdict())
        a, store, _ = make(llm, tape=FakeTape({"TSLA": series_with_move()}),
                           options=confirming_options())
        a.d.after_cutoff = lambda now: True
        f = await run_one(a, item)
        assert f.outcome == "dropped" and llm.calls == []
        assert f.step("verdict").data["cutoff"] is True and f.step("stock") is None
        assert store.saved[-1]["outcome"] == "dropped"
    # news is not affected by the cut-off
    llm = FakeLLM(verdict(), verdict())
    a, _, _ = make(llm, tape=FakeTape({"TSLA": series_with_move()}), options=confirming_options())
    a.d.after_cutoff = lambda now: True
    f = await run_one(a, news("Tesla wins giant contract", HEARD, published=HEARD))
    assert f.outcome == "would_trade"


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
    assert a.items[-1].outcome == "repeat" and llm.calls == ["verdict"]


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
    assert f.step("verdict").ok and f.step("judge") is None     # passes the lowered bar
    assert f.outcome == "unconfirmed"                           # (no bars: no stock move)
    # without Gemini the two reads remain: the screen passes, the paid re-read fails
    two = FakeLLM(verdict(sentiment=0.2, materiality=0.2), None)
    two.one_read = False
    a, _, _ = make(two, settings=s)
    f = await run_one(a, news("Tesla news", HEARD, published=HEARD))
    assert f.step("judge").ok and f.outcome == "error" and two.calls == ["judge", "verdict"]


# ---- one read per headline (owner, 2026-12-24) ----

async def test_one_read_sees_the_story_without_the_item_and_adds_its_line():
    llm = FakeLLM(verdict(sentiment=0.3, gist="Tesla plans an event"))
    a, _, _ = make(llm)
    a.start()
    a.submit(news("Tesla plans an event in March", HEARD, published=HEARD))
    await a.drain()
    a.submit(news("Tesla signs a supply deal with a battery maker", HEARD, published=HEARD,
                  key="k2"))
    await a.drain()
    await a.stop()
    assert llm.calls == ["verdict", "verdict"]            # one read each, no screen first
    first_story, second_story = llm.story_seen
    assert first_story == []                              # its own line is not in it
    assert [ln.gist for ln in second_story] == ["Tesla plans an event"]
    assert all(x.step("judge") is None for x in a.items)


async def test_one_read_failure_is_an_error_and_repeat_is_kept():
    a, _, _ = make(FakeLLM(None))
    f = await run_one(a, news("Tesla news", HEARD, published=HEARD))
    assert f.outcome == "error" and [s.name for s in f.steps] == ["filter", "verdict"]
    a, _, _ = make(FakeLLM(verdict(is_new=False)))
    f = await run_one(a, news("Tesla holds event", HEARD, published=HEARD))
    assert f.outcome == "repeat" and f.step("verdict").ok is False
