"""Early-fire confirm gate + tiers, the options-first ear, ETFs on demand (owner, 2026-12-22).

All hermetic: fake clock / tape / options / LLM, no network.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from app.path_a.listen.analyst import AnalystDeps, TickerAnalyst
from app.path_a.listen.desk import parse_triage
from app.path_a.listen.etfs import ETFS, INDEX_SYMBOLS, etfs_for
from app.path_a.listen.listeners.options_flow import OptionsFlowListener, detect_flow
from app.path_a.listen.market import OptionsWatch, options_contradicts, pick_entry
from app.path_a.listen.models import RawItem, Targets
from app.path_a.listen.router import Router
from app.path_a.listen.settings import DEFAULTS, big_thresholds, parse
from tests.path_a.listen.fakes_analyst import (
    Clock, FakeLLM, FakeOptions, FakeStore, FakeTape, bar, bars_flat, et, news, snap, verdict)
from tests.path_a.listen.test_desk import FakeAnalyst, FakeLLM as DeskLLM, desk, post, svc, triage
from tests.path_a.listen.test_desk import ON

T0 = et(2026, 12, 22, 10, 0)
HEARD = T0 + timedelta(minutes=30, seconds=20)          # 10:30:20 ET


class TimedTape(FakeTape):
    """Bars appear only once the fake clock reaches their minute."""

    def __init__(self, clock, bars):
        super().__init__({"TSLA": bars})
        self.clock = clock

    def bars(self, ticker):
        now = self.clock()
        return [b for b in self._bars.get(ticker, []) if b.ts <= now]


def make(llm, *, tape=None, options=None, clock=None, settings=DEFAULTS, regular=True):
    clock = clock or Clock(HEARD)
    deps = AnalystDeps(settings=lambda: settings, llm=llm, tape=tape or FakeTape(),
                       options=options or FakeOptions(), store=FakeStore(), clock=clock,
                       sleep=clock.sleep, is_regular=lambda t: regular)
    return TickerAnalyst("tsla", "Tesla", deps), clock


async def run_one(a, item):
    a.start()
    a.submit(item)
    await a.drain()
    await a.stop()
    return a.items[-1]


def moved(pct: float, vol: int, *, direction="up", late_min: int = 0, base_vol: int = 1000):
    """30 flat minutes (vol ``base_vol``) then 3 bars ending ``pct`` % away, ``late_min``
    later."""
    bs = bars_flat(T0, 30 + late_min, vol=base_vol)
    k = 1 if direction == "up" else -1
    m0 = 30 + late_min
    return bs + [bar(T0 + timedelta(minutes=m0 + i), 100 + k * pct * f, vol)
                 for i, f in enumerate((0.3, 0.8, 1.0))]


def opts(*, call_mid=2.0, call_vol=100, put_mid=2.0, put_vol=100):
    o = FakeOptions()
    o.baselines["TSLA"] = [snap("TSLA", T0, 100, call_vol=100, put_vol=100)]
    o.next = [snap("TSLA", HEARD + timedelta(minutes=1), 100, call_mid=call_mid,
                   call_vol=call_vol, put_mid=put_mid, put_vol=put_vol)]
    return o


def item(headline="Tesla wins robotaxi contract"):
    return news(headline, HEARD, published=HEARD - timedelta(seconds=30))


# ------------------------------------------------------------- settings --

def test_settings_new_keys_and_big_thresholds():
    s, warn = parse({"enabled": True, "confirm_window_s": 9999, "flow_poll_s": 30,
                     "listeners": {"options_flow": False}, "big_move_pct": 1.5})
    assert s.confirm_window_s == 1800 and s.flow_poll_s == 60 and warn
    assert s.listeners["options_flow"] is False
    assert big_thresholds(s) == (2 * s.volume_surge_x, 1.5)
    assert big_thresholds(DEFAULTS) == (5.0, 0.8)
    assert DEFAULTS.listeners["options_flow"] is True and DEFAULTS.confirm_window_s == 300


# ------------------------------------------------------------- the gate --

async def test_early_fire_waits_for_the_move_then_fires_at_once():
    clock = Clock(HEARD)
    tape = TimedTape(clock, moved(1.0, 4000, late_min=2))     # move starts 10:32
    llm = FakeLLM(verdict(), verdict(tier="paid"))
    a, _ = make(llm, tape=tape, clock=clock, options=opts(call_mid=2.5, call_vol=600))
    f = await run_one(a, item())
    st = f.step("stock")
    assert st.ok and st.data["checks"] > 1
    assert 60 <= st.data["confirm_s"] <= 300                  # not a fixed wait
    assert f.outcome == "would_trade" and f.step("decision").data["tier"] == "strong"


async def test_window_runs_out_unconfirmed():
    clock = Clock(HEARD)
    a, _ = make(FakeLLM(verdict(), verdict()), tape=FakeTape({"TSLA": bars_flat(T0, 45)}),
                clock=clock, options=opts())
    f = await run_one(a, item())
    st = f.step("stock")
    assert st.ok is False and "window 300 s" in st.reason
    assert abs(sum(clock.slept) - (300 - 0)) < 31 and st.data["checks"] >= 10
    assert f.outcome == "unconfirmed" and "stock did not confirm" in f.step("decision").reason


async def test_big_stock_move_fires_stock_only_when_options_neutral():
    a, _ = make(FakeLLM(verdict(), verdict()),
                tape=FakeTape({"TSLA": moved(1.2, 150_000, base_vol=20_000)}),
                options=opts())                                # options unchanged → neutral
    f = await run_one(a, item())
    assert f.step("options").ok is None and f.step("options").reason.startswith("neutral")
    dec = f.step("decision").data
    assert f.outcome == "would_trade" and dec["tier"] == "stock_only"
    assert dec["symbol"].startswith("C") and "spread_pct" in dec   # options pick the entry


async def test_small_stock_move_needs_options_backing():
    a, _ = make(FakeLLM(verdict(), verdict()), tape=FakeTape({"TSLA": moved(0.5, 3000)}),
                options=opts())
    f = await run_one(a, item())
    assert f.step("stock").ok and f.step("stock").data["big"] is False
    assert f.outcome == "unconfirmed" and "too small" in f.step("decision").reason


async def test_options_contradicting_blocks_even_a_big_move():
    a, _ = make(FakeLLM(verdict(), verdict()), tape=FakeTape({"TSLA": moved(1.2, 6000)}),
                options=opts(put_mid=2.6, put_vol=900))        # puts surge on "up" news
    f = await run_one(a, item())
    o = f.step("options")
    assert o.ok is False and "contradict" in o.reason and "contradict" in o.data
    assert f.outcome == "unconfirmed" and "contradict" in f.step("decision").reason


async def test_premarket_big_move_fires_with_options_note():
    a, _ = make(FakeLLM(verdict(), verdict()),
                tape=FakeTape({"TSLA": moved(2.0, 150_000, base_vol=20_000)}), regular=False)
    f = await run_one(a, item())
    dec = f.step("decision").data
    assert f.outcome == "would_trade" and dec["tier"] == "stock_only"
    assert dec["entry_note"] == "options open 09:33 ET"


def test_contradicts_and_pick_entry_pure():
    base = snap("TSLA", T0, 100)
    now = snap("TSLA", T0 + timedelta(minutes=5), 100, put_mid=2.5, put_vol=700)
    assert options_contradicts(base, now, "up")[0] is True
    assert options_contradicts(base, now, "down")[0] is False
    assert options_contradicts(base, now, None) == (False, {})
    e = pick_entry(now, "down")
    assert e["symbol"].startswith("P") and e["expiration"] == "2026-12-24"
    assert pick_entry(None, "up") is None


# ------------------------------------------------- options items (reverse) --

def flow_item(direction="up"):
    return RawItem(platform="options", item_key="flow-TSLA-202612221030",
                   headline="TSLA unusual call buying: +3000 contracts (9.0× normal)",
                   heard_at=HEARD.astimezone(T0.tzinfo), published_at=HEARD,
                   symbols=("TSLA",), meta={"direction": direction})


async def test_flow_item_without_reason_fires_flow_lead_when_stock_breaks():
    clock = Clock(HEARD)
    tape = TimedTape(clock, moved(0.6, 3000, late_min=1))
    llm = FakeLLM(why=None)
    a, _ = make(llm, tape=tape, clock=clock, options=opts())
    f = await run_one(a, flow_item())
    v = f.step("verdict")
    assert llm.calls == ["why"] and v.ok is None and "options lead" in v.reason
    assert f.outcome == "would_trade" and f.step("decision").data["tier"] == "flow_lead"
    assert f.direction == "up" and f.verdict is None


async def test_flow_item_without_reason_and_no_break_unconfirmed():
    a, _ = make(FakeLLM(why=None), tape=FakeTape({"TSLA": bars_flat(T0, 45)}), options=opts())
    f = await run_one(a, flow_item())
    assert f.outcome == "unconfirmed"


async def test_flow_item_with_reason_runs_the_normal_gate():
    llm = FakeLLM(why=verdict(gist="Tesla wins contract (reported 10:29)"))
    a, _ = make(llm, tape=FakeTape({"TSLA": moved(1.0, 4000)}),
                options=opts(call_mid=2.5, call_vol=600))
    f = await run_one(a, flow_item())
    assert f.step("verdict").ok and f.step("decision").data["tier"] == "strong"
    assert a.story.lines and a.story.lines[0].platform == "options"


# --------------------------------------------------------- flow detector --

def _pair(call_vol_now, *, call_mid_now=2.0, put_vol_now=100, spot_now=100.0, gap_s=180):
    a = snap("TSLA", HEARD, 100, call_vol=100, put_vol=100)
    b = snap("TSLA", HEARD + timedelta(seconds=gap_s), spot_now, call_mid=call_mid_now,
             call_vol=call_vol_now, put_vol=put_vol_now)
    return a, b


HIST = {"calls": [200.0, 240.0, 220.0], "puts": [200.0, 200.0, 200.0]}


def test_detect_flow_rules():
    # +1,000 per strike × 4 strikes = 4,000 vs median 220 (floor 200) → 18×; mid +25 %
    a, b = _pair(1100, call_mid_now=2.5)
    hit, deltas = detect_flow(a, b, HIST, DEFAULTS)
    assert hit and hit["direction"] == "up" and hit["side"] == "calls" and hit["vol_x"] >= 5
    assert deltas["calls"] == 4000
    assert detect_flow(a, b, {"calls": [220.0], "puts": []}, DEFAULTS)[0] is None   # no history
    assert detect_flow(*_pair(1100, call_mid_now=2.1), HIST, DEFAULTS)[0] is None   # premium +5 %
    assert detect_flow(*_pair(1100, call_mid_now=2.5, spot_now=101.0), HIST,
                       DEFAULTS)[0] is None                                     # stock already up
    assert detect_flow(*_pair(1100, call_mid_now=2.5, put_vol_now=1100), HIST,
                       DEFAULTS)[0] is None                                     # both sides: vol event
    assert detect_flow(*_pair(200, call_mid_now=2.5), HIST, DEFAULTS)[0] is None    # +400: normal
    # a 60-s gap is scaled to the 180-s interval (3×)
    _, d = detect_flow(*_pair(200, call_mid_now=2.5, gap_s=60), HIST, DEFAULTS)
    assert d["calls"] == 1200


class FlowOptions:
    """OptionsWatch stand-in: scripted snapshots per ticker."""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.reads, self.remembered = [], []

    async def snapshot_shared(self, sym, max_age_s=60.0):
        self.reads.append(sym)
        q = self.script.get(sym) or []
        return q.pop(0) if q else None

    def remember(self, s):
        self.remembered.append(s)


async def test_an_options_outage_turns_the_flow_listener_down_and_a_budget_skip_does_not():
    """Review 2026-12-29: it set "up" each cycle whatever its reads did."""
    from app.path_a.listen.budget import BudgetSkipped
    from app.path_a.listen.listeners.base import READS_DOWN_AFTER_S
    clock, mono = Clock(HEARD), [0.0]
    box = {"raise": TimeoutError("x")}

    class Opt(FlowOptions):
        async def snapshot_shared(self, sym, max_age_s=60.0):
            if box["raise"] is not None:
                raise box["raise"]
            return None

    lst = OptionsFlowListener(Opt({}), clock=clock, sleep=clock.sleep,
                              monotonic=lambda: mono[0], is_regular=lambda t: True)
    lst.set_targets(Targets(symbols=frozenset({"TSLA"})))

    async def emit(it):
        pass
    await lst.check("TSLA", emit)
    lst._reads.mark(lst._health)
    assert lst.health()["state"] == "up"
    mono[0] = READS_DOWN_AFTER_S + 1
    await lst.check("TSLA", emit)
    lst._reads.mark(lst._health)
    assert lst.health()["state"] == "down" and "TimeoutError" in lst.health()["detail"]
    box["raise"] = BudgetSkipped("flow")
    await lst.check("TSLA", emit)
    lst._reads.mark(lst._health)
    assert lst.health()["state"] == "down"
    box["raise"] = None                                # a read that returns (even nothing new)
    await lst.check("TSLA", emit)
    lst._reads.mark(lst._health)
    assert lst.health()["state"] == "up"


async def test_listener_emits_once_with_cooldown_and_rotates():
    clock = Clock(HEARD)
    seq = [snap("TSLA", HEARD + timedelta(minutes=3 * i), 100, call_vol=100 + 50 * i)
           for i in range(4)]
    seq.append(snap("TSLA", HEARD + timedelta(minutes=12), 100, call_mid=2.6, call_vol=2000))
    seq.append(snap("TSLA", HEARD + timedelta(minutes=15), 100, call_mid=3.2, call_vol=5000))
    opt = FlowOptions({"TSLA": seq})
    lst = OptionsFlowListener(opt, clock=clock, sleep=clock.sleep, is_regular=lambda t: True)
    lst.set_targets(Targets(symbols=frozenset({"TSLA"})))
    got = []

    async def emit(it):
        got.append(it)
    for i in range(6):
        clock.t = HEARD + timedelta(minutes=3 * i)
        await lst.check("TSLA", emit)
    assert len(got) == 1                                      # second burst inside cooldown
    it = got[0]
    assert it.platform == "options" and it.item_key.startswith("flow-TSLA-")
    assert it.meta["direction"] == "up" and "unusual call buying" in it.headline
    assert len(opt.remembered) == 6                           # every read doubles as a baseline

    syms = frozenset(f"T{i:02d}" for i in range(25))
    lst2 = OptionsFlowListener(FlowOptions({}), clock=clock, sleep=clock.sleep,
                               is_regular=lambda t: True)
    lst2.set_targets(Targets(symbols=syms))
    await lst2.cycle(emit, 180)
    first = list(lst2._options.reads)
    for _ in range(2):
        await lst2.cycle(emit, 180)
    assert len(first) == 12 and len(lst2._options.reads) == 36   # flow_max_tickers 12
    assert set(lst2._options.reads) == syms                   # rotation covers all 25

    # with the service's focus set: only those tickers, a fixed small set (batch 4, LOW 4)
    lst3 = OptionsFlowListener(FlowOptions({}), clock=clock, sleep=clock.sleep,
                               is_regular=lambda t: True,
                               focus=lambda: ["T03", "ZZZZ", "T01", "T03"])
    lst3.set_targets(Targets(symbols=syms))
    await lst3.cycle(emit, 180)
    await lst3.cycle(emit, 180)
    assert lst3._options.reads == ["T03", "T01", "T03", "T01"]


async def test_listener_idles_outside_regular_hours():
    clock = Clock(HEARD)
    opt = FlowOptions({})
    lst = OptionsFlowListener(opt, clock=clock, is_regular=lambda t: False)
    lst.set_targets(Targets(symbols=frozenset({"TSLA"})))
    import asyncio

    async def stop_sleep(s):
        raise asyncio.CancelledError
    lst._sleep = stop_sleep
    with pytest.raises(asyncio.CancelledError):
        await lst.run(lambda it: None)
    assert opt.reads == [] and "09:33" in lst.health()["detail"]


class ChainClient:
    def __init__(self):
        self.calls = 0

    async def stock_quotes(self, syms):
        self.calls += 1
        return {syms[0]: {"last": 100.0}}

    async def option_expirations(self, sym):
        self.calls += 1
        return ["2026-12-24"]

    async def options_chain(self, sym, exp, greeks=False):
        self.calls += 1
        return [{"option_type": t, "strike": k, "bid": 1.9, "ask": 2.1, "volume": 10,
                 "symbol": f"{t[0]}{k}"} for t in ("call", "put") for k in (98, 99, 101, 102)]


async def test_options_watch_shares_a_recent_snapshot():
    mono = {"t": 0.0}
    c = ChainClient()
    w = OptionsWatch(c, clock=lambda: HEARD, monotonic=lambda: mono["t"])
    s1 = await w.snapshot_shared("TSLA")
    s2 = await w.snapshot_shared("tsla")
    assert s1 is s2 and c.calls == 3
    mono["t"] = 61.0
    s3 = await w.snapshot_shared("TSLA")
    assert s3 is not s1 and c.calls == 5          # expirations cached for the day (MED 3)


# ------------------------------------------------------------------ ETFs --

def test_changing_the_pace_never_changes_what_counts_as_unusual_flow():
    """Review 2026-12-29: the pace can be changed on the page in mid-session. The same
    trading must read the same at any pace, and a real burst must still be seen."""
    from dataclasses import replace
    from app.path_a.listen.listeners.options_flow import FLOW_REF_S
    assert FLOW_REF_S == DEFAULTS.flow_poll_s == 180.0            # nothing changes at the default
    slow = replace(DEFAULTS, flow_poll_s=1800.0)
    steady = {"calls": [300.0] * 6, "puts": [0.0] * 6}            # 300 contracts per 180 s all day
    # (_pair's volume is per strike, 4 strikes)
    # the same steady trading, now read once in 30 minutes: 3,000 contracts in 1,800 s
    hit, d = detect_flow(*_pair(850, call_mid_now=2.5, gap_s=1800), steady, slow)
    assert hit is None and d["calls"] == pytest.approx(300.0)     # still 300 per 180 s: not unusual
    # and the default pace reads it the same way
    assert detect_flow(*_pair(175, call_mid_now=2.5, gap_s=180), steady, DEFAULTS)[0] is None
    # a real burst (10× the day's rate) is seen at either pace
    assert detect_flow(*_pair(850, call_mid_now=2.5, gap_s=180), steady, DEFAULTS)[0]["vol_x"] == 10.0
    assert detect_flow(*_pair(7600, call_mid_now=2.5, gap_s=1800), steady, slow)[0]["vol_x"] == 10.0
    assert detect_flow(*_pair(850, call_mid_now=2.5, gap_s=180), steady, slow)[0]["vol_x"] == 10.0
    # the contracts floor is per 180 s too: a quiet name (120 per 180 s) never passes it
    quiet = {"calls": [0.0] * 6, "puts": [0.0] * 6}
    assert detect_flow(*_pair(400, call_mid_now=2.5, gap_s=1800), quiet, slow)[0] is None


def test_etfs_for_sector_and_market_map():
    got = etfs_for([{"name": "Semiconductors", "direction": "down"}], True, "down")
    assert got == [("SPY", "down", "market-wide"), ("QQQ", "down", "market-wide"),
                   ("SMH", "down", "sector: semiconductors")]
    assert etfs_for([{"name": "Biotech", "direction": "up"}], False, "none") == \
        [("XLV", "up", "sector: biotech")]
    assert etfs_for([{"name": "regional banks", "direction": "down"}], False, "none")[0][0] == "KRE"
    assert etfs_for([{"name": "chips", "direction": "none"}], True, "none") == []
    assert not (ETFS & INDEX_SYMBOLS)


def test_triage_allows_etfs_but_never_indexes():
    t = parse_triage({"relevant": True, "tickers": [{"ticker": "QQQ"}, {"ticker": "SPX"},
                                                    {"ticker": "VIX"}, {"ticker": "SMH"}]})
    assert [x.ticker for x in t.tickers] == ["QQQ", "SMH"]


async def test_desk_routes_sector_news_to_etfs_after_single_names():
    made = []

    async def ensure(t):
        made.append(t)
        return FakeAnalyst(t), "on demand"

    async def verify(syms):
        return set(syms)
    llm = DeskLLM(triage(market_wide=True, market_direction="down", materiality=0.9,
                         sectors=[{"name": "semiconductors", "direction": "down"}],
                         tickers=[{"ticker": "NVDA", "direction": "down", "confidence": 0.9}]))
    d, _ = desk(llm=llm, ensure=ensure, verify=verify)
    f = await d.process(post(author="realdonaldtrump"))
    recs = {r["ticker"]: r for r in f.steps[-1].data["tickers"]}
    assert made == ["NVDA", "SPY", "QQQ", "SMH"]
    assert recs["SMH"]["direction"] == "down" and recs["SMH"]["why"].startswith("sector")


async def test_desk_weak_post_adds_no_etfs():
    llm = DeskLLM(triage(market_wide=True, market_direction="down", materiality=0.5))
    d, _ = desk(llm=llm)
    f = await d.process(post())
    assert all(r["ticker"] not in ETFS for r in (f.steps[-1].data or {}).get("tickers", []))


async def test_service_on_demand_etf_ok_index_refused_watchlist_skips_etfs():
    sv, _, made, _ = svc(watch=("TSLA", "QQQ", "SPX"))
    await sv.step()
    assert sorted(sv.tickers) == ["TSLA"]                     # watchlist: no index tickers
    a, why = await sv.ensure_analyst("SMH")
    assert a is made["SMH"] and why == "on demand"
    assert (await sv.ensure_analyst("QQQ"))[0] is not None
    assert await sv.ensure_analyst("SPX") == (None, "not a listenable symbol")
    await sv.shutdown()


def test_router_never_alias_routes_an_etf():
    r = Router(Targets(symbols=frozenset({"XLK", "NVDA"}),
                       aliases={"XLK": ["Technology Select Sector"], "NVDA": ["Nvidia"]}))
    wire = RawItem(platform="wire", item_key="w1", heard_at=HEARD,
                   headline="Technology Select Sector fund sees outflows as Nvidia slips")
    assert r.route(wire) == ["NVDA"]
    tagged = RawItem(platform="benzinga", item_key="b1", heard_at=HEARD, headline="x",
                     symbols=("XLK",))
    assert r.route(tagged) == ["XLK"]
