"""Review batch 4 (fork F's gate): every finding has a probe here. Hermetic."""
from __future__ import annotations

from datetime import timedelta

from app.path_a.listen.analyst import AnalystDeps, TickerAnalyst
from app.path_a.listen.listeners.tape import big_confirm, detect_surge, stock_confirms
from app.path_a.listen.settings import DEFAULTS, big_thresholds
from tests.path_a.listen.fakes_analyst import (
    Clock, FakeLLM, FakeOptions, FakeStore, FakeTape, bar, bars_flat, et, news, snap, verdict)

T0 = et(2026, 12, 22, 10, 0)
HEARD = T0 + timedelta(minutes=30, seconds=20)          # 10:30:20 ET


class TimedTape(FakeTape):
    """Bars appear once the fake clock reaches their minute (the in-progress bar too)."""

    def __init__(self, clock, bars, ticker="TSLA"):
        super().__init__({ticker: bars})
        self.clock = clock

    def bars(self, ticker):
        now = self.clock()
        return [b for b in self._bars.get(ticker, []) if b.ts <= now]


def make(llm, *, tape, options=None, clock=None, settings=DEFAULTS, regular=lambda t: True):
    clock = clock or Clock(HEARD)
    deps = AnalystDeps(settings=lambda: settings, llm=llm, tape=tape,
                       options=options or FakeOptions(), store=FakeStore(), clock=clock,
                       sleep=clock.sleep, is_regular=regular)
    return TickerAnalyst("tsla", "Tesla", deps), clock


async def run_one(a, item):
    a.start()
    a.submit(item)
    await a.drain()
    await a.stop()
    return a.items[-1]


def item(at=HEARD, headline="Tesla wins robotaxi contract"):
    return news(headline, at, published=at - timedelta(seconds=10))


# ----------------------------------------------------------- HIGH 1 --

async def test_weak_first_pass_keeps_watching_until_strong():
    """+0.5 % / 2.6× at 0 s (options neutral), then +1.5 % / 9× with calls +30 % at
    60 s → strong (the old gate stopped at the first weak pass: unconfirmed)."""
    clock = Clock(HEARD)
    bars = bars_flat(T0, 30, vol=20_000) + [
        bar(T0 + timedelta(minutes=30), 100.5, 52_000),
        bar(T0 + timedelta(minutes=31), 101.5, 180_000),
        bar(T0 + timedelta(minutes=32), 101.6, 90_000)]
    o = FakeOptions()
    o.baselines["TSLA"] = [snap("TSLA", T0, 100, call_vol=100, put_vol=100)]
    # (same spot in every snapshot: the fake's strikes follow spot)
    o.next = [snap("TSLA", HEARD, 100, call_mid=2.02, call_vol=150),           # neutral
              snap("TSLA", HEARD + timedelta(seconds=30), 100, call_mid=2.03, call_vol=160),
              snap("TSLA", HEARD + timedelta(seconds=60), 100, call_mid=2.6,
                   call_vol=900)]                                              # +30 %
    a, _ = make(FakeLLM(verdict(), verdict()), tape=TimedTape(clock, bars), options=o,
                clock=clock)
    f = await run_one(a, item())
    st = f.step("stock")
    assert f.outcome == "would_trade" and f.step("decision").data["tier"] == "strong"
    assert 55 <= st.data["confirm_s"] <= 95 and st.data["checks"] >= 2
    first = st.data["passes"][0]
    assert first["stock"] is True and first["options"] is None      # weak pass, kept going
    assert f.step("options").ok is True


async def test_contradiction_is_rechecked_once_then_final():
    clock = Clock(HEARD)
    bars = bars_flat(T0, 30, vol=20_000) + [
        bar(T0 + timedelta(minutes=30 + i), 100 + 0.4 * (i + 1), 150_000) for i in range(6)]
    base = snap("TSLA", T0, 100, call_vol=100, put_vol=100)
    contra = snap("TSLA", HEARD, 100, put_mid=2.6, put_vol=900)
    o = FakeOptions()
    o.baselines["TSLA"] = [base]
    o.next = [contra]                                       # repeats: still contradicting
    a, _ = make(FakeLLM(verdict(), verdict()), tape=TimedTape(clock, bars), options=o,
                clock=clock)
    f = await run_one(a, item())
    assert f.outcome == "unconfirmed" and "checked twice" in f.step("decision").reason
    contras = [p for p in f.step("stock").data["passes"] if p["contra"]]
    assert len(contras) == 2


async def test_one_contradiction_that_clears_does_not_block():
    clock = Clock(HEARD)
    bars = bars_flat(T0, 30, vol=20_000) + [
        bar(T0 + timedelta(minutes=30 + i), 100 + 0.4 * (i + 1), 150_000) for i in range(6)]
    o = FakeOptions()
    o.baselines["TSLA"] = [snap("TSLA", T0, 100, call_vol=100, put_vol=100)]
    o.next = [snap("TSLA", HEARD, 100, put_mid=2.6, put_vol=900),              # blip
              snap("TSLA", HEARD + timedelta(seconds=30), 100, call_mid=2.7,
                   call_vol=1500, put_mid=2.0, put_vol=950)]
    a, _ = make(FakeLLM(verdict(), verdict()), tape=TimedTape(clock, bars), options=o,
                clock=clock)
    f = await run_one(a, item())
    assert f.outcome == "would_trade", f.step("decision").reason
    assert f.step("stock").data["passes"][0]["contra"] is True


# ------------------------------------------------------------ MED 2 --

KW = dict(volume_x=5.0, move_pct=0.8, pre_volume_x=10.0, pre_move_pct=1.6,
          min_shares=50_000, min_dollars=2_000_000)


def _big(bars, since, now, direction="up", **kw):
    return big_confirm(bars, since, direction, now, **{**KW, **kw})


def test_big_confirm_needs_volume_and_move_and_a_second_bar():
    flat = bars_flat(T0, 30, vol=20_000)
    since = T0 + timedelta(minutes=30)

    def after(*rows):
        return flat + [bar(since + timedelta(minutes=i), c, v) for i, (c, v) in enumerate(rows)]
    now = since + timedelta(minutes=5)
    ok, why, _ = _big(after((101.0, 150_000), (101.2, 90_000)), since, now)
    assert ok, why
    assert not _big(after((100.3, 300_000), (100.4, 90_000)), since, now)[0]   # volume, no move
    assert not _big(after((101.5, 60_000), (101.6, 50_000)), since, now)[0]    # move, 3× volume
    assert "holding" in _big(after((101.5, 150_000), (100.3, 60_000)), since, now)[1]  # faded
    assert not _big(after((101.0, 150_000), (101.2, 90_000)), since,
                    since + timedelta(seconds=90))[0]                       # 1 finished bar only
    cheap = [bar(b.ts, 5.0 * b.close / 100, b.volume) for b in after((101.0, 150_000),
                                                                      (101.2, 90_000))]
    assert "$" in _big(cheap, since, now)[1]                               # $ floor ($5 stock)
    assert not _big(after((99.0, 150_000), (98.8, 90_000)), since, now)[0]     # wrong way


async def test_probe_0600_thin_premarket_bar_never_fires():
    """06:00 ET, a 40-share baseline, one 250-share bar at +0.45 %: no would_trade."""
    t0 = et(2026, 12, 22, 5, 30)
    heard = et(2026, 12, 22, 6, 0, 5)
    clock = Clock(heard)
    bars = bars_flat(t0, 30, vol=40) + [bar(et(2026, 12, 22, 6, 0), 100.45, 250)] + [
        bar(et(2026, 12, 22, 6, 1 + i), 100.45, 40) for i in range(8)]
    a, _ = make(FakeLLM(verdict(), verdict()), tape=TimedTape(clock, bars), clock=clock,
                regular=lambda t: False)
    f = await run_one(a, item(heard))
    assert f.outcome == "unconfirmed", f.step("decision").reason
    assert f.step("stock").data["big"] is False


async def test_probe_0929_news_with_an_ordinary_opening_bar_never_fires():
    """News at 09:29, then the ordinary opening bar (+0.45 %, 150k vs a 2k premarket
    baseline): the opening bar is never compared with premarket bars."""
    t0 = et(2026, 12, 22, 9, 0)
    heard = et(2026, 12, 22, 9, 29, 10)
    clock = Clock(heard)
    bars = bars_flat(t0, 30, vol=2_000) + [bar(et(2026, 12, 22, 9, 30), 100.45, 150_000)] + [
        bar(et(2026, 12, 22, 9, 31 + i), 100.45, 90_000) for i in range(8)]
    o = FakeOptions()

    def regular(t):
        x = t.astimezone(et(2026, 12, 22, 9).tzinfo)
        return (x.hour, x.minute) >= (9, 30)
    a, _ = make(FakeLLM(verdict(), verdict()), tape=TimedTape(clock, bars), clock=clock,
                options=o, regular=regular)
    f = await run_one(a, item(heard))
    assert f.outcome == "unconfirmed"
    assert f.step("stock").ok is False and "no regular-session" in f.step("stock").reason


def test_tape_surge_never_compares_the_open_with_premarket():
    t0 = et(2026, 12, 22, 9, 0)
    bars = bars_flat(t0, 30, vol=2_000) + [
        bar(et(2026, 12, 22, 9, 30), 100.1, 150_000), bar(et(2026, 12, 22, 9, 31), 100.3, 90_000),
        bar(et(2026, 12, 22, 9, 32), 100.6, 150_000)]
    assert detect_surge(bars, 2.5, 0.4) is None
    # a premarket surge still compares with premarket bars
    pm = bars_flat(et(2026, 12, 22, 7, 0), 30, vol=2_000) + [
        bar(et(2026, 12, 22, 7, 30 + i), 100 + 0.3 * (i + 1), 30_000) for i in range(3)]
    assert detect_surge(pm, 2.5, 0.4)["direction"] == "up"


def test_stock_confirms_open_baseline_needs_twice_the_move():
    t0 = et(2026, 12, 22, 9, 0)
    since = et(2026, 12, 22, 9, 29)
    base = bars_flat(t0, 29, vol=2_000)
    small = base + [bar(et(2026, 12, 22, 9, 30), 100.5, 150_000)]
    big = base + [bar(et(2026, 12, 22, 9, 30), 101.0, 150_000)]
    assert stock_confirms(small, since, "up", 2.5, 0.4)[0] is False
    ok, why, data = stock_confirms(big, since, "up", 2.5, 0.4)
    assert ok and data["baseline"] == "open" and "not judged" in why


def test_premarket_thresholds_are_stricter():
    assert big_thresholds(DEFAULTS, premarket=True) == (10.0, 1.6)
    assert DEFAULTS.big_min_shares == 50_000 and DEFAULTS.big_min_dollars == 2_000_000


# ------------------------------------------------------------ MED 3 --

import asyncio  # noqa: E402

import pytest  # noqa: E402

from app.path_a.listen.budget import (BudgetedClient, BudgetSkipped, TradierBudget,  # noqa: E402
                                      priority)


class Mono:
    def __init__(self):
        self.t = 0.0
        self.slept = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s
        await asyncio.sleep(0)


def budget(rate=45.0, state=None):
    m = Mono()
    b = TradierBudget(lambda: rate, monotonic=m, sleep=m.sleep,
                      rate_state=lambda: state or {}, wall=lambda: 1000.0)
    return b, m


async def test_budget_degrades_flow_first_then_baselines_never_core():
    b, m = budget(rate=40)
    for _ in range(20):                          # spend half the bucket
        assert await b.take("core")
    assert await b.take("flow") is False         # < 50 % left → flow skips
    assert await b.take("baseline") is True      # ≥ 25 % → baselines still go
    for _ in range(9):
        await b.take("core")
    assert await b.take("baseline") is False     # < 25 % → baselines skip too
    for _ in range(10):
        assert await b.take("core")              # core drains the bucket …
    assert await b.take("core") is True and m.slept    # … then WAITS, never skips
    assert b.skipped == {"flow": 1, "baseline": 1}


async def test_a_429_anywhere_backs_everyone_off():
    b, m = budget()
    b.report_429(5)                              # at least 30 s
    assert await b.take("flow") is False and await b.take("baseline") is False
    assert await b.take("core") is True and sum(m.slept) >= 30


async def test_low_rate_limit_header_yields_to_matrix():
    b, m = budget(state={"x-ratelimit-available": "5", "x-ratelimit-allowed": "120",
                         "observed_at": 990.0})
    assert b.header_low()
    assert await b.take("flow") is False and await b.take("baseline") is False
    assert await b.take("core") is True and m.slept == [2.0]      # a short pause first
    stale, _ = budget(state={"x-ratelimit-available": "5", "x-ratelimit-allowed": "120",
                             "observed_at": 100.0})
    assert not stale.header_low()


async def test_budgeted_client_takes_tokens_and_spreads_429():
    class TradierRateLimitError(Exception):
        retry_after_sec = 12.0

    class Client:
        n = 0

        async def stock_quotes(self, syms):
            Client.n += 1
            return {s: {"last": 1.0} for s in syms}

        async def options_chain(self, sym, exp, greeks=False):
            raise TradierRateLimitError("429")
        plain = "attr"
    b, m = budget(rate=10)
    c = BudgetedClient(Client(), b)
    assert c.plain == "attr" and await c.stock_quotes(["TSLA"]) == {"TSLA": {"last": 1.0}}
    with pytest.raises(TradierRateLimitError):
        await c.options_chain("TSLA", "2026-12-24")
    assert b.rate_limited == 1 and b.backoff_until >= 30
    with priority("flow"):
        with pytest.raises(BudgetSkipped):
            await c.stock_quotes(["TSLA"])
    assert Client.n == 1


async def test_options_watch_skip_is_not_an_error_and_baselines_are_low_priority():
    from app.path_a.listen.market import OptionsWatch
    from tests.path_a.listen.test_gate_flow_etf import ChainClient
    b, m = budget(rate=10)
    b.report_429(0)
    w = OptionsWatch(BudgetedClient(ChainClient(), b), clock=lambda: HEARD,
                     monotonic=m, sleep=m.sleep, is_regular=lambda t: True)
    w.set_targets(__import__("app.path_a.listen.models", fromlist=["Targets"]).Targets(
        symbols=frozenset({"TSLA"})))
    assert await w.baseline_cycle(600) == 0 and w.skipped == 1
    assert w.health()["state"] != "down"
    assert b.skipped.get("baseline") == 1


# ------------------------------------------------------------- LOW 5 --

def test_premium_change_needs_a_real_mid_and_beyond_the_spread():
    from app.path_a.listen.market import mid_change_pct
    from app.path_a.listen.ports import OptionLeg
    assert mid_change_pct(OptionLeg(100, 0.04, 0.06, 1, "a"),
                          OptionLeg(100, 0.09, 0.11, 1, "a")) is None        # $0.05 mid
    assert mid_change_pct(OptionLeg(100, 1.80, 2.20, 1, "a"),
                          OptionLeg(100, 2.00, 2.40, 1, "a")) == 0.0         # inside spread
    assert round(mid_change_pct(OptionLeg(100, 1.95, 2.05, 1, "a"),
                                OptionLeg(100, 2.45, 2.55, 1, "a")), 1) == 25.0


# ------------------------------------------------------------- LOW 6 --

class Cal:
    async def session(self, d, s):
        from app.path_a.loop import DaySession, _at
        from datetime import time
        if d.month == 12 and d.day == 25:
            return DaySession(d, False, source="calendar")
        if d.month == 12 and d.day == 24:
            return DaySession(d, True, _at(d, time(4)), _at(d, time(9, 30)),
                              _at(d, time(13, 0)), half_day=True)
        return DaySession(d, d.weekday() < 5, _at(d, time(4)), _at(d, time(9, 30)),
                          _at(d, time(16, 0)))


async def test_market_hours_half_day_and_holiday():
    from app.path_a.listen.hours import MarketHours
    h = MarketHours(Cal())
    await h.prefetch(et(2026, 12, 23, 12))
    assert h.is_regular(et(2026, 12, 24, 12, 59)) and not h.is_regular(et(2026, 12, 24, 13, 1))
    assert not h.is_regular(et(2026, 12, 25, 11)) and not h.in_session(et(2026, 12, 25, 11))
    assert h.in_session(et(2026, 12, 24, 16, 59)) and not h.in_session(et(2026, 12, 24, 17, 1))
    # Dec 25 2026 is a Friday (closed) → the next session opens Monday Dec 28 04:00
    assert h.next_open(et(2026, 12, 24, 18)) == et(2026, 12, 28, 4)


# ------------------------------------------------------------- LOW 7 --

async def test_on_demand_etf_takes_desk_items_only():
    from app.path_a.listen.models import RawItem
    from tests.path_a.listen.test_desk import svc
    sv, _, made, _ = svc()
    await sv.step()
    await sv.ensure_analyst("SMH")
    sv.parts.router.set_targets(sv.targets)
    await sv.emit(RawItem(platform="benzinga", item_key="b1", headline="SMH outflows",
                          heard_at=HEARD, symbols=("SMH", "TSLA")))
    assert made["SMH"].items == [] and len(made["TSLA"].items) == 1 and sv.dropped_etf == 1
    await sv.shutdown()


# ------------------------------------------------------------- LOW 4 --

async def test_flow_focus_is_news_tickers_then_rq():
    from tests.path_a.listen.test_desk import svc
    sv, _, made, _ = svc(watch=("TSLA", "NVDA", "AMD", "PLTR"))
    await sv.step()
    sv.rq_tickers = {"PLTR", "AMD"}
    made["NVDA"].has_news_today = lambda: True
    await sv.ensure_analyst("SMH")
    made["SMH"].has_news_today = lambda: True
    assert sv.flow_focus() == ["NVDA", "AMD", "PLTR"]          # ETFs left out
    await sv.shutdown()


# ------------------------------------------------------------- LOW 8 --

async def test_why_not_searched_is_not_no_reason_and_flow_budget():
    from app.path_a.listen.analyst import DailyBudget
    from app.path_a.listen.models import RawItem, Step
    from app.path_a.listen.ports import WhyResult

    class CapLLM(FakeLLM):
        async def why(self, *a):
            self.calls.append("why")
            return WhyResult(None, Step("verdict", False, "cost cap", HEARD), [])
    flow = RawItem(platform="options", item_key="flow-1", headline="TSLA call buying",
                   heard_at=HEARD, published_at=HEARD, symbols=("TSLA",),
                   meta={"direction": "up"})
    clock = Clock(HEARD)
    a, _ = make(CapLLM(), tape=FakeTape({"TSLA": bars_flat(T0, 45)}), clock=clock)
    f = await run_one(a, flow)
    v = f.step("verdict")
    assert v.reason.startswith("not searched") and v.data["searched"] is False
    tape_item = news("TSLA +1% on 4× volume", HEARD, published=HEARD, platform="tape",
                     meta={"direction": "up"})
    a2, _ = make(CapLLM(), tape=FakeTape({"TSLA": bars_flat(T0, 45)}))
    f2 = await run_one(a2, tape_item)
    assert f2.outcome == "dropped" and f2.step("verdict").reason.startswith("not searched")

    llm = FakeLLM(why=None)
    clock = Clock(HEARD)
    deps = AnalystDeps(settings=lambda: DEFAULTS, llm=llm,
                       tape=FakeTape({"TSLA": bars_flat(T0, 45)}), options=FakeOptions(),
                       store=FakeStore(), clock=clock, sleep=clock.sleep,
                       is_regular=lambda t: True, flow_whys=DailyBudget(lambda: 1))
    a3 = TickerAnalyst("TSLA", "Tesla", deps)
    a3.start()
    for k in ("f1", "f2"):
        a3.submit(RawItem(platform="options", item_key=k, headline=f"TSLA call buying {k}",
                          heard_at=HEARD, published_at=HEARD, symbols=("TSLA",),
                          meta={"direction": "up"}))
    await a3.drain()
    await a3.stop()
    assert llm.calls == ["why"]                              # budget 1: one search
    assert "budget" in a3.items[-1].step("verdict").reason


# ------------------------------------------------------------- LOW 9 --

async def test_second_fire_same_move_is_linked_not_counted():
    from app.path_a.listen.grading import summarize
    from app.path_a.listen.models import item_row
    clock = Clock(HEARD)
    bars = bars_flat(T0, 30, vol=20_000) + [
        bar(T0 + timedelta(minutes=30 + i), 100 + 0.4 * (i + 1), 150_000) for i in range(20)]
    a, _ = make(FakeLLM(verdict(), verdict()), tape=TimedTape(clock, bars), clock=clock)
    a.start()
    a.submit(item(HEARD, "Tesla wins robotaxi contract with Austin"))
    await a.drain()
    clock.t = clock.t + timedelta(minutes=5)
    a.submit(news("Reuters: Tesla robotaxi deal with the city confirmed by mayor office",
                  clock.t, published=clock.t))
    await a.drain()
    await a.stop()
    f1, f2 = list(a.items)
    assert f1.outcome == "would_trade" and f2.outcome == "repeat"
    assert f2.step("decision").data["same_move_of"] == f1.id
    assert summarize([item_row(f1), item_row(f2)])["would_trade"]["count"] == 1


# ------------------------------------------------------------ LOW 10 --

async def test_publish_payload_keeps_derived_etfs_apart():
    from tests.path_a.listen.test_desk import FakeLLM as DeskLLM, FakePub, desk, post, triage
    pub = FakePub()

    async def verify(syms):
        return set(syms)

    async def ensure(t):
        from tests.path_a.listen.test_desk import FakeAnalyst
        return FakeAnalyst(t), "on demand"
    llm = DeskLLM(triage(market_wide=True, market_direction="down", materiality=0.9,
                         sectors=[{"name": "semiconductors", "direction": "down"}],
                         tickers=[{"ticker": "NVDA", "direction": "down", "confidence": 0.9}]))
    d, _ = desk(llm=llm, pub=pub, verify=verify, ensure=ensure)
    await d.process(post(author="realdonaldtrump"))
    m = pub.msgs[0]
    assert [t["ticker"] for t in m["tickers"]] == ["NVDA"]
    assert [e["ticker"] for e in m["etfs"]] == ["SPY", "QQQ", "SMH"]
    assert all(e["derived"] is True and "confidence" not in e for e in m["etfs"])


# ------------------------------------------------- desk repost dedupe --

async def test_repost_by_another_account_is_neither_triaged_nor_published_twice():
    from tests.path_a.listen.test_desk import FakeLLM as DeskLLM, FakePub, desk, post, triage
    pub = FakePub()
    tri = triage(market_wide=True, market_direction="down", materiality=0.9,
                 sectors=[{"name": "semiconductors", "direction": "down"}])
    llm = DeskLLM(tri, {**tri, "repeat_of_earlier": True})
    d, _ = desk(llm=llm, pub=pub)
    text = ("We will be banning all Nvidia chip sales to China effective immediately, "
            "no exceptions, America First!")
    f1 = await d.process(post(text, author="realdonaldtrump", key="t1"))
    f2 = await d.process(post("RT " + text, author="deitaone", key="d1"))       # near-dup
    f3 = await d.process(post("TRUMP SAYS U.S. TO BAN NVDA CHIP SALES TO CHINA — "
                              "EFFECTIVE IMMEDIATELY", author="deitaone", key="d2"))
    assert f1.outcome == "routed" and len(pub.msgs) == 1
    assert f2.outcome == "repeat" and len(llm.calls) == 2               # d1 never triaged
    assert f3.outcome == "repeat" and "repeat" in f3.steps[-1].reason   # the model said so
    assert "Earlier market-moving posts today" in llm.calls[1][2]
    assert "realdonaldtrump: Tesla to build Model 2" in llm.calls[1][2]  # t1's gist, fenced


# ------------------------------------------------- off-hours hold --

class HoldTape(FakeTape):
    """The tape cache as the poller keeps it: bars up to now; last price = the last
    bar so far (Friday's after-hours close over the weekend)."""

    def __init__(self, clock, bars):
        super().__init__({"TSLA": bars})
        self.clock = clock

    def bars(self, ticker):
        return [b for b in self._bars.get(ticker, []) if b.ts <= self.clock()]

    def last_price(self, ticker):
        b = self.bars(ticker)
        return b[-1].close if b else None


class GateClock(Clock):
    """Sleeps wait for ``gate`` (so a test can look at the item mid-hold)."""

    def __init__(self, t):
        super().__init__(t)
        self.gate = asyncio.Event()

    async def sleep(self, s):
        await self.gate.wait()
        await super().sleep(s)


async def test_weekend_post_is_held_for_monday_0400_and_fires_on_a_big_gap():
    from app.path_a.listen.grading import Grader
    fri = [bar(et(2026, 12, 18, 15, 30) + timedelta(minutes=i), 350.0, 5_000)
           for i in range(270)]                                    # 15:30 → 19:59
    mon = [bar(et(2026, 12, 21, 4, 0) + timedelta(minutes=i), 357.0 + 0.1 * i, 80_000)
           for i in range(40)]                                     # +2 % gap from 04:00
    heard = et(2026, 12, 20, 16, 20, 4)                            # Sunday
    clock = GateClock(heard)
    tape = HoldTape(clock, fri + mon)
    store = FakeStore()
    grader = Grader(tape, store, settings=lambda: DEFAULTS, clock=clock, sleep=clock.sleep,
                    follow_ups=(1, 3))
    deps = AnalystDeps(settings=lambda: DEFAULTS, llm=FakeLLM(verdict(), verdict()),
                       tape=tape, options=FakeOptions(), store=store, clock=clock,
                       sleep=clock.sleep, grader=grader, is_regular=lambda t: False)
    a = TickerAnalyst("TSLA", "Tesla", deps)
    a.start()
    a.submit(news("Elon: FSD approved in China", heard, published=heard - timedelta(seconds=4)))
    for _ in range(20):
        await asyncio.sleep(0)
    f = a.items[-1]
    st = f.step("stock")
    assert f.outcome == "pending" and st.ok is None and "pending_open" in st.reason
    assert "Mon Dec 21 04:00" in st.reason and st.data["ref_close"] == 350.0
    assert not grader._tasks                       # graded from the release, not Sunday
    clock.t = heard + timedelta(minutes=30)
    a.tick()                                       # Sunday, no bars: the line stays live
    assert a.story.live_lines() and a.snapshot()["held"] == 1
    clock.gate.set()
    await a.drain()
    a.tick()                                       # Monday: the day story rolled …
    assert a.story.day.isoformat() == "2026-12-21"
    assert [ln.item_id for ln in a.story.lines] == [f.id]          # … and carried the line
    st = f.step("stock")
    assert f.outcome == "would_trade" and f.step("decision").data["tier"] == "stock_only"
    assert st.ok and st.data["held_from"].startswith("2026-12-21T04:00")
    assert not any((x.data or {}).get("pending_open") for x in f.steps)
    assert f.step("decision").data["entry_note"] == "options open 09:33 ET"
    await asyncio.gather(*list(grader._tasks), return_exceptions=True)
    assert f.grading["held_from"].startswith("2026-12-21T04:00") and "3" in f.grading["px"]
    assert a.snapshot()["held"] == 0
    await a.stop()


async def test_weekend_post_with_no_gap_is_unconfirmed_after_the_held_window():
    fri = [bar(et(2026, 12, 18, 15, 30) + timedelta(minutes=i), 350.0, 5_000)
           for i in range(270)]
    mon = [bar(et(2026, 12, 21, 4, 0) + timedelta(minutes=i), 350.3, 80_000)
           for i in range(60)]                                     # +0.1 %: nothing
    heard = et(2026, 12, 20, 16, 20, 4)
    clock = Clock(heard)
    a, _ = make(FakeLLM(verdict(), verdict()), tape=HoldTape(clock, fri + mon), clock=clock,
                regular=lambda t: False)
    f = await run_one(a, news("Elon: FSD approved in China", heard, published=heard))
    assert f.outcome == "unconfirmed" and "window 1800 s" in f.step("stock").reason


async def test_weak_off_hours_item_is_not_held():
    heard = et(2026, 12, 20, 16, 20, 4)
    a, _ = make(FakeLLM(verdict(materiality=0.2)), tape=FakeTape(), clock=Clock(heard))
    f = await run_one(a, news("Tesla makes great cars", heard, published=heard))
    assert f.outcome == "weak" and a.snapshot()["held"] == 0


# ------------------------------------------- found by the end-to-end sim --

async def test_service_does_not_await_a_started_analysts_run_task():
    """A real analyst's start() returns its run task; the supervisor awaited it and
    hung at the first start — no listener ever ran."""
    from tests.path_a.listen.test_desk import svc
    sv, _, made, _ = svc()

    async def forever():
        await asyncio.Event().wait()
    tasks = []

    def start():
        t = asyncio.create_task(forever())
        tasks.append(t)
        return t
    orig = sv.parts.make_analyst

    def make_(t, c):
        a = orig(t, c)
        a.start = start
        return a
    sv.parts.make_analyst = make_
    await asyncio.wait_for(sv.step(), 2.0)
    assert sv.active and tasks
    for t in tasks:
        t.cancel()
    await sv.shutdown()


async def test_a_weak_story_line_does_not_explain_a_market_move():
    from app.path_a.listen.models import RawItem
    clock = Clock(HEARD)
    a, _ = make(FakeLLM(verdict(materiality=0.1), why=None),
                tape=FakeTape({"TSLA": bars_flat(T0, 45)}), clock=clock)
    a.start()
    a.submit(item(HEARD, "Tesla makes great cars"))
    await a.drain()
    assert a.items[-1].outcome == "weak" and a.story.live_lines()
    a.submit(RawItem(platform="tape", item_key="tape-1", headline="TSLA +1% on 5× volume",
                     heard_at=HEARD, published_at=HEARD, symbols=("TSLA",),
                     meta={"direction": "up"}))
    await a.drain()
    await a.stop()
    assert a.items[-1].outcome != "repeat"               # searched, not hidden


def test_momentum_ends_through_ordinary_volume_noise():
    from app.path_a.listen.analyst import DayStory
    from app.path_a.listen.models import StoryLine
    st = DayStory(T0.date())
    ln = StoryLine(at=T0, platform="x", gist="g", direction="up", materiality=0.8, item_id="i")
    st.add_line(ln, baseline_vol=1000)
    noisy = [bar(T0 + timedelta(minutes=m), 101, 1000 + (150 if m % 2 else -150))
             for m in range(25)]
    st.update_momentum(noisy, T0 + timedelta(minutes=25), 10)
    assert not ln.live


def test_snapshots_keep_strikes_that_still_overlap_after_a_big_move():
    from app.path_a.listen.market import options_confirms, snap_from_chain
    rows = [{"option_type": t, "strike": k, "bid": b, "ask": b + 0.1, "volume": v,
             "symbol": f"{t}{k}"} for t in ("call", "put")
            for k, b, v in [(k, 2.0, 100) for k in range(160, 201, 2)]]
    base = snap_from_chain("NVDA", T0, 180.0, "2026-12-24", rows)
    f = {"put": 1.5, "call": 0.8}
    later = [{**r, "bid": r["bid"] * f[r["option_type"]], "ask": r["ask"] * f[r["option_type"]],
              "volume": r["volume"] + (900 if r["option_type"] == "put" else 50)} for r in rows]
    now = snap_from_chain("NVDA", T0 + timedelta(minutes=5), 172.8, "2026-12-24", later)
    ok, why, data = options_confirms(base, now, "down")       # −4 %: still comparable
    assert ok, why
    assert data["legs"] >= 4


# ------------------------------------------- found by the replay of 2025-06-05 --

def test_a_premarket_line_is_spent_against_the_regular_sessions_own_volume():
    """07:13 premarket line, baseline ~5k; regular volume ~200k is NOT a running story."""
    from app.path_a.listen.analyst import DayStory
    from app.path_a.listen.models import StoryLine
    pre_t = et(2026, 12, 22, 7, 13)
    st = DayStory(pre_t.date())
    ln = StoryLine(at=pre_t, platform="tape", gist="g", direction="down",
                   materiality=0.7, item_id="i")
    st.add_line(ln, baseline_vol=5000, baseline_regular=False)
    open_t = et(2026, 12, 22, 9, 30)
    reg = [bar(open_t + timedelta(minutes=m), 100, 200_000 + (m % 3) * 10_000)
           for m in range(150)]
    st.update_momentum(reg, open_t + timedelta(minutes=150), 10)
    assert not ln.live


def test_a_premarket_line_stays_live_while_regular_volume_still_surges():
    from app.path_a.listen.analyst import DayStory
    from app.path_a.listen.models import StoryLine
    pre_t = et(2026, 12, 22, 7, 13)
    st = DayStory(pre_t.date())
    ln = StoryLine(at=pre_t, platform="tape", gist="g", direction="down",
                   materiality=0.7, item_id="i")
    st.add_line(ln, baseline_vol=5000, baseline_regular=False)
    open_t = et(2026, 12, 22, 9, 30)
    reg = [bar(open_t + timedelta(minutes=m), 100, 200_000 if m < 60 else 900_000)
           for m in range(70)]
    st.update_momentum(reg, open_t + timedelta(minutes=70), 10)
    assert ln.live


def test_a_tape_item_starts_where_the_move_started():
    """The gate measures the surge itself: published = the first bar of the move."""
    import asyncio as _a
    from app.path_a.listen.listeners.tape import MOVE_BARS, TapePoller
    bars = [bar(T0 + timedelta(minutes=m), 100.0, 10_000) for m in range(30)]
    bars += [bar(T0 + timedelta(minutes=30), 99.6, 60_000),
             bar(T0 + timedelta(minutes=31), 99.2, 80_000)]
    now = T0 + timedelta(minutes=32, seconds=5)
    got = []

    async def fetch(sym, day):
        return bars

    async def emit(it):
        got.append(it)
    tp = TapePoller(fetch, settings=lambda: DEFAULTS, clock=lambda: now)
    tp._bars["TSLA"] = bars
    _a.run(tp._check("TSLA", emit))
    assert got, "surge not detected"
    it = got[0]
    assert it.published_at == bars[-MOVE_BARS].ts
    ok, why, data = stock_confirms(bars, it.published_at, "down", DEFAULTS.volume_surge_x,
                                   DEFAULTS.move_min_pct)
    assert ok, why                                     # the surge confirms itself
    assert data["ref_close"] == bars[-1 - MOVE_BARS].close


def test_news_inside_a_running_move_is_judged_against_the_session():
    """A 40-minute selloff inflates the 20-bar median; the session median does not."""
    open_t = et(2026, 12, 22, 9, 30)
    bars = [bar(open_t + timedelta(minutes=m), 100.0, 200_000) for m in range(150)]
    px = 100.0
    for m in range(150, 190):                            # the selloff, 600k a minute
        px *= 0.999
        bars.append(bar(open_t + timedelta(minutes=m), px, 600_000))
    since = open_t + timedelta(minutes=190)
    bars += [bar(since, px * 0.996, 1_200_000), bar(since + timedelta(minutes=1), px * 0.993,
                                                     900_000)]
    ok, why, data = stock_confirms(bars, since, "down", 2.5, 0.4)
    assert ok, why
    assert data["baseline_vol"] == 200_000


def test_a_hot_author_short_post_passes_the_filter():
    from app.path_a.listen.desk import prefilter
    from app.path_a.listen.models import RawItem
    d = DEFAULTS.desk

    def x(text, reply=False):
        return RawItem(platform="x", item_key=text, headline=text, text=text, heard_at=T0,
                       author="elonmusk", meta={"is_reply": reply})
    assert not prefilter(x("Kill Bill https://t.co/abc"), (), d)[0]
    assert prefilter(x("Kill Bill https://t.co/abc"), (), d, hot=True)[0]
    assert prefilter(x("@someone Such ingratitude", reply=True), (), d, hot=True)[0]
    assert not prefilter(x("💯 https://t.co/abc"), (), d, hot=True)[0]
    assert not prefilter(x("Exactly"), (), d, hot=True)[0]


# ------------------------------------- option data counts only from 09:33 ET --

def test_options_open_setting_is_validated():
    from app.path_a.listen.settings import parse
    assert DEFAULTS.options_open == "09:33"
    s, w = parse({"enabled": True, "options_open": "09:40"})
    assert s.options_open == "09:40" and not w
    for bad in ("9:3x", "08:00", "12:00", 933, None):
        s, w = parse({"enabled": True, "options_open": bad})
        assert s.options_open == "09:33" and w


def test_the_one_options_gate():
    from app.path_a.listen.hours import DEFAULT_HOURS, options_gate
    d = (2026, 12, 22)
    assert not DEFAULT_HOURS.options_live(et(*d, 9, 30))
    assert not DEFAULT_HOURS.options_live(et(*d, 9, 32, 59))
    assert DEFAULT_HOURS.options_live(et(*d, 9, 33))
    assert not DEFAULT_HOURS.options_live(et(*d, 16, 0))
    assert not DEFAULT_HOURS.options_live(et(2026, 12, 26, 10, 0))        # Saturday
    assert DEFAULT_HOURS.options_live(et(*d, 9, 40), "09:40")
    assert not options_gate(et(*d, 9, 31), True, "09:33")
    assert DEFAULT_HOURS.is_regular(et(*d, 9, 31))                         # the stock is open


def test_last_nights_option_quotes_are_ignored():
    from app.path_a.listen.hours import options_cutoff
    from app.path_a.listen.market import snap_from_chain
    now = et(2026, 12, 22, 9, 35)
    cut = options_cutoff(now)
    ms = lambda t: int(t.timestamp() * 1000)                              # noqa: E731
    stale, fresh = ms(et(2026, 12, 21, 15, 59)), ms(et(2026, 12, 22, 9, 34))
    rows = [{"option_type": "call", "strike": 100.0, "bid": 1.0, "ask": 1.1, "volume": 5,
             "bid_date": stale, "ask_date": stale},
            {"option_type": "call", "strike": 101.0, "bid": 0.8, "ask": 0.9, "volume": 5,
             "bid_date": fresh, "ask_date": stale},
            {"option_type": "put", "strike": 100.0, "bid": 1.0, "ask": 1.1, "volume": 5,
             "bid_date": fresh, "ask_date": fresh},
            {"option_type": "put", "strike": 99.0, "bid": 0.7, "ask": 0.8, "volume": 5}]
    snap = snap_from_chain("TSLA", now, 100.0, "2026-12-24", rows, fresh_after=cut)
    assert [x.strike for x in snap.calls] == []
    assert sorted(x.strike for x in snap.puts) == [99.0, 100.0]
    assert snap_from_chain("TSLA", now, 100.0, "2026-12-24", rows[:2], fresh_after=cut) is None


async def test_options_watch_reads_nothing_before_options_open():
    from app.path_a.listen.market import OptionsWatch

    class C:
        n = 0

        async def stock_quotes(self, syms):
            C.n += 1
            return {s: {"last": 100.0} for s in syms}

        async def option_expirations(self, sym):
            return ["2026-12-24"]

        async def options_chain(self, sym, exp, greeks=False):
            return [{"option_type": "call", "strike": 100.0, "bid": 1.0, "ask": 1.1,
                     "volume": 1}]
    now = {"t": et(2026, 12, 22, 9, 31)}
    w = OptionsWatch(C(), clock=lambda: now["t"])
    assert await w.snapshot("TSLA") is None and C.n == 0
    now["t"] = et(2026, 12, 22, 9, 33, 30)
    assert (await w.snapshot("TSLA")) is not None and C.n == 1


async def test_a_big_move_at_0931_is_stock_only_with_options_open_0933():
    """09:31: the stock is open, options are not yet → "closed", the stock_only rules."""
    clock = Clock(et(2026, 12, 22, 9, 31, 0))
    a, _ = make(FakeLLM(verdict()), tape=FakeTape({"TSLA": bars_flat(T0, 45)}),
                clock=clock)
    ok, why, data, contra, snap = await a._options_read(verdict(), clock(), None,
                                                        clock(), True)
    assert ok is None and "options open 09:33 ET" in why and snap is None
    clock.t = et(2026, 12, 22, 9, 33, 0)
    _, why2, *_ = await a._options_read(verdict(), clock(), None, clock(), True)
    assert "closed" not in why2
