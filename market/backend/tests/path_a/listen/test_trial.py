"""Trial rules (spec §18.29, owner 2026-12-26): looser rules tried on the test ledger
only. What matters most here is what they must NOT do: change an item's outcome, make a
signal, touch a user's account, or take anything from the live path."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

from app.path_a.listen import settings as LS
from app.path_a.listen.analyst import AnalystDeps, DailyBudget, TickerAnalyst
from app.path_a.listen.models import Step, item_row
from app.path_a.listen.ports import WhyResult
from app.path_a.listen.settings import DEFAULTS, TrialSettings
from app.path_a.listen.trader import (TEST_ACCOUNT_KEY, TRIAL_HOLDER, TRIAL_LABELS, LocalBook,
                                      trial_account_key, trial_tier)
from app.path_a.listen.trial import measured
from tests.path_a.listen import test_paper_stage2 as T
from tests.path_a.listen.fakes_analyst import (
    Clock, FakeLLM, FakeOptions, FakeStore, bar, bars_flat, news, snap, verdict)
from tests.path_a.listen.test_analyst import HEARD, T0, confirming_options

NO_WINDOW = replace(DEFAULTS, trial=replace(DEFAULTS.trial, window_s=0))


class Calls:
    """The trial ledger's ``on_trial`` (label first), or a plain trader's ``book``."""

    def __init__(self, result=None, error=None, labelled=True):
        self.calls: list[tuple] = []
        self.result = result if result is not None else {"booked": 1, "entry": 2.5}
        self.error, self.labelled = error, labelled

    async def __call__(self, *a, **kw):
        self.calls.append((*a, kw))
        if self.error:
            raise self.error
        return self.result


class TimedTape:
    """Bars appear as the clock reaches them (a move that comes later is not seen early)."""

    def __init__(self, clock, bars):
        self.clock, self._bars = clock, list(bars)

    def bars(self, ticker):
        now = self.clock()
        return [b for b in self._bars if b.ts <= now]

    def last_price(self, ticker):
        b = self.bars(ticker)
        return b[-1].close if b else None

    def health(self):
        return {"state": "up"}


class TrialLLM(FakeLLM):
    """A FakeLLM that also has the trials' own low-priority reason search."""

    def __init__(self, *a, trial_why=None, **kw):
        super().__init__(*a, **kw)
        self.tw = trial_why

    async def why_trial(self, ticker, company, move_desc, since, now):
        self.calls.append("why_trial")
        return WhyResult(self.tw, Step("verdict", self.tw is not None,
                                       "searched" if self.tw else "no reason found", now,
                                       cost_usd=0.06),
                         [{"url": "https://example.com/r"}] if self.tw else [])


def day(move_at: int, *, big: bool = True, direction: str = "up", upto: int = 90) -> list:
    """Quiet 1-min bars from 10:00 with a move starting ``move_at`` minutes in. ``big``
    clears the stock-only rule too; not big: 3× volume and +0.5 %, the stock test only."""
    k = 1 if direction == "up" else -1
    bs = bars_flat(T0, move_at, vol=20_000)
    steps = ((0.3, 150_000), (0.8, 120_000), (1.0, 100_000)) if big else \
        ((0.2, 60_000), (0.5, 50_000), (0.5, 40_000))
    for i, (d, v) in enumerate(steps):
        bs.append(bar(T0 + timedelta(minutes=move_at + i), 100 + d * k, v))
    last = bs[-1].close
    bs += [bar(T0 + timedelta(minutes=m), last, 20_000) for m in range(move_at + 3, upto)]
    return bs


def two_moves(second_big: bool = False) -> list:
    """A small move at 10:30 (+0.5 % on 3× volume) and another at 10:42 — as small, or
    one that qualifies outright."""
    bs = day(30, big=False, upto=42)
    steps = ((0.3, 150_000), (0.8, 120_000), (1.0, 100_000)) if second_big else \
        ((0.2, 60_000), (0.5, 50_000), (0.5, 40_000))
    for i, (d, v) in enumerate(steps):
        bs.append(bar(T0 + timedelta(minutes=42 + i), round(100.5 * (1 + d / 100), 2), v))
    return bs + [bar(T0 + timedelta(minutes=m), bs[-1].close, 20_000) for m in range(45, 90)]


def faded_day() -> list:
    """The stock passes the test for two minutes (10:31–10:32: +0.5 % on 3× volume) and
    is back where it began from 10:33 — inside the live 5-minute window."""
    bs = bars_flat(T0, 30, vol=20_000)
    for i, (d, v) in enumerate(((0.2, 60_000), (0.5, 50_000), (0.5, 40_000))):
        bs.append(bar(T0 + timedelta(minutes=30 + i), 100 + d, v))
    return bs + [bar(T0 + timedelta(minutes=m), 100.0, 20_000) for m in range(33, 90)]


def neutral_options():
    o = FakeOptions()
    o.baselines["TSLA"] = [snap("TSLA", T0, 100)]
    o.next = [snap("TSLA", HEARD + timedelta(minutes=2), 100)]       # nothing changed
    return o


def make(llm, bars, *, trial=None, real=None, test=None, options=None, settings=DEFAULTS,
         regular=True, whys=5, clock=None, room=None):
    clock = clock or Clock(HEARD)
    store = FakeStore()
    deps = AnalystDeps(settings=lambda: settings, llm=llm, tape=TimedTape(clock, bars),
                       options=options or confirming_options(), store=store, clock=clock,
                       sleep=clock.sleep, is_regular=lambda t: regular,
                       on_would_trade=real, on_unexplained=test, on_trial=trial,
                       trial_room=room, trial_whys=DailyBudget(lambda: whys))
    return TickerAnalyst("tsla", "Tesla", deps), clock, store


def headline(at=HEARD, text="Tesla wins a large contract"):
    return news(text, at, published=at)


def move(heard, started=None, direction="up", key="tape-1"):
    return news("TSLA +1.0% on 4.0× volume", heard, published=started or heard,
                platform="tape", key=key, meta={"direction": direction})


async def run(a, *items, clock=None, at=None):
    a.start()
    for it in items:
        a.submit(it)
    await a.drain()
    return a.items[-1]


def untouched(a, f, outcome, counters):
    """An item a trial looked at is otherwise exactly as live left it."""
    assert f.outcome == outcome and a.counters == counters and not a._fires
    assert [x.name for x in f.steps].count("trial") <= 1


# ------------------------------------------------------------------ window ----

async def test_window_watches_a_passing_headline_past_the_live_window():
    trial, real = Calls(), Calls()
    # the stock moves 12 minutes after the headline — 7 minutes after live gave up
    a, clock, store = make(FakeLLM(verdict()), day(42), trial=trial, real=real)
    f = await run(a, headline())
    await a.stop()
    untouched(a, f, "unconfirmed", {"unconfirmed": 1})
    assert f.step("decision").ok is False and "stock did not confirm" in f.step("decision").reason
    assert "(window 300 s)" in f.step("stock").reason              # live's own answer stands
    assert not real.calls                                          # never a signal
    (label, ticker, direction, kw), = trial.calls
    assert (label, ticker, direction) == ("window", "TSLA", "up")
    assert kw["tier"] == trial_tier("window") == "trial:window" and kw["item_id"] == f.id
    st = f.step("trial")
    assert st.ok is True and st.data["label"] == "window" and st.data["trial"] is True
    assert st.data["tier"] == "strong" and 700 <= st.data["pass_s"] <= 900
    assert st.data["window_s"] == 1800 and "not a signal" in st.reason
    assert [x.name for x in f.steps][-2:] == ["decision", "trial"]
    assert store.saved[-1]["outcome"] == "unconfirmed"
    assert any(s["name"] == "trial" for s in store.saved[-1]["steps"])


async def test_window_books_nothing_when_the_stock_never_follows_or_is_too_small():
    trial = Calls()
    a, _, _ = make(FakeLLM(verdict()), bars_flat(T0, 90, vol=20_000), trial=trial)
    f = await run(a, headline())
    await a.stop()
    st = f.step("trial")
    assert not trial.calls and st.ok is None and "did not confirm in 30 min either" in st.reason
    assert st.data["booked"] == 0 and f.outcome == "unconfirmed"
    # a late move the options do not back, and not "big": live's own tiers still decide
    trial = Calls()
    a, _, _ = make(FakeLLM(verdict()), day(42, big=False), trial=trial, options=neutral_options())
    f = await run(a, headline())
    await a.stop()
    st = f.step("trial")
    assert not trial.calls and "too small without the options' backing" in st.reason
    assert st.data["options"]["read"] == "neutral"


async def test_window_stops_when_no_trade_can_open_any_more_and_is_not_a_live_confirm():
    trial = Calls()
    a, clock, _ = make(FakeLLM(verdict()), bars_flat(T0, 90, vol=20_000), trial=trial)
    seen: list[dict] = []
    cut = HEARD + timedelta(minutes=10)

    def after_cutoff(now):
        if now >= HEARD + timedelta(minutes=6):     # the trial is watching on by now
            seen.append(a.snapshot())
        return now >= cut
    a.d.after_cutoff = after_cutoff
    f = await run(a, headline())
    await a.stop()
    assert f.step("trial").ok is None and "last time a trade can open" in f.step("trial").reason
    assert clock.t <= cut + timedelta(seconds=61) and not trial.calls
    assert seen and all(x["confirming"] == 0 and x["trials"] == 1 for x in seen)
    assert a.snapshot()["trials"] == 0


async def test_window_is_off_when_it_is_no_longer_than_the_live_window():
    for s in (NO_WINDOW, replace(DEFAULTS, trial=replace(DEFAULTS.trial, window_s=300)),
              replace(DEFAULTS, trial=replace(DEFAULTS.trial, enabled=False))):
        trial = Calls()
        a, clock, _ = make(FakeLLM(verdict()), day(42), trial=trial, settings=s)
        f = await run(a, headline())
        await a.stop()
        assert not trial.calls and f.step("trial") is None
        assert clock.t <= HEARD + timedelta(seconds=301)          # nothing waited on


async def test_no_trial_runs_unless_the_service_wires_one():
    a, clock, _ = make(FakeLLM(verdict()), day(42), trial=None)
    f = await run(a, headline())
    await a.stop()
    assert f.step("trial") is None and clock.t <= HEARD + timedelta(seconds=301)


# --------------------------------------------------------------- own_story ----

async def test_own_story_checks_the_move_the_filter_sets_aside():
    trial, real = Calls(), Calls()
    # headline 10:30 (the stock is quiet: unconfirmed); the move starts 10:36
    a, clock, _ = make(FakeLLM(verdict(gist="Tesla wins a large contract")), day(36),
                       trial=trial, real=real, settings=NO_WINDOW)
    h = await run(a, headline())
    assert h.outcome == "unconfirmed" and h.step("trial") is None
    weight = a.story._lines[0].weight
    clock.t = HEARD + timedelta(minutes=8)
    f = await run(a, move(clock.t, started=T0 + timedelta(minutes=36)))
    await a.stop()
    untouched(a, f, "repeat", {"unconfirmed": 1, "repeat": 1})
    assert f.step("filter").ok is False and f.step("filter").data["explained_by"] == h.id
    assert [x.name for x in f.steps] == ["filter", "trial"]         # live never checked it
    assert a.story._lines[0].weight == weight + 1 and len(a.story._lines) == 1   # the filter's
    assert not real.calls
    (label, _, direction, kw), = trial.calls
    assert (label, direction, kw["gist"]) == ("own_story", "up", "Tesla wins a large contract")
    d = f.step("trial").data
    assert d["case"] == "repeat" and d["headline_id"] == h.id and d["headline_age_min"] == 8.0
    assert d["tier"] == "strong" and d["underway"] is False and d["headline_outcome"] == "unconfirmed"


async def test_own_story_needs_a_headline_that_passed_and_did_not_fire_itself():
    # a weak headline still makes a story line (and still ends the move "repeat") — but
    # it is no reason
    trial = Calls()
    a, clock, _ = make(FakeLLM(verdict(sentiment=0.3)), day(36), trial=trial, settings=NO_WINDOW)
    h = await run(a, headline())
    assert h.outcome == "weak"
    clock.t = HEARD + timedelta(minutes=8)
    f = await run(a, move(clock.t, started=T0 + timedelta(minutes=36)))
    await a.stop()
    assert f.outcome == "repeat" and f.step("trial") is None and not trial.calls
    # the headline itself made the signal: the later surge is the same trade, not a new one
    trial, real = Calls(), Calls()
    a, clock, _ = make(FakeLLM(verdict()), day(30), trial=trial, real=real, settings=NO_WINDOW)
    h = await run(a, headline())
    assert h.outcome == "would_trade" and len(real.calls) == 1
    clock.t = HEARD + timedelta(minutes=4)
    f = await run(a, move(clock.t, started=HEARD))
    await a.stop()
    assert f.outcome == "repeat" and not trial.calls
    assert "already made a signal" in f.step("trial").reason and f.step("trial").ok is None


async def test_own_story_falls_back_to_the_last_passing_headline_and_never_a_moves_reason():
    # the newest live story line is a WEAK headline; an earlier one passed
    trial = Calls()
    llm = FakeLLM(verdict(gist="Tesla wins a large contract"))
    a, clock, _ = make(llm, day(36), trial=trial, settings=NO_WINDOW)
    h = await run(a, headline())
    assert h.outcome == "unconfirmed"
    a.story._lines[0].line.live = False              # that story is spent
    llm.j = llm.v = verdict(sentiment=0.3, gist="An analyst mentions Tesla")
    clock.t = HEARD + timedelta(minutes=3)
    weak = await run(a, headline(clock.t, "An analyst mentions Tesla in a sector note"))
    assert weak.outcome == "weak"
    clock.t = HEARD + timedelta(minutes=8)
    f = await run(a, move(clock.t, started=T0 + timedelta(minutes=36)))
    await a.stop()
    assert f.outcome == "repeat" and f.step("filter").data["explained_by"] == weak.id
    (label, _, _, kw), = trial.calls
    assert label == "own_story" and kw["gist"] == "Tesla wins a large contract"
    assert f.step("trial").data["headline_id"] == h.id
    # the line is an earlier volume move's found reason — not a headline of ours
    trial, real = Calls(), Calls()
    a, clock, _ = make(FakeLLM(why=verdict(gist="Tesla added to an index")), day(30),
                       trial=trial, real=real, settings=NO_WINDOW)
    first = await run(a, move(HEARD))
    assert first.outcome == "would_trade"
    clock.t = HEARD + timedelta(minutes=4)
    f = await run(a, move(clock.t, started=HEARD, key="tape-2"))
    await a.stop()
    assert f.outcome == "repeat" and f.step("filter").data["explained_by"] == first.id
    assert f.step("trial") is None and not trial.calls


async def test_an_options_flow_items_found_reason_is_not_a_headline_for_a_trial():
    trial = Calls()
    a, _, _ = make(FakeLLM(verdict()), day(30, big=False), trial=trial,
                   options=neutral_options(), settings=NO_WINDOW)
    f = await run(a, headline())                       # a real headline: the trial books
    assert len(trial.calls) == 1
    flow = type(f)(id="flow1", ticker="TSLA", day=f.day, outcome="unconfirmed",
                   item=news("TSLA unusual call volume", HEARD, platform="options",
                             key="flow-1", meta={"direction": "up"}))
    for ok_s in (True, False):
        a._trials.after_confirm(flow, verdict(), None, ok_s=ok_s, ok_o=None, contradict=False,
                                big=False, tier0=None, move_first=False, flow_lead=False,
                                searched=None, snap=None,
                                passes=[{"s": 60, "stock": True, "contra": False}])
    await a.drain()
    await a.stop()
    assert len(trial.calls) == 1 and all(x.name != "trial" for x in flow.steps)


async def test_own_story_records_a_move_already_under_way_when_the_headline_landed():
    trial = Calls()
    # the fall begins 10:28, two minutes before the post reaches us (the NVDA case)
    a, clock, _ = make(FakeLLM(verdict("down")), day(28, direction="down"), trial=trial,
                       settings=NO_WINDOW, options=confirming_options("down"))
    h = await run(a, headline())
    clock.t = HEARD + timedelta(minutes=1)
    f = await run(a, move(clock.t, started=T0 + timedelta(minutes=28), direction="down"))
    await a.stop()
    d = f.step("trial").data
    assert f.outcome == "repeat" and d["underway"] is True and d["headline_id"] == h.id


async def test_own_story_is_the_reason_when_the_search_looks_back_too_short():
    trial, test = Calls(), Calls(labelled=False)
    # headline 10:30, unconfirmed; its line is spent; the move comes 40 minutes later and
    # the 30-minute search finds nothing
    a, clock, _ = make(FakeLLM(verdict(gist="Starship recovered"), why=None), day(68),
                       trial=trial, test=test, settings=NO_WINDOW)
    h = await run(a, headline())
    a.story._lines[0].line.live = False
    clock.t = HEARD + timedelta(minutes=40)
    a.d.options.next = [snap("TSLA", clock.t, 101, call_mid=2.5, call_vol=600)]
    f = await run(a, move(clock.t, started=T0 + timedelta(minutes=68)))
    await a.stop()
    untouched(a, f, "unconfirmed", {"unconfirmed": 2})
    assert "no public reason found" in f.step("decision").reason
    assert len(test.calls) == 1 and f.step("test").ok is True       # the old test trade stays
    (label, _, direction, kw), = trial.calls
    assert (label, direction, kw["gist"]) == ("own_story", "up", "Starship recovered")
    d = f.step("trial").data
    assert d["case"] == "search_none" and d["headline_age_min"] == 40.0 and d["tier"] == "strong"
    assert [x.name for x in f.steps][-2:] == ["test", "trial"]
    # no headline of ours that day: not this trial's case — nothing is written
    trial = Calls()
    a, clock, _ = make(FakeLLM(why=None), day(30), trial=trial, settings=NO_WINDOW)
    f = await run(a, move(HEARD))
    await a.stop()
    assert f.outcome == "unconfirmed" and f.step("trial") is None and not trial.calls


# ----------------------------------------------------------------- options ----

async def test_options_trial_books_a_headline_the_options_did_not_back():
    trial, real = Calls(), Calls()
    a, _, _ = make(FakeLLM(verdict()), day(30, big=False), trial=trial, real=real,
                   options=neutral_options(), settings=NO_WINDOW)
    f = await run(a, headline())
    await a.stop()
    untouched(a, f, "unconfirmed", {"unconfirmed": 1})
    assert "too small without options backing" in f.step("decision").reason and not real.calls
    (label, _, direction, kw), = trial.calls
    assert (label, direction, kw["tier"]) == ("options", "up", "trial:options")
    d = f.step("trial").data
    assert d["case"] == "headline" and d["options"]["read"] == "neutral"
    assert d["options"]["mid_change_pct"] == 0.0 and d["options"]["side"] == "calls"
    # the rule itself would have entered at the first pass: the trial is 4 minutes late,
    # and says so
    assert (d["first_pass_s"], d["late_s"]) == (60, 240)
    assert (d["first_pass_price"], d["price_now"]) == (100.5, 100.5)


async def test_options_trial_records_a_pass_that_faded_instead_of_leaving_it_out():
    # headline: passed at 60 s, gone by the end of the live check — nothing is booked,
    # but the entry the rule would have made is on the record
    trial = Calls()
    a, _, _ = make(FakeLLM(verdict()), faded_day(), trial=trial, options=neutral_options(),
                   settings=NO_WINDOW)
    f = await run(a, headline())
    await a.stop()
    untouched(a, f, "unconfirmed", {"unconfirmed": 1})
    assert "stock did not confirm" in f.step("decision").reason and not trial.calls
    st = f.step("trial")
    assert st.ok is None and st.data["label"] == "options" and st.data["booked"] == 0
    assert "passed at 60 s, then the stock faded" in st.reason
    assert st.data["case"] == "headline_faded" and st.data["faded"] is True
    assert (st.data["first_pass_s"], st.data["first_pass_price"]) == (60, 100.5)
    assert st.data["price_now"] == 100.0
    # the longer window is on: it takes the item (one trial step), and keeps those facts
    trial = Calls()
    a, _, _ = make(FakeLLM(verdict()), faded_day(), trial=trial, options=neutral_options())
    f = await run(a, headline())
    await a.stop()
    st = f.step("trial")
    assert st.data["label"] == "window" and "did not confirm in 30 min either" in st.reason
    assert st.data["faded"] is True and st.data["first_pass_s"] == 60
    # a volume move that faded: recorded, and no search is paid for it
    trial = Calls()
    llm = TrialLLM(trial_why=verdict())
    a, _, _ = make(llm, faded_day(), trial=trial, options=neutral_options(), settings=NO_WINDOW)
    f = await run(a, move(HEARD))
    await a.stop()
    assert llm.calls == [] and not trial.calls and f.outcome == "unconfirmed"
    assert f.step("trial").data["case"] == "move_faded"
    assert f.step("trial").data["first_pass_s"] == 60
    # before the options open the rule does not apply: a pass then is no entry of its
    trial = Calls()
    a, _, _ = make(FakeLLM(verdict()), faded_day(), trial=trial, options=neutral_options(),
                   settings=NO_WINDOW, regular=False)
    f = await run(a, headline())
    await a.stop()
    assert f.outcome == "unconfirmed" and f.step("trial") is None
    assert any(x["stock"] for x in f.step("stock").data["passes"])   # it did pass
    # never passed at all: nothing to record
    trial = Calls()
    a, _, _ = make(FakeLLM(verdict()), bars_flat(T0, 90, vol=20_000), trial=trial,
                   options=neutral_options(), settings=NO_WINDOW)
    f = await run(a, headline())
    await a.stop()
    assert f.step("trial") is None


async def test_options_trial_never_overrides_the_veto_or_the_rule_before_the_options_open():
    # the puts surge under an up move: live's veto — and no trial goes near it
    contra = FakeOptions()
    contra.baselines["TSLA"] = [snap("TSLA", T0, 100)]
    contra.next = [snap("TSLA", HEARD + timedelta(minutes=2), 100, put_mid=2.6, put_vol=900)]
    trial = Calls()
    a, _, _ = make(FakeLLM(verdict()), day(30, big=False), trial=trial, options=contra,
                   settings=NO_WINDOW)
    f = await run(a, headline())
    await a.stop()
    assert "options contradict" in f.step("decision").reason
    assert not trial.calls and f.step("trial") is None
    # before the options open the stricter "big" rule stays: no trial
    trial = Calls()
    a, _, _ = make(FakeLLM(verdict()), day(30, big=False), trial=trial, regular=False,
                   options=neutral_options(), settings=NO_WINDOW)
    f = await run(a, headline())
    await a.stop()
    assert f.outcome == "unconfirmed" and not trial.calls and f.step("trial") is None


async def test_options_trial_searches_a_volume_moves_reason_at_low_priority_only():
    reason = verdict(gist="Tesla added to an index")
    trial, real = Calls(), Calls()
    llm = TrialLLM(why=verdict(gist="never asked"), trial_why=reason)
    a, _, _ = make(llm, day(30, big=False), trial=trial, real=real, options=neutral_options(),
                   settings=NO_WINDOW)
    f = await run(a, move(HEARD))
    await a.stop()
    untouched(a, f, "unconfirmed", {"unconfirmed": 1})
    assert f.step("verdict").reason == "not searched: the move did not qualify"
    assert llm.calls == ["why_trial"] and not real.calls           # live's search never ran
    assert f.verdict is None and not a.story._lines                # no verdict, no story line
    assert f.cost_usd == 0                                         # the item's own cost
    (label, _, direction, kw), = trial.calls
    assert (label, direction, kw["gist"]) == ("options", "up", "Tesla added to an index")
    d = f.step("trial").data
    assert d["case"] == "move" and d["searched"] is True and d["search_cost_usd"] == 0.06
    assert d["options"]["read"] == "neutral"
    assert d["first_pass_s"] == 60 and 0 <= d["bar_age_s"] <= 60    # judged on bars this old


async def test_options_trial_pays_for_no_search_the_ledger_would_refuse():
    asked: list[tuple] = []

    async def room(label, ticker, direction):
        asked.append((label, ticker, direction))
        return "limit reached: 3 news trades open"
    trial = Calls()
    llm = TrialLLM(trial_why=verdict())
    a, _, _ = make(llm, day(30, big=False), trial=trial, options=neutral_options(),
                   settings=NO_WINDOW, room=room)
    f = await run(a, move(HEARD))
    await a.stop()
    assert asked == [("options", "TSLA", "up")]
    assert llm.calls == [] and not trial.calls and a.d.trial_whys.used == 0
    st = f.step("trial")
    assert st.ok is None and st.data["searched"] is False
    assert "limit reached: 3 news trades open (not searched)" in st.reason


async def test_options_trial_reason_must_pass_the_same_bar_and_the_daily_count():
    for tw, why in ((None, "no reason found"),
                    (verdict("down"), "points another way"),
                    (verdict(sentiment=0.3), "too weak")):
        trial = Calls()
        a, _, _ = make(TrialLLM(trial_why=tw), day(30, big=False), trial=trial,
                       options=neutral_options(), settings=NO_WINDOW)
        f = await run(a, move(HEARD))
        await a.stop()
        assert not trial.calls and why in f.step("trial").reason and f.step("trial").ok is None
    # the day's trial searches are used: nothing is searched, nothing booked
    trial = Calls()
    llm = TrialLLM(trial_why=verdict())
    a, _, _ = make(llm, day(30, big=False), trial=trial, options=neutral_options(),
                   settings=NO_WINDOW, whys=0)
    f = await run(a, move(HEARD))
    await a.stop()
    assert llm.calls == [] and not trial.calls
    assert f.step("trial").data["searched"] is False and "not searched" in f.step("trial").reason
    # an llm with no trial search (or a label switched off): no search, no trade
    trial = Calls()
    llm = FakeLLM(why=verdict())
    a, _, _ = make(llm, day(30, big=False), trial=trial, options=neutral_options(),
                   settings=NO_WINDOW)
    f = await run(a, move(HEARD))
    await a.stop()
    assert llm.calls == [] and not trial.calls
    off = replace(NO_WINDOW, trial=replace(NO_WINDOW.trial, options=False))
    trial = Calls()
    a, _, _ = make(TrialLLM(trial_why=verdict()), day(30, big=False), trial=trial,
                   options=neutral_options(), settings=off)
    f = await run(a, move(HEARD))
    await a.stop()
    assert not trial.calls and f.step("trial") is None


# ------------------------------------------------------------- weak_reason ----
# Spec §18.31 (owner, 2026-12-29): SPCX's move was confirmed by the stock and the options,
# a reason was found and rated materiality 0.50 against 0.60 — and no ledger saw it.

WEAK = dict(materiality=0.5, gist="A TV host's trust opened a position")


class SlowWhy(FakeLLM):
    """The search takes time (the clock moves on), and may come back unrated."""

    def __init__(self, *a, clock=None, takes_min=0, rated=None, **kw):
        super().__init__(*a, **kw)
        self.clock, self.takes_min, self.rated = clock, takes_min, rated

    async def why(self, ticker, company, move_desc, since, now):
        self.calls.append("why")
        if self.clock is not None and self.takes_min:
            self.clock.t = self.clock.t + timedelta(minutes=self.takes_min)
        data = {} if self.rated is None else {"rated": self.rated}
        return WhyResult(self.w, Step("verdict", self.w is not None, "searched", self.clock.t
                                      if self.clock is not None else now, data=data,
                                      cost_usd=0.01, latency_s=60.0 * self.takes_min),
                         [{"url": "https://example.com/x", "published_at": "2026-12-22T14:51:00+00:00"}])


async def test_weak_reason_books_a_confirmed_move_whose_reason_is_below_the_bar():
    trial, test = Calls(), Calls(labelled=False)
    a, _, _ = make(FakeLLM(why=verdict(**WEAK)), day(30), trial=trial, test=test,
                   settings=NO_WINDOW)
    f = await run(a, move(HEARD))
    await a.stop()
    untouched(a, f, "unconfirmed", {"unconfirmed": 1})              # the live outcome stands
    assert "too weak" in f.step("verdict").reason and not a.story.lines   # and no story line
    assert not test.calls                                           # not the "no reason" ledger's case
    (label, _, direction, kw), = trial.calls
    assert (label, direction, kw["gist"]) == ("weak_reason", "up", WEAK["gist"])
    assert kw["tier"] == trial_tier("weak_reason")
    d = f.step("trial").data
    assert f.step("trial").ok is True and d["label"] == "weak_reason" and d["tier"] == "strong"
    assert (d["sentiment"], d["materiality"], d["min_materiality"]) == (0.8, 0.5, DEFAULTS.min_materiality)
    assert d["failed"] == ["materiality"] and d["faded"] is False and d["stock"] is True
    # where a rule that needs no reason would have entered: the pass that reached the tier
    assert d["tier_pass_s"] == f.step("stock").data["passes"][-1]["s"]
    assert isinstance(d["tier_pass_price"], float) and isinstance(d["price_now"], float)
    assert d["sources"] == [{"url": "https://example.com/x"}] and d["gist"] == WEAK["gist"]
    # the search took no time here: no bar is newer than the live check's last pass,
    # and the record says so
    assert d["bars_fresh"] is False and d["recheck"] == "no newer price since the search"
    assert d["last_bar_at"] and d["test_trade_of"] is None and d["trial_of"] is None
    # the live path only WROTE more on its own step
    r = f.step("verdict").data
    assert r["fail"] == "weak" and r["rating"]["materiality"] == 0.5 and r["unrated"] is False


async def test_weak_reason_names_which_test_failed_and_keeps_both_numbers():
    trial = Calls()
    a, _, _ = make(FakeLLM(why=verdict(sentiment=0.3, materiality=0.4)), day(30), trial=trial,
                   settings=NO_WINDOW)
    f = await run(a, move(HEARD))
    await a.stop()
    d = f.step("trial").data
    assert d["failed"] == ["sentiment", "materiality"] and (d["sentiment"], d["materiality"]) == (0.3, 0.4)
    assert len(trial.calls) == 1


async def test_weak_reason_records_a_stock_only_move_and_books_nothing():
    trial = Calls()
    a, _, _ = make(FakeLLM(why=verdict(**WEAK)), day(30), trial=trial,
                   options=neutral_options(), settings=NO_WINDOW)
    f = await run(a, move(HEARD))
    await a.stop()
    st = f.step("trial")
    assert not trial.calls and st.ok is None and "recorded only" in st.reason
    assert st.data["tier"] == "stock_only" and st.data["booked"] == 0
    assert st.data["failed"] == ["materiality"] and st.data["tier_pass_price"] is not None
    untouched(a, f, "unconfirmed", {"unconfirmed": 1})


async def test_an_unrated_reason_is_not_a_weak_one():
    """A rating the answer did not give is read as 0.0: an unreadable answer, not this rule's."""
    trial = Calls()
    a, clock, _ = make(None, day(30), trial=trial, settings=NO_WINDOW)
    a.d.llm = SlowWhy(why=verdict(sentiment=0.0, materiality=0.0), clock=clock, rated=False)
    f = await run(a, move(HEARD))
    await a.stop()
    st = f.step("trial")
    assert not trial.calls and st.data["unrated"] is True and st.data["booked"] == 0
    assert "without a rating" in st.reason and f.step("verdict").data["unrated"] is True


async def test_weak_reason_is_only_a_reason_in_the_moves_direction_that_is_below_the_bar():
    for why in (verdict("down", **WEAK), verdict("none", **WEAK), None):
        trial = Calls()
        a, _, _ = make(FakeLLM(why=why), day(30), trial=trial, settings=NO_WINDOW)
        f = await run(a, move(HEARD))
        await a.stop()
        assert not [c for c in trial.calls if c[0] == "weak_reason"]
        assert f.step("trial") is None or f.step("trial").data["label"] != "weak_reason"
    # a reason that passes is a signal, never a trial
    trial, real = Calls(), Calls(labelled=False)
    a, _, _ = make(FakeLLM(why=verdict()), day(30), trial=trial, real=real, settings=NO_WINDOW)
    f = await run(a, move(HEARD))
    await a.stop()
    assert f.outcome == "would_trade" and not trial.calls and f.step("trial") is None
    assert f.step("verdict").data["rating"]["materiality"] == 0.8      # recorded there too
    # switched off: nothing is written
    off = replace(NO_WINDOW, trial=replace(NO_WINDOW.trial, weak_reason=False))
    trial = Calls()
    a, _, _ = make(FakeLLM(why=verdict(**WEAK)), day(30), trial=trial, settings=off)
    f = await run(a, move(HEARD))
    await a.stop()
    assert not trial.calls and f.step("trial") is None


async def test_weak_reason_drops_a_move_that_faded_during_the_search():
    trial = Calls()
    a, clock, _ = make(None, faded_day(), trial=trial, settings=NO_WINDOW)
    a.d.llm = SlowWhy(why=verdict(**WEAK), clock=clock, takes_min=6)
    f = await run(a, move(HEARD))
    await a.stop()
    st = f.step("trial")
    assert not trial.calls and st.ok is None and "faded during the search" in st.reason
    assert st.data["faded"] is True and st.data["booked"] == 0 and st.data["search_s"] == 360.0
    assert st.data["bars_fresh"] is True                            # judged on newer prices
    assert st.data["tier_pass_price"] != st.data["price_now"]
    untouched(a, f, "unconfirmed", {"unconfirmed": 1})


async def test_weak_reason_says_so_when_it_holds_on_a_newer_price_and_books_one_per_move():
    trial = Calls()
    a, clock, _ = make(None, day(30), trial=trial, settings=NO_WINDOW)
    a.d.llm = SlowWhy(why=verdict(**WEAK), clock=clock, takes_min=2)
    f = await run(a, move(HEARD))
    assert f.step("trial").data["recheck"] == "still passes on a newer price"
    assert f.step("trial").data["bars_fresh"] is True and len(trial.calls) == 1
    clock.t = clock.t + timedelta(minutes=1)
    g = await run(a, move(clock.t, started=T0 + timedelta(minutes=30), key="tape-2"))
    await a.stop()
    if g.step("trial") is not None:                                 # the same move again
        assert g.step("trial").data.get("same_move_of") == f.id and len(trial.calls) == 1


async def test_two_items_of_one_move_in_flight_book_one_trial_trade():
    """Review 2026-12-29: "looked, awaited the booking, then recorded" let two items in
    flight both book (§18.34 puts a second volume item 3 minutes after the first)."""
    import asyncio
    from app.path_a.listen.models import FlowItem
    gate = asyncio.Event()

    class Slow(Calls):
        async def __call__(self, *a, **kw):
            self.calls.append((*a, kw))
            await gate.wait()
            return self.result

    slow = Slow()
    a, _, _ = make(FakeLLM(why=None), day(30), trial=slow)
    tr = a._trials
    f1, f2 = (FlowItem(id=f"{i}" * 32, ticker="TSLA", day=HEARD.date(), item=move(HEARD, key=f"tape-{i}"))
              for i in (1, 2))
    both = asyncio.gather(tr._book(f1, "options", "up", "gist", {}),
                          tr._book(f2, "options", "up", "gist", {}))
    for _ in range(20):
        await asyncio.sleep(0)
    gate.set()
    await both
    assert len(slow.calls) == 1 and len(tr.fires["options"]) == 1
    steps = sorted((x.step("trial").data.get("booked") or 0) for x in (f1, f2))
    assert steps == [0, 1]
    assert any("already has one" in x.step("trial").reason for x in (f1, f2))
    # another label is its own ledger: not blocked by this claim
    gate.set()
    f3 = FlowItem(id="3" * 32, ticker="TSLA", day=HEARD.date(), item=move(HEARD, key="tape-3"))
    await tr._book(f3, "weak_reason", "up", "gist", {})
    assert f3.step("trial").data["booked"] == 1
    # a booking that fails gives the move back
    tr.fires["options"].clear()
    a.d = replace(a.d, on_trial=Calls(error=RuntimeError("x")))
    tr.a = a
    f4 = FlowItem(id="4" * 32, ticker="TSLA", day=HEARD.date(), item=move(HEARD, key="tape-4"))
    await tr._book(f4, "options", "up", "gist", {})
    assert not tr.fires["options"] and "booking failed" in f4.step("trial").reason


def test_weak_reason_is_a_label_with_its_own_ledger_and_switch():
    assert "weak_reason" in TRIAL_LABELS and trial_account_key("weak_reason") == "listen_trial_weak_reason"
    assert TrialSettings().weak_reason is True
    s, warn = LS.parse({"enabled": True, "trial": {"weak_reason": False}})
    assert s.trial.weak_reason is False and s.trial.own_story is True and not warn
    s, warn = LS.parse({"enabled": True, "trial": {"weak_reason": "no"}})
    assert s.trial.weak_reason is False and warn                    # not a bool: off, and said


# ------------------------------------------------------------ the guarantees ----

async def test_one_trial_trade_per_move_and_a_failure_stays_in_the_trial():
    trial = Calls()
    a, clock, _ = make(FakeLLM(verdict()), two_moves(), trial=trial,
                       options=neutral_options(), settings=NO_WINDOW)
    first = await run(a, headline())
    assert first.step("trial").ok is True
    clock.t = HEARD + timedelta(minutes=12)
    a.story._lines[0].line.live = False
    second = await run(a, headline(clock.t, "Tesla is awarded a second, unrelated order"))
    await a.stop()
    assert second.outcome == "unconfirmed" and second.step("stock").ok is True
    assert len(trial.calls) == 1                                   # the same move
    assert second.step("trial").data["same_move_of"] == first.id
    assert second.step("trial").ok is None and "already has one" in second.step("trial").reason
    # booking blows up: the item is exactly as live left it, and says why
    boom = Calls(error=RuntimeError("ledger down"))
    a, _, _ = make(FakeLLM(verdict()), day(30, big=False), trial=boom,
                   options=neutral_options(), settings=NO_WINDOW)
    f = await run(a, headline())
    await a.stop()
    assert f.outcome == "unconfirmed" and a.counters == {"unconfirmed": 1}
    assert f.step("trial").ok is False and "booking failed (RuntimeError)" in f.step("trial").reason


async def test_a_trial_that_crashes_never_reaches_the_item(monkeypatch):
    from app.path_a.listen import trial as TR

    def broken(self, *a, **k):
        raise RuntimeError("bug in a trial")
    monkeypatch.setattr(TR.Trials, "after_confirm", broken)
    a, _, store = make(FakeLLM(verdict()), day(42), trial=Calls())
    f = await run(a, headline())
    await a.stop()
    assert f.outcome == "unconfirmed" and f.step("decision").ok is False
    assert all(s.name != "trial" for s in f.steps) and store.saved[-1]["outcome"] == "unconfirmed"


async def test_a_trial_that_breaks_inside_says_so_on_the_item(monkeypatch):
    """Review 2026-12-29: a trial task that raised left only a log line — the item looked
    as if no rule had looked at the move (the very gap weak_reason was built to close)."""
    from app.path_a.listen import trial as TR

    async def broken(self, *a, **k):
        raise RuntimeError("bug inside a trial")
    monkeypatch.setattr(TR.Trials, "_check", broken)
    trial = Calls()
    a, _, store = make(FakeLLM(why=verdict(**WEAK)), day(30), trial=trial, settings=NO_WINDOW)
    f = await run(a, move(HEARD))
    await a.stop()
    st = f.step("trial")
    assert st is not None and st.ok is None and st.reason.startswith("RuntimeError")
    assert st.data == {"label": "weak_reason", "trial": True, "booked": 0, "fault": "RuntimeError"}
    assert "bug inside" not in st.reason                            # the type, never the text
    assert not trial.calls and a._trials.running == 0
    untouched(a, f, "unconfirmed", {"unconfirmed": 1})
    assert store.saved[-1]["outcome"] == "unconfirmed"
    # and when even writing the step fails, the item is still exactly as live left it
    async def no_note(self, *a, **k):
        raise OSError("store down")
    monkeypatch.setattr(TR.Trials, "_note", no_note)
    a, _, _ = make(FakeLLM(why=verdict(**WEAK)), day(30), trial=Calls(), settings=NO_WINDOW)
    f = await run(a, move(HEARD))
    await a.stop()
    assert f.step("trial") is None and a._trials.running == 0
    untouched(a, f, "unconfirmed", {"unconfirmed": 1})


async def test_a_real_signal_is_never_a_trial_and_a_trial_never_blocks_one():
    trial, real = Calls(), Calls()
    a, clock, _ = make(FakeLLM(verdict()), day(30), trial=trial, real=real)
    f = await run(a, headline())
    await a.stop()
    assert f.outcome == "would_trade" and len(real.calls) == 1
    assert not trial.calls and f.step("trial") is None
    # a trial trade is not in the would-trade memory: the next real call still fires
    trial, real = Calls(), Calls()
    a, clock, _ = make(FakeLLM(verdict()), two_moves(second_big=True), trial=trial, real=real,
                       options=neutral_options(), settings=NO_WINDOW)
    await run(a, headline())
    assert len(trial.calls) == 1 and not a._fires
    clock.t = HEARD + timedelta(minutes=12)
    a.story._lines[0].line.live = False
    a.d.options.next = [snap("TSLA", clock.t, 101, call_mid=2.5, call_vol=600)]
    again = await run(a, headline(clock.t, "Tesla is awarded a second, unrelated order"))
    await a.stop()
    assert again.outcome == "would_trade" and len(real.calls) == 1
    assert "same_move_of" not in again.step("decision").data


async def test_users_see_nothing_of_a_trial():
    from app.path_a.listen import public_api as P
    trial = Calls({"booked": 1, "entry": 2.5, "contract": {
        "strike": 101, "side": "call", "expiration": "2026-12-24"}})
    a, _, _ = make(FakeLLM(verdict()), day(42), trial=trial)
    f = await run(a, headline())
    await a.stop()
    row = item_row(f)
    assert any(s["name"] == "trial" for s in row["steps"])
    assert P.public_paper(row) is None
    out = P.rich_item(row, "TSLA", {}, None, HEARD + timedelta(minutes=40), paper_on=True)
    text = json.dumps(out).lower()
    assert out["paper"] is None and out["outcome"] == "unconfirmed"
    assert "trial" not in text and "2.5" not in text and "101" not in text


def test_measured_reports_what_the_options_did():
    base = snap("TSLA", T0, 100)
    assert measured(base, None, "up") == {"read": "no reading"}
    assert measured(None, base, "up") == {"read": "no baseline"}
    up = measured(base, snap("TSLA", HEARD, 101, call_mid=2.5, call_vol=600), "up")
    assert up["read"] == "confirm" and up["side"] == "calls" and up["mid_change_pct"] == 25.0
    assert measured(base, snap("TSLA", HEARD, 100), "up")["read"] == "neutral"
    assert measured(base, snap("TSLA", HEARD, 99, put_mid=2.6, put_vol=900), "up")["read"] == "contradict"


# ---------------------------------------------------------------- settings ----

def test_settings_parse_the_trial_section():
    assert DEFAULTS.trial == TrialSettings(enabled=True, own_story=True, options=True,
                                           window_s=1800, search_daily=5)
    s, w = LS.parse({"enabled": True})
    assert s.trial == DEFAULTS.trial and not w
    s, w = LS.parse({"enabled": True, "trial": {"window_s": 900, "options": False,
                                                 "search_daily": 0}})
    assert (s.trial.window_s, s.trial.options, s.trial.search_daily) == (900, False, 0) and not w
    assert s.trial.enabled and s.trial.own_story
    s, w = LS.parse({"enabled": True, "trial": {"enabled": "yes", "window_s": 99999, "x": 1}})
    assert s.trial.enabled is False and s.trial.window_s == 3600          # clamped
    assert len(w) == 3 and any("trial.x" in x for x in w)
    s, w = LS.parse({"enabled": True, "trial": "on"})
    assert s.trial.enabled is False and any("trial" in x for x in w)
    # the live rules are not the trial's to change
    assert s.confirm_window_s == DEFAULTS.confirm_window_s == 300


# ------------------------------------------------------ the ledger and service ----

async def test_each_trial_has_its_own_ledger_limits_and_totals():
    from app.path_a.listen.service import TRIAL_EXITS_KEY, build_test_trader
    from tests.path_a.listen.test_batch7 import ON, make_svc, tick

    class Sb:
        def __init__(self):
            self.asked: list[tuple] = []

        async def select_many(self, table, select="*", filters=None, **kw):
            self.asked.append((table, dict(filters or {})))
            if "realised_usd" in select:
                key = (filters or {}).get("account_key", "")
                n = 50.0 if key.endswith("window") else -20.0
                return [{"status": "closed", "realised_usd": n + 1.3, "realised_pct": 9.99,
                         "entry_premium": 2.5, "contracts": 1, "detail": {"net_usd": n}}]
            return []

        async def upsert(self, *a, **k):
            return True

    class Hours:
        is_regular = staticmethod(lambda now: True)
        session_close = staticmethod(T.close_at(16, 0))
        day_known = staticmethod(lambda now: True)
    sb = Sb()
    clock = Clock(T.et(2026, 12, 22, 10, 30))
    traders = {}
    for label in TRIAL_LABELS:
        tr = build_test_trader(object(), lambda: ON, T.Opts(T.chain()), Hours(), sb,
                               lambda t: False, account_key=trial_account_key(label),
                               holder_id=TRIAL_HOLDER, read_priority="trial")
        tr.d.sleep = lambda s: asyncio.sleep(0)
        tr.d.clock = clock
        traders[label] = tr
    keys = {tr.d.paper.account_key for tr in traders.values()}
    assert keys == {"listen_trial_own_story", "listen_trial_window", "listen_trial_options",
                    "listen_trial_weak_reason"}
    assert TEST_ACCOUNT_KEY not in keys
    w = traders["window"]
    assert isinstance(w.d.paper.book, LocalBook) and w.d.read_priority == "trial"
    assert await w.d.users_for("NVDA") == [TRIAL_HOLDER]
    # one label at its limit takes nothing from another
    got = [await w.book(sym, "up", tier=trial_tier("window")) for sym in ("AAA", "BBB", "CCC", "DDD")]
    assert [g["booked"] for g in got] == [1, 1, 1, 0] and "limit" in got[3]["reason"]
    # asked first, the ledger says so without reading a price — and counts nothing
    reads, refused = w.d.options.calls if hasattr(w.d.options, "calls") else None, w.refused
    assert "limit reached" in await w.room("DDD", "up", tier=trial_tier("window"))
    assert await traders["options"].room("DDD", "up", tier=trial_tier("options")) is None
    assert await w.room("DDD", None) == "no direction" and w.refused == refused
    assert reads is None or w.d.options.calls == reads
    other = await traders["options"].book("DDD", "up", tier=trial_tier("options"))
    assert other["booked"] == 1
    assert {t.account_key for t in w.d.paper.open_trades()} == {"listen_trial_window"}
    assert all(t.trade_id.startswith("test-") and set(t.shared) == {TRIAL_HOLDER}
               for t in w.d.paper.open_trades())

    svc, state, _, _ = make_svc(clock, settings=ON)
    assert svc.snapshot()["trial"] is None                        # none built: nothing shown
    svc.parts.trial_traders = traders
    await svc.step()
    await tick()
    for label in TRIAL_LABELS:
        assert TRIAL_EXITS_KEY + label in svc._tasks              # each runs its own exits
    await tick(5)
    h = svc.snapshot()["trial"]
    assert h["state"] == "on" and h["search_daily"] == 5 and set(h["labels"]) == set(TRIAL_LABELS)
    assert h["labels"]["window"]["rule"] == "30 min (live 5)"
    assert h["labels"]["window"]["totals"]["net_usd"] == 50.0
    assert h["labels"]["options"]["totals"]["net_usd"] == -20.0   # its own, not a shared total
    assert h["labels"]["window"]["open"] == 3 and h["labels"]["options"]["open"] == 1
    # one label off, then the whole switch; the exits loops stay (open positions close)
    state.settings = replace(ON, trial=replace(ON.trial, options=False, window_s=0))
    state.mono += 1.0
    await svc.step()
    await tick()
    h = svc.snapshot()["trial"]
    assert (h["labels"]["options"]["state"], h["labels"]["window"]["state"],
            h["labels"]["own_story"]["state"]) == ("off", "off", "on")
    state.settings = replace(ON, trial=replace(ON.trial, enabled=False), enabled=False)
    state.mono += 1.0
    await svc.step()
    await tick()
    assert svc.snapshot()["trial"]["state"] == "off"
    assert all(not svc._tasks[TRIAL_EXITS_KEY + x].done() for x in TRIAL_LABELS)
    await svc.shutdown()


def test_build_listen_wires_the_trials():
    import inspect
    from app.path_a.listen import service
    src = inspect.getsource(service.build_listen)
    assert "on_trial=alerting(on_trial, trial_alerts) if trial_traders else None" in src
    assert "trial_room=trial_room if trial_traders else None" in src
    assert "read_priority=TRIAL_PRIORITY" in src and "trial_account_key(label)" in src


# ------------------------------------------- never in a live read's way ----

async def test_a_live_confirm_never_waits_behind_a_trials_option_read():
    """Review 2026-12-26, MEDIUM 1: a trial waits its turn for a long time; a confirm of
    the same ticker must not wait with it, nor be handed the trial's reading."""
    from app.path_a.listen import budget as B
    from app.path_a.listen.market import OptionsWatch
    from app.path_a.listen.trial import READ_PRIORITY
    from tests.path_a.listen.test_market import Client, Clock as MClock, T0 as MT0
    gate = asyncio.Event()
    chains: list[str] = []

    class Slow(Client):
        async def options_chain(self, sym, exp, greeks=True):
            chains.append(B.PRIORITY.get())
            if B.PRIORITY.get() == B.TRIAL_PRIORITY:
                await gate.wait()
            return await super().options_chain(sym, exp, greeks)
    clock = MClock(MT0)
    w = OptionsWatch(Slow(), clock=clock, sleep=clock.sleep)

    async def read(p, shared=False):
        with B.priority(p):
            return await (w.snapshot_shared("TSLA") if shared else w.snapshot("TSLA"))
    assert READ_PRIORITY == B.TRIAL_PRIORITY == "trial"
    assert B.WATCHER_PRIORITY["trial"] == "normal"        # it waits its turn, like "core"
    # a trial read shed by the watcher is not "the options are starved"
    wb = B.WatcherBudget(type("W", (), {"health": lambda self: {}})(), monotonic=lambda: 0.0)
    wb.note_skip("trial")
    assert wb.health()["options_starved"] is False
    wb.note_skip("baseline")
    assert wb.health()["options_starved"] is True
    slow = asyncio.create_task(read("trial"))             # a trial's read, held up
    await asyncio.sleep(0)
    for p in ("confirm", "core", "trade"):                # every live reader goes through
        assert await asyncio.wait_for(read(p), 1.0) is not None and not slow.done()
    live = w.latest("TSLA")
    gate.set()
    got = await slow
    assert got is not None and w.latest("TSLA") is live   # never "the latest" for live
    # a trial alone: live's next shared read is its own, not the trial's
    w2 = OptionsWatch(Client(), clock=clock, sleep=clock.sleep)
    with B.priority("trial"):
        assert await w2.snapshot("TSLA") is not None
    assert w2.latest("TSLA") is None
    n = w2.calls
    with B.priority("confirm"):
        assert await w2.snapshot_shared("TSLA") is not None
    assert w2.calls > n and w2.latest("TSLA") is not None
    # … while a trial may use live's reading
    n = w2.calls
    with B.priority("trial"):
        assert await w2.snapshot_shared("TSLA") is w2.latest("TSLA")
    assert w2.calls == n


async def test_trial_searches_take_one_ai_slot_however_many_moves_come_at_once():
    """Review 2026-12-26, MEDIUM 2: the searches and the live headline read share four
    slots; a market-wide move must not fill them with trial searches."""
    import json as _json
    from app.path_a.listen import llm as L
    from tests.path_a.listen import test_one_read as R
    fast, main = R.Gem(R.FAST, _json.dumps(R.GOOD)), R.Gem(R.MAIN, _json.dumps(R.GOOD))
    llm, _, _ = R.make(fast, main)
    gate = asyncio.Event()
    inside: list[tuple] = []

    async def slow_search(ticker, prompt, extract, schema, *, stage, priority):
        async with llm._sem:                      # as the real search holds its slot
            inside.append((ticker, stage, priority))
            await gate.wait()
        return None, "error: test", 0.0, []
    llm.grounded_json = slow_search
    tasks = [asyncio.create_task(llm.why_trial(t, t, "up 1%", R.NOW - timedelta(minutes=30),
                                               R.NOW)) for t in ("AAA", "BBB", "CCC", "DDD", "EEE")]
    await asyncio.sleep(0.01)
    assert inside == [("AAA", "listen_trial_why", "low")]            # one at a time
    assert llm._sem._value == L.MAX_CONCURRENT - 1
    out = await asyncio.wait_for(asyncio.gather(*[R.read(llm) for _ in range(3)]), 2.0)
    assert all(v is not None for v, _ in out)                        # live reads got slots
    live = asyncio.create_task(llm.why("ZZZ", "Z", "up 1%", R.NOW - timedelta(minutes=30), R.NOW))
    await asyncio.sleep(0.01)
    assert inside[-1] == ("ZZZ", "listen_why", "breaking")           # live's search: not queued
    gate.set()
    res = await asyncio.gather(*tasks, live)
    assert all(r.verdict is None for r in res) and len(inside) == 6
