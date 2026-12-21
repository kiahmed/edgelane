"""Path A loop — orchestration units with every dependency faked (spec §4, §5A, §5C,
§11, C2/C4; reviewer rules 5–6). No network, no background tasks unless a test
starts them. The end-to-end run lives in test_loop_e2e.py."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional

import pytest

from app.path_a import loop as loop_mod
from app.path_a.contracts import (
    Breakout, Decision, EventType, Explanation, NewsItem, Source, TapeFeatures,
)
from app.path_a.loop import (
    DaySession, Deps, PathALoop, TradingCalendar, Trigger, in_tradier_quiet,
    session_from_calendar,
)
from app.path_a.research import CostLedger, FakeBackend, PageTime, Researcher
from app.path_a.settings import FAIL_CLOSED, LoadResult, PathASettings, parse_settings

ET = loop_mod.ET
UTC = timezone.utc
DAY = date(2026, 12, 21)                     # a Monday


def et(h: int, m: int = 0, s: int = 0, day: date = DAY) -> datetime:
    return datetime.combine(day, time(h, m, s), tzinfo=ET)


# ===================================================================== fakes

class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeCalendarClient:
    """Tradier's calendar shape. 12-24 half day (13:00), 12-25 holiday."""
    def __init__(self, fail: bool = False, half: Optional[set] = None,
                 holidays: Optional[set] = None):
        self.fail = fail
        self.calls: list[tuple[int, int]] = []
        self.half = half if half is not None else {date(2026, 12, 24)}
        self.holidays = holidays if holidays is not None else {date(2026, 12, 25)}

    async def market_calendar(self, month: int, year: int) -> dict:
        self.calls.append((month, year))
        if self.fail:
            raise RuntimeError("calendar down")
        import calendar as _cal
        days = []
        for d in range(1, _cal.monthrange(year, month)[1] + 1):
            dt = date(year, month, d)
            if dt.weekday() >= 5 or dt in self.holidays:
                days.append({"date": dt.isoformat(), "status": "closed"})
            else:
                end = "13:00" if dt in self.half else "16:00"
                days.append({"date": dt.isoformat(), "status": "open",
                             "premarket": {"start": "07:00", "end": "09:24"},
                             "open": {"start": "09:30", "end": end}})
        return {"calendar": {"month": month, "year": year, "days": {"day": days}}}


class FakeResearcher:
    """Scripted explain; real CostLedger so cost status works."""
    def __init__(self, make=None, delay: float = 0.0):
        self.ledger = CostLedger()
        self.calls: list[dict] = []
        self.max_concurrent = 3
        self.asked: list[dict] = []
        self.make = make
        self.delay = delay
        self.in_flight = 0
        self.max_in_flight = 0
        self.gate: Optional[asyncio.Event] = None

    async def explain(self, ticker, move_desc, window_start, backend="gemini", *, now=None,
                      prompt_version="x", priority="normal", feed=None, aliases=()):
        self.asked.append({"ticker": ticker, "move_desc": move_desc, "window_start": window_start,
                           "backend": backend, "now": now, "priority": priority, "feed": feed})
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.gate is not None:
                await self.gate.wait()
            if self.delay:
                await asyncio.sleep(self.delay)
            self.calls.append({"ticker": ticker, "cost_usd": 0.01, "backend": backend})
            if self.make:
                return self.make(ticker, now)
            return nothing_found(ticker, now)
        finally:
            self.in_flight -= 1


def nothing_found(ticker, now) -> Explanation:
    return Explanation(ticker=ticker, asked_at=now, event_type=EventType.NONE,
                       cause="no new catalyst", direction="none", novelty=0.0,
                       credibility=0.0, sources=[], prompt_version="x", backend="fake",
                       latency_s=0.1, nothing_found=True)


def verified_up(ticker, now, et_=EventType.REGULATORY) -> Explanation:
    src = Source(url="https://news.test/a", publisher="Wire",
                 published_at=now - timedelta(minutes=5), quote="approved", verified=True,
                 origin="page")
    return Explanation(ticker=ticker, asked_at=now, event_type=et_, cause="FDA approves drug",
                       direction="up", novelty=0.9, credibility=0.85, sources=[src],
                       prompt_version="x", backend="fake", latency_s=0.2)


def features(ret=4.0, sess=4.0, ts=None) -> TapeFeatures:
    return TapeFeatures(ts=ts or et(10), ret_pct=ret, move_z=6.0, rel_volume=4.0,
                        rel_volume_premove=4.0, buy_sell_imbalance=0.5 if ret > 0 else -0.5,
                        cum_delta=5000.0 if ret > 0 else -5000.0, large_print_share=0.2,
                        vwap_distance_pct=1.5 if ret > 0 else -1.5, session_ret_pct=sess)


def breakout(ticker="XYZ", ts=None, ret=4.0, session="regular") -> Breakout:
    ts = ts or et(10)
    return Breakout(ticker=ticker, ts=ts, move_start=ts - timedelta(minutes=6),
                    direction="up" if ret > 0 else "down", features=features(ret, ret, ts),
                    session=session)


class FakeStream:
    def __init__(self, fail_start: bool = False):
        self.fail_start = fail_start
        self.started = 0
        self.stopped = 0
        self.symbols: list[str] = []
        self.h: dict = {"connected": True, "last_msg_at": None, "fault": None, "fatal": False}

    def set_symbols(self, syms):
        self.symbols = list(syms)

    async def start(self):
        if self.fail_start:
            raise RuntimeError("StreamFatal: no dedicated token")
        self.started += 1

    async def stop(self):
        self.stopped += 1

    def health(self):
        return dict(self.h)


class FakeTape:
    def __init__(self):
        self.view: dict[str, Breakout] = {}
        self.prices: dict[str, float] = {}
        self.bar_rows: dict[str, list] = {}
        self.ticks: list[datetime] = []
        self.to_fire: list[Breakout] = []

    def latest_breakout_view(self, ticker, now):
        return self.view.get(ticker)

    def last_price(self, ticker):
        return self.prices.get(ticker)

    def bars(self, ticker, start, end):
        return [b for b in self.bar_rows.get(ticker, []) if start <= b.ts + timedelta(minutes=1)
                and b.ts <= end]

    def tick(self, now):
        self.ticks.append(now)
        out, self.to_fire = self.to_fire, []
        return out


class FakeStore:
    def __init__(self, spend: Optional[float] = 0.0, pending: Optional[list] = None):
        self.signals: list[dict] = []
        self.runs: list[dict] = []
        self.llm: list[dict] = []
        self.grades: list[dict] = []
        self.trades: dict[str, dict] = {}
        self.accounts: dict[str, dict] = {}
        self.marked: list[tuple] = []
        self.spend = spend
        self.pending = pending or []
        self.since: list[datetime] = []

    async def save_signal(self, row):
        json.dumps(row)                      # the row must be JSON-safe
        self.signals.append(row)
        return True

    async def save_run(self, row):
        json.dumps(row)
        self.runs.append(row)
        return True

    async def save_llm_call(self, row):
        self.llm.append(row)
        return True

    async def llm_spend_since(self, ts):
        self.since.append(ts)
        return self.spend

    async def pending_events(self, since):
        return list(self.pending)

    async def mark_event_evaluated(self, source, event_id):
        self.marked.append((source, event_id))
        return True

    # paper store
    async def upsert_paper_trade(self, row):
        self.trades[row["trade_id"]] = row
        return True

    async def upsert_paper_account(self, row):
        self.accounts[row["account_key"]] = row
        return True

    async def load_paper_account(self, key):
        return None

    async def load_open_paper_trades(self, key):
        return []

    async def insert_grades(self, rows):
        self.grades.extend(rows)
        return True


class FakeMarket:
    def __init__(self, spot=100.0, chain=None):
        self.spot = spot
        self.rows = chain if chain is not None else []
        self.quotes: dict[str, tuple] = {}
        self.calls: list[tuple[str, datetime]] = []
        self.clock: Optional[Clock] = None

    async def chain(self, ticker):
        self.calls.append(("chain", self.clock() if self.clock else None))
        return (self.spot, list(self.rows))

    async def option_quotes(self, symbols):
        self.calls.append(("quotes", self.clock() if self.clock else None))
        return {s: self.quotes[s] for s in symbols if s in self.quotes}


class Leg:
    def __init__(self, symbol):
        self.symbol = symbol


class ScriptedTrade:
    def __init__(self, trade_id, ticker, net_usd=None):
        self.trade_id = trade_id
        self.ticker = ticker
        self.legs = [Leg(f"{ticker}C100")]
        self.status = "open"
        self.net_usd = net_usd
        self.realised_usd = net_usd
        self.closed_at = None
        self.direction = "up"


class ScriptedPaper:
    """PaperAccount's surface, with outcomes set by the test."""
    def __init__(self):
        self.trades: list[ScriptedTrade] = []
        self.opened: list[dict] = []
        self.last_reject = None
        self.reject_next = 0
        self.outcomes: list[float] = []

    def open_trades(self):
        return [t for t in self.trades if t.status == "open"]

    def trades_today(self, ticker, day):
        return sum(1 for t in self.trades if t.ticker == ticker)

    def pnl_today(self, day):
        return 0.0

    async def open(self, idea, decision, *, bid, ask, ts, plan, session_close, tca=None,
                   shadow=True, event_type=None):
        if self.reject_next:
            self.reject_next -= 1
            self.last_reject = "spread blown out"
            return None
        t = ScriptedTrade(f"T{len(self.trades) + 1}", idea.ticker)
        self.trades.append(t)
        self.opened.append({"ts": ts, "shadow": shadow, "bid": bid, "ask": ask,
                            "session_close": session_close, "tca": tca, "plan": plan,
                            "event_type": event_type})
        return t

    async def on_premium(self, trade_id, *, ts, bid, ask, keep_runner, fading=False):
        t = next(x for x in self.trades if x.trade_id == trade_id)
        if self.outcomes:
            t.status, t.net_usd, t.closed_at = "closed", self.outcomes.pop(0), ts
        return t

    async def close_all(self, ts, reason="hard_exit", marks=None):
        out = []
        for t in self.open_trades():
            t.status, t.net_usd, t.closed_at = "closed", 1.0, ts
            out.append(t)
        return out


class Idea:
    def __init__(self, ticker, skip=None):
        self.ticker = ticker
        self.legs = [Leg(f"{ticker}C100")]
        self.bid, self.ask, self.ask_size, self.contracts = 1.95, 2.0, 50, 1
        self.max_spread_pct = 0.10
        self.mid = 1.975
        self.skip_reason = skip

    def to_dict(self):
        return {"ticker": self.ticker, "ask": self.ask, "contracts": self.contracts,
                "skip_reason": self.skip_reason}


def fake_pick_play(decision, chain, spot, **kw):
    return Idea(decision.ticker)


def fake_net_quote(legs, quotes):
    q = [quotes.get(lg.symbol) for lg in legs]
    return None if any(x is None for x in q) else q[0]


SETTINGS = dict(enabled=True, shadow=True, paper_enabled=False, tickers=["XYZ", "ABC"],
                research_backend="fake")


def make_loop(*, clock: Clock, settings: Optional[dict] = None, may_act=lambda: True,
              researcher=None, **deps) -> PathALoop:
    s, warn = parse_settings({**SETTINGS, **(settings or {})})
    assert not warn, warn

    async def loader():
        return LoadResult(s, [], "db")
    d = Deps(may_act=may_act, researcher=researcher or FakeResearcher(),
             calendar=deps.pop("calendar", TradingCalendar(FakeCalendarClient())),
             settings_loader=deps.pop("settings_loader", loader), clock=clock, **deps)
    return PathALoop(d, s)


async def started(lp: PathALoop) -> PathALoop:
    await lp.start(None, background=False)
    await lp.tick(force=True)
    return lp


# ============================================================ calendar (§4)

async def test_normal_day_phases():
    cal = TradingCalendar(FakeCalendarClient())
    s = PathASettings()
    sess = await cal.session(DAY, s)
    assert sess.trading and not sess.half_day and sess.source == "calendar"
    assert sess.phase(et(3, 59)) == "closed"
    assert sess.phase(et(4, 0)) == "premarket"
    assert sess.phase(et(9, 29, 59)) == "premarket"
    assert sess.phase(et(9, 30)) == "regular"
    assert sess.phase(et(15, 59)) == "regular"
    assert sess.phase(et(16, 0)) == "grading"
    assert sess.phase(et(16, 29)) == "grading"
    assert sess.phase(et(16, 30)) == "after"
    assert sess.flatten_at(5) == et(15, 55)


async def test_holiday_is_off_and_weekend_never_calls_tradier():
    client = FakeCalendarClient()
    cal = TradingCalendar(client)
    xmas = await cal.session(date(2026, 12, 25), PathASettings())
    assert not xmas.trading and xmas.phase(et(10, day=date(2026, 12, 25))) == "closed"
    sat = await cal.session(date(2026, 12, 26), PathASettings())
    assert not sat.trading and sat.source == "weekend"
    assert client.calls == [(12, 2026)]        # one read for the holiday, none for Saturday


async def test_half_day_closes_early():
    sess = await TradingCalendar(FakeCalendarClient()).session(date(2026, 12, 24), PathASettings())
    d = date(2026, 12, 24)
    assert sess.half_day and sess.close == et(13, 0, day=d)
    assert sess.flatten_at(5) == et(12, 55, day=d)
    assert sess.phase(et(12, 59, day=d)) == "regular"
    assert sess.phase(et(13, 10, day=d)) == "grading"
    assert sess.phase(et(14, 0, day=d)) == "after"


@pytest.mark.parametrize("day,open_utc,pre_utc", [
    (date(2026, 3, 6), 14, 9),        # Friday before the spring change: EST (UTC−5)
    (date(2026, 3, 9), 13, 8),        # Monday after: EDT (UTC−4)
    (date(2026, 10, 30), 13, 8),      # Friday before the fall change: EDT
    (date(2026, 11, 2), 14, 9),       # Monday after: EST
])
async def test_dst_edges(day, open_utc, pre_utc):
    sess = await TradingCalendar(FakeCalendarClient()).session(day, PathASettings())
    assert sess.open.astimezone(UTC).hour == open_utc and sess.open.astimezone(UTC).minute == 30
    assert sess.premarket_start.astimezone(UTC).hour == pre_utc
    # 09:29 ET in UTC is still pre-market, 09:30 ET regular — on both sides of the change
    assert sess.phase(sess.open - timedelta(seconds=1)) == "premarket"
    assert sess.phase(sess.open) == "regular"


async def test_calendar_failure_falls_back_and_retries_later():
    client = FakeCalendarClient(fail=True)
    mono = [0.0]
    cal = TradingCalendar(client, retry_s=600, monotonic=lambda: mono[0])
    sess = await cal.session(DAY, PathASettings())
    assert sess.trading and sess.source == "fallback" and sess.close == et(16)
    await cal.session(DAY, PathASettings())
    assert len(client.calls) == 1               # no hammering inside the retry window
    client.fail = False
    mono[0] = 601.0
    sess = await cal.session(DAY, PathASettings())
    assert sess.source == "calendar" and len(client.calls) == 2


def test_session_from_calendar_missing_day():
    assert session_from_calendar({"calendar": {"days": {"day": []}}}, DAY, time(4)) is None


def test_tradier_quiet_window():
    s = PathASettings()
    assert not in_tradier_quiet(et(6, 59), s)
    assert in_tradier_quiet(et(7, 0), s) and in_tradier_quiet(et(9, 29), s)
    assert not in_tradier_quiet(et(9, 30), s)


# ============================================================ gates

async def test_kill_switch_off_does_nothing():
    clock = Clock(et(10))
    stream, store = FakeStream(), FakeStore()
    lp = await started(make_loop(clock=clock, settings={"enabled": False}, stream=stream,
                                 store=store))
    assert await lp.gate(clock()) == "disabled"
    assert lp.submit_event("XYZ", _news(), "src:1") is False
    lp.on_breakout(breakout())
    assert lp._queue.qsize() == 0
    assert await lp.process(Trigger("XYZ", "breakout", clock(), breakout())) is None
    assert stream.started == 0 and store.signals == []


async def test_failed_settings_read_turns_a_running_loop_off():
    clock = Clock(et(10))
    good, _ = parse_settings(SETTINGS)
    results = [LoadResult(good, [], "db"), LoadResult(FAIL_CLOSED, ["read failed"], "error")]

    async def loader():
        return results.pop(0)
    lp = make_loop(clock=clock, settings_loader=loader)
    await lp.start(None, background=False)
    assert lp.s.enabled
    await lp.tick(force=True)                   # second read fails → closed
    assert not lp.s.enabled and lp.settings_source == "error"
    assert await lp.gate(clock()) == "disabled"


async def test_loader_crash_fails_closed():
    async def loader():
        raise RuntimeError("x")
    lp = make_loop(clock=Clock(et(10)), settings_loader=loader)
    await lp.refresh_settings()
    assert lp.s == FAIL_CLOSED and lp.settings_source == "error"


async def test_no_lease_no_action_and_stream_stopped():
    clock = Clock(et(10))
    lease = {"ok": True}
    stream, store = FakeStream(), FakeStore()
    lp = await started(make_loop(clock=clock, may_act=lambda: lease["ok"], stream=stream,
                                 store=store))
    assert stream.started == 1 and lp.stream_state["running"]
    lease["ok"] = False                          # lease lost mid-run
    assert await lp.gate(clock()) == "no_lease"
    assert lp.submit_event("XYZ", _news(), "s:1") is False
    out = await lp.tick(force=True)
    assert out["skipped"] == "no_lease" and stream.stopped == 1
    assert await lp.process(Trigger("XYZ", "breakout", clock(), breakout())) is None
    assert store.signals == []


async def test_may_act_raising_counts_as_no_lease():
    def boom():
        raise RuntimeError("lease state unknown")
    lp = make_loop(clock=Clock(et(10)), may_act=boom)
    assert await lp.gate(et(10)) == "no_lease"


@pytest.mark.parametrize("now,phase", [(et(3, 0), "session_closed"), (et(17), "session_after"),
                                       (et(16, 10), "session_grading")])
async def test_nothing_runs_off_hours(now, phase):
    clock = Clock(now)
    lp = await started(make_loop(clock=clock))
    assert await lp.gate(now) == phase
    assert lp.submit_event("XYZ", _news(), "s:1") is False


async def test_holiday_and_weekend_gate_closed():
    for d in (date(2026, 12, 25), date(2026, 12, 26)):
        clock = Clock(et(10, day=d))
        lp = await started(make_loop(clock=clock))
        assert await lp.gate(clock()) == "session_closed"


# ============================================================ pipeline

def _news(ticker="XYZ", minutes_ago=2, now=None) -> NewsItem:
    now = now or et(10)
    return NewsItem(ticker=ticker, event_type=EventType.REGULATORY, headline="FDA approves XYZ drug",
                    published_at=now - timedelta(minutes=minutes_ago), direction="up",
                    relevance=1.0, novelty=1.0, credibility=0.6,
                    sources=[Source("https://w.test/1", "listener", now - timedelta(minutes=2),
                                    "FDA approves")], origin="webhook")


async def test_breakout_go_in_shadow_logs_would_be_play_without_paper():
    clock = Clock(et(10, 0, 30))
    r = FakeResearcher(make=verified_up)
    store, market = FakeStore(), FakeMarket()
    lp = await started(make_loop(clock=clock, researcher=r, store=store, market=market,
                                 pick_play=fake_pick_play, net_quote=fake_net_quote,
                                 paper=ScriptedPaper()))
    lp.on_breakout(breakout(ts=et(10)))
    await lp.drain()
    assert r.asked[0]["priority"] == "breaking"
    assert r.asked[0]["window_start"] == et(10) - timedelta(minutes=6 + 60)
    assert r.asked[0]["move_desc"].startswith("XYZ moved +4.0 % in 6 minutes at 10:00 ET")
    assert "+4.0 % vs the prior close" in r.asked[0]["move_desc"]
    sig = store.signals[0]
    assert sig["state"] == "go" and sig["shadow"] is True
    assert sig["detail"]["action"] == "shadow: would trade (paper off)"
    assert sig["detail"]["play"]["ask"] == 2.0
    assert lp.counters["shadow_ideas"] == 1 and lp.d.paper.opened == []
    assert store.llm and store.llm[0]["ticker"] == "XYZ"
    assert lp.tickers["XYZ"].state == "go"


@pytest.mark.parametrize("shadow", [True, False])
async def test_paper_enabled_opens_a_paper_trade_labelled_by_shadow(shadow):
    clock = Clock(et(10, 0, 30))
    paper = ScriptedPaper()
    store = FakeStore()
    lp = await started(make_loop(
        clock=clock, settings={"paper_enabled": True, "shadow": shadow},
        researcher=FakeResearcher(make=verified_up), store=store, market=FakeMarket(),
        pick_play=fake_pick_play, net_quote=fake_net_quote, paper=paper))
    lp.on_breakout(breakout(ts=et(10)))
    await lp.drain()
    assert len(paper.opened) == 1 and paper.opened[0]["shadow"] is shadow
    assert paper.opened[0]["session_close"] == et(16)
    tca = paper.opened[0]["tca"]
    assert tca["detected_at"] == et(10).isoformat() and tca["news_at"]
    assert store.signals[0]["shadow"] is shadow
    assert store.signals[0]["detail"]["action"].startswith("paper opened")
    assert sorted(t.kind for t in lp.tracked) == ["signal", "trade"]


async def test_entry_pending_then_filled_on_a_later_quote():
    clock = Clock(et(10, 0, 30))
    paper = ScriptedPaper()
    paper.reject_next = 1
    market = FakeMarket()
    lp = await started(make_loop(
        clock=clock, settings={"paper_enabled": True}, researcher=FakeResearcher(make=verified_up),
        store=FakeStore(), market=market, pick_play=fake_pick_play, net_quote=fake_net_quote,
        paper=paper))
    lp.on_breakout(breakout(ts=et(10)))
    await lp.drain()
    assert "XYZ" in lp.pending_entries and paper.opened == []
    market.quotes["XYZC100"] = (2.0, 2.05)
    clock.now = et(10, 1)
    await lp.paper_tick(clock())
    assert len(paper.opened) == 1 and "XYZ" not in lp.pending_entries
    assert paper.opened[0]["bid"] == 2.0


async def test_pending_entry_expires():
    clock = Clock(et(10, 0, 30))
    paper = ScriptedPaper()
    paper.reject_next = 5
    lp = await started(make_loop(
        clock=clock, settings={"paper_enabled": True, "entry_retry_s": 60},
        researcher=FakeResearcher(make=verified_up), store=FakeStore(), market=FakeMarket(),
        pick_play=fake_pick_play, net_quote=fake_net_quote, paper=paper))
    lp.on_breakout(breakout(ts=et(10)))
    await lp.drain()
    lp.d.market.quotes["XYZC100"] = (2.0, 2.05)
    clock.now = et(10, 5)
    await lp.paper_tick(clock())
    assert lp.pending_entries == {} and paper.opened == []


async def test_no_news_move_is_not_chased():
    clock = Clock(et(10, 0, 30))
    store = FakeStore()
    paper = ScriptedPaper()
    lp = await started(make_loop(clock=clock, settings={"paper_enabled": True}, store=store,
                                 market=FakeMarket(), pick_play=fake_pick_play,
                                 net_quote=fake_net_quote, paper=paper))
    lp.on_breakout(breakout(ts=et(10)))
    await lp.drain()
    assert store.signals[0]["state"] != "go" and paper.opened == []
    assert any("no chase" in r for r in store.signals[0]["reasons"])


async def test_cost_cap_refusal_degrades_to_no_trade():
    """Real Researcher + ledger: cap 0 → the breaking call is refused, the decision
    runs on the tape alone (no news → no chase), nothing opens."""
    clock = Clock(et(10, 0, 30))
    be = FakeBackend(payload={"nothing_found": True})
    r = Researcher({"fake": be}, fetch=None, clock=clock)
    store, paper = FakeStore(), ScriptedPaper()
    lp = await started(make_loop(clock=clock, settings={"daily_cost_cap_usd": 0, "paper_enabled": True},
                                 researcher=r, store=store, market=FakeMarket(),
                                 pick_play=fake_pick_play, net_quote=fake_net_quote, paper=paper))
    assert r.ledger.policy.daily_cap_usd == 0.0
    lp.on_breakout(breakout(ts=et(10)))
    await lp.drain()
    assert be.calls == 0
    assert lp.counters["cost_cap_refusals"] == 1
    sig = store.signals[0]
    assert sig["detail"]["explain"]["error"] == "cost_cap" and sig["state"] != "go"
    assert paper.opened == []


async def test_settings_set_the_researchers_cost_policy_and_concurrency():
    r = Researcher({}, fetch=None)
    make_loop(clock=Clock(et(10)), researcher=r,
              settings={"daily_cost_cap_usd": 7, "cost_low_frac": 0.5, "concurrency_llm": 2})
    assert r.ledger.policy.daily_cap_usd == 7.0 and r.ledger.policy.low_frac == 0.5
    assert r.max_concurrent == 2


async def test_cost_ledger_is_seeded_from_the_store_at_day_start():
    clock = Clock(et(10))
    r = Researcher({}, fetch=None, clock=clock)
    store = FakeStore(spend=9.5)
    lp = make_loop(clock=clock, researcher=r, store=store)
    await started(lp)
    assert r.ledger.spent(clock()) == pytest.approx(9.5)
    assert store.since == [et(4)]
    assert not r.ledger.allows("normal", clock())          # ≥ 90 % of $10
    assert r.ledger.allows("breaking", clock(), 0.4)        # the last slice is breaking news


async def test_explain_timeout_is_research_unavailable():
    clock = Clock(et(10, 0, 30))
    r = FakeResearcher(make=verified_up, delay=1.0)
    store = FakeStore()
    lp = await started(make_loop(clock=clock, researcher=r, store=store))
    lp.s = replace(lp.s, explain_timeout_s=0.05)
    lp.on_breakout(breakout(ts=et(10)))
    await lp.drain()
    assert store.signals[0]["detail"]["explain"]["error"] == "timeout"
    assert store.signals[0]["state"] != "go"


async def test_premarket_go_makes_no_tradier_call_c4():
    clock = Clock(et(7, 45))
    market = FakeMarket()
    market.clock = clock
    store = FakeStore()
    lp = await started(make_loop(clock=clock, settings={"paper_enabled": True},
                                 researcher=FakeResearcher(make=verified_up), store=store,
                                 market=market, pick_play=fake_pick_play,
                                 net_quote=fake_net_quote, paper=ScriptedPaper()))
    lp.on_breakout(breakout(ts=et(7, 44), session="premarket"))
    await lp.drain()
    assert store.signals[0]["state"] == "go"
    assert store.signals[0]["detail"]["action"].startswith("premarket go")
    await lp.paper_tick(clock())
    assert market.calls == []


async def test_webhook_event_triggers_a_run_and_feeds_news():
    clock = Clock(et(10))
    r = FakeResearcher(make=verified_up)
    tape = FakeTape()
    tape.view["XYZ"] = breakout(ts=et(9, 58))
    store = FakeStore()
    lp = await started(make_loop(clock=clock, researcher=r, tape=tape, store=store))
    item = _news()
    assert lp.submit_event("xyz", item, "reflex:42") is True
    await lp.drain()
    assert r.asked[0]["feed"] == [item]          # code-dated headline → research cross-check
    assert "FDA" not in r.asked[0]["move_desc"]  # webhook text never enters the prompt
    sig = store.signals[0]
    assert sig["detail"]["trigger"] == "event" and sig["detail"]["event_key"] == "reflex:42"
    assert sig["detail"]["breakout"]["from_detector"] is False


async def test_unwatched_ticker_event_is_deferred():
    lp = await started(make_loop(clock=Clock(et(10))))
    assert lp.submit_event("ZZZ", _news("ZZZ"), "s:1") is False


async def test_debounce_and_breakout_upgrade():
    clock = Clock(et(10))
    r = FakeResearcher()
    lp = await started(make_loop(clock=clock, researcher=r, store=FakeStore()))
    assert lp.submit_event("XYZ", _news(), "s:1")
    await lp.drain()
    clock.now = et(10, 0, 20)
    assert lp.submit_event("XYZ", _news(), "s:2")   # queued, then debounced
    await lp.drain()
    assert len(r.asked) == 1 and lp.counters["dropped_debounce"] == 1
    lp.on_breakout(breakout(ts=et(10, 0, 30)))       # the tape is new evidence → runs
    await lp.drain()
    assert len(r.asked) == 2
    lp.on_breakout(breakout(ts=et(10, 0, 50)))       # a second break within 60 s → debounced
    await lp.drain()
    assert len(r.asked) == 2
    clock.now = et(10, 2)
    lp.on_breakout(breakout(ts=et(10, 2)))
    await lp.drain()
    assert len(r.asked) == 3


async def test_duplicate_breakouts_are_deduped():
    clock = Clock(et(10))
    r = FakeResearcher()
    tape = FakeTape()
    lp = await started(make_loop(clock=clock, researcher=r, tape=tape, store=FakeStore()))
    b = breakout(ts=et(10))
    lp.on_breakout(b)
    tape.to_fire = [b]                               # the same fire, also returned by tick()
    await lp.tick(force=True)
    await lp.drain()
    assert len(r.asked) == 1


async def test_in_flight_runs_coalesce_to_one_pending():
    clock = Clock(et(10))
    r = FakeResearcher()
    r.gate = asyncio.Event()
    lp = await started(make_loop(clock=clock, researcher=r, store=FakeStore(),
                                 settings={"debounce_s": 0}))
    t = await lp.dispatch(Trigger("XYZ", "event", clock(), item=_news()))
    await asyncio.sleep(0)
    for k in range(3):
        await lp.dispatch(Trigger("XYZ", "event", clock(), item=_news()))
    assert lp.counters["coalesced"] == 3 and lp.tickers["XYZ"].pending is not None
    r.gate.set()
    await t
    await lp.drain()
    assert len(r.asked) == 2                        # the first + one coalesced follow-up
    assert len(lp.tickers["XYZ"].news) == 4


async def test_concurrency_limits():
    clock = Clock(et(10))
    r = FakeResearcher(delay=0.02)
    tickers = ["AAA", "BBB", "CCC", "DDD", "EEE"]
    lp = await started(make_loop(clock=clock, researcher=r, store=FakeStore(),
                                 settings={"tickers": tickers, "concurrency_tickers": 3,
                                           "concurrency_llm": 2}))
    for t in tickers:
        lp.on_breakout(breakout(ticker=t, ts=et(10)))
    await lp.drain()
    assert len(r.asked) == 5 and r.max_in_flight == 2


async def test_ticker_limit_bounds_runs():
    clock = Clock(et(10))
    r = FakeResearcher(delay=0.02)
    tickers = ["AAA", "BBB", "CCC", "DDD"]
    lp = await started(make_loop(clock=clock, researcher=r, store=FakeStore(),
                                 settings={"tickers": tickers, "concurrency_tickers": 1,
                                           "concurrency_llm": 5}))
    for t in tickers:
        lp.on_breakout(breakout(ticker=t, ts=et(10)))
    await lp.drain()
    assert r.max_in_flight == 1


# ============================================================ auto-off (§5C)

async def test_consecutive_losses_trip_auto_off_until_the_next_day():
    clock = Clock(et(10, 0, 30))
    paper = ScriptedPaper()
    market = FakeMarket()
    market.quotes = {f"{t}C100": (1.0, 1.1) for t in ("XYZ", "ABC")}
    lp = await started(make_loop(clock=clock, settings={"paper_enabled": True,
                                                        "auto_off_losses": 2},
                                 researcher=FakeResearcher(make=verified_up), store=FakeStore(),
                                 market=market, pick_play=fake_pick_play,
                                 net_quote=fake_net_quote, paper=paper))
    paper.outcomes = [-50.0, 10.0, -40.0, -30.0]
    for i, t in enumerate(["XYZ", "ABC"]):
        lp.on_breakout(breakout(ticker=t, ts=et(10, i)))
    await lp.drain()
    await lp.paper_tick(clock())                     # -50 (XYZ), +10 (ABC) → streak 0
    assert lp.consecutive_losses == 0 and lp.auto_off is None
    clock.now = et(10, 30)
    lp.on_breakout(breakout(ticker="XYZ", ts=et(10, 30)))
    await lp.drain()
    lp.on_breakout(breakout(ticker="ABC", ts=et(10, 31)))
    await lp.drain()
    await lp.paper_tick(clock())                     # -40, -30 → 2 in a row
    assert lp.auto_off and "2 consecutive" in lp.auto_off["reason"]
    assert (await lp.gate(clock())).startswith("auto_off")
    assert lp.submit_event("XYZ", _news(now=clock()), "s:1") is False
    clock.now = et(4, 1, day=DAY + timedelta(days=1))  # next trading day's pre-market
    await lp.tick(force=True)
    assert lp.auto_off is None and await lp.gate(clock()) is None


async def test_feed_fault_trips_auto_off():
    clock = Clock(et(10))
    stream = FakeStream()
    lp = await started(make_loop(clock=clock, stream=stream))
    stream.h["fault"] = "session replaced"
    out = await lp.tick(force=True)
    assert out["feed_fault"] == "session replaced"
    assert "feed fault" in lp.auto_off["reason"]


async def test_silent_stream_in_session_is_a_fault():
    clock = Clock(et(10))
    stream = FakeStream()
    lp = await started(make_loop(clock=clock, stream=stream, settings={"feed_stale_s": 120}))
    stream.h["last_msg_at"] = et(10).isoformat()
    clock.now = et(10, 1)
    assert lp.feed_fault(clock(), "regular") is None
    clock.now = et(10, 3)
    assert "silent" in lp.feed_fault(clock(), "regular")
    assert lp.feed_fault(clock(), "premarket") is None     # pre-market can be quiet


async def test_stream_start_failure_is_a_fault_without_flapping():
    clock = Clock(et(10))
    stream = FakeStream(fail_start=True)
    lp = await started(make_loop(clock=clock, stream=stream))
    assert lp.stream_state["fatal"] and lp.auto_off
    await lp.tick(force=True)
    assert stream.started == 0


async def test_pipeline_crash_trips_auto_off():
    clock = Clock(et(10))

    class Broken(FakeResearcher):
        @property
        def calls(self):
            raise RuntimeError("bug")

        @calls.setter
        def calls(self, v):
            pass
    lp = await started(make_loop(clock=clock, researcher=Broken(), store=FakeStore()))
    lp.on_breakout(breakout(ts=et(10)))
    await lp.drain()
    assert lp.auto_off and "crash" in lp.auto_off["reason"]


# ============================================================ schedule

async def test_flatten_at_close_minus_5_and_half_day():
    d = date(2026, 12, 24)
    clock = Clock(et(12, 54, day=d))
    paper = ScriptedPaper()
    paper.trades.append(ScriptedTrade("T1", "XYZ"))
    lp = await started(make_loop(clock=clock, paper=paper))
    assert "flatten" not in await lp.tick(clock(), force=True)
    clock.now = et(12, 55, day=d)
    out = await lp.tick(clock(), force=True)
    assert out["flatten"] == 1 and paper.open_trades() == []
    assert "flatten" not in await lp.tick(clock(), force=True)   # once per day


async def test_replay_of_deferred_events_at_4am():
    clock = Clock(et(4, 0, 5))
    rows = [{"source": "reflex", "event_id": "1", "matched_tickers": ["XYZ"],
             "headline": "h"},
            {"source": "reflex", "event_id": "2", "matched_tickers": ["NOPE"], "headline": "h"}]
    store = FakeStore(pending=rows)
    built = []

    def from_row(row, ticker, cred):
        built.append((row["event_id"], ticker, cred))
        return _news(ticker, now=clock())
    r = FakeResearcher()
    lp = make_loop(clock=clock, researcher=r, store=store, news_item_from_row=from_row)
    await lp.start(None, background=False)
    out = await lp.tick(force=True)
    assert out["replay"] == 1 and built == [("1", "XYZ", 0.6)]
    assert store.marked == [("reflex", "1"), ("reflex", "2")]
    await lp.drain()
    assert r.asked[0]["ticker"] == "XYZ" and store.signals[0]["detail"]["trigger"] == "replay"
    assert (await lp.tick(force=True)).get("replay") is None      # once per day


async def test_tape_tick_feeds_breakouts():
    clock = Clock(et(10))
    tape = FakeTape()
    r = FakeResearcher()
    lp = await started(make_loop(clock=clock, tape=tape, researcher=r, store=FakeStore()))
    tape.to_fire = [breakout(ts=et(10))]
    await lp.tick(force=True)
    await lp.drain()
    assert tape.ticks and len(r.asked) == 1


# ============================================================ status + lifecycle

async def test_status_snapshot_is_json_safe():
    clock = Clock(et(10, 0, 30))
    stream = FakeStream()
    lp = await started(make_loop(clock=clock, researcher=FakeResearcher(make=verified_up),
                                 stream=stream, store=FakeStore()))
    lp.on_breakout(breakout(ts=et(10)))
    await lp.drain()
    lp.trip_auto_off("test", clock())
    st = lp.status()
    json.dumps(st)
    assert st["phase"] == "regular" and st["settings"]["shadow"] is True
    assert st["tickers"]["XYZ"]["last_decision"]["state"] == "go"
    assert st["tickers"]["XYZ"]["last_decision"]["event_type"] == "regulatory"
    assert st["costs"]["cap_usd"] == 10.0 and st["auto_off"]["reason"] == "test"
    assert st["feed"]["connected"] is True and st["counters"]["go"] == 1


async def test_start_registers_on_app_state_and_stop_cleans_up():
    class State:
        pass
    app_state = State()
    clock = Clock(et(10))
    stream = FakeStream()
    lp = make_loop(clock=clock, stream=stream)
    lp.tick_s = 0.01
    before = len(asyncio.all_tasks())
    await lp.start(app_state)
    assert app_state.path_a_loop is lp and lp.status()["running"]
    await asyncio.sleep(0.05)
    assert stream.started == 1
    await lp.stop()
    assert not hasattr(app_state, "path_a_loop") and stream.stopped == 1
    assert len(asyncio.all_tasks()) == before


async def test_background_tasks_process_a_breakout():
    clock = Clock(et(10))
    r = FakeResearcher()
    lp = make_loop(clock=clock, researcher=r, store=FakeStore())
    lp.tick_s = 0.01
    await lp.start(None)
    await asyncio.sleep(0.03)
    lp.on_breakout(breakout(ts=et(10)))
    for _ in range(50):
        if r.asked:
            break
        await asyncio.sleep(0.01)
    await lp.stop()
    assert len(r.asked) == 1


def test_import_starts_nothing():
    import importlib
    import sys
    src = open(loop_mod.__file__).read()
    assert "create_task" in src                      # only inside start()
    mod = importlib.reload(sys.modules["app.path_a.loop"])
    assert not any(isinstance(v, PathALoop) for v in vars(mod).values())


async def test_day_start_seeds_the_tapes_prev_close_once():
    clock = Clock(et(4, 0, 5))
    calls = []

    class Tape(FakeTape):
        def set_prev_close(self, t, px, day):
            calls.append((t, px, day))

    class Market(FakeMarket):
        async def prev_closes(self, tickers):
            return {"XYZ": 101.5, "ABC": None}
    lp = make_loop(clock=clock, tape=Tape(), market=Market())
    await lp.start(None, background=False)
    out = await lp.tick(force=True)
    assert out["prev_close"] == 1 and calls == [("XYZ", 101.5, DAY)]
    await lp.tick(force=True)
    assert len(calls) == 1


# ============================================================ review fixes (P1)

class FlakySpendStore(FakeStore):
    """llm_spend_since fails (None) until `ok` is set."""
    def __init__(self, spend=1.0):
        super().__init__(spend=spend)
        self.ok = False

    async def llm_spend_since(self, ts):
        self.since.append(ts)
        return self.spend if self.ok else None


async def test_unseeded_ledger_refuses_research_and_retries_every_tick():
    clock = Clock(et(10, 0, 30))
    r = FakeResearcher(make=verified_up)
    store = FlakySpendStore(spend=2.5)
    lp = await started(make_loop(clock=clock, researcher=r, store=store))
    assert not lp.ledger_seeded(clock()) and lp.status()["costs"]["seeded"] is False
    lp.on_breakout(breakout(ts=et(10)))
    await lp.drain()
    assert r.asked == []                                  # no research call at all
    sig = store.signals[0]
    assert sig["detail"]["explain"]["error"] == "ledger_unseeded" and sig["state"] != "go"
    assert lp.counters["cost_cap_refusals"] == 1
    n = len(store.since)
    await lp.tick(force=True)                             # retried, still failing
    assert len(store.since) > n and not lp.ledger_seeded(clock())
    store.ok = True
    out = await lp.tick(force=True)                       # succeeds → seeded with today's spend
    assert out["seed"] == 2.5 and lp.ledger_seeded(clock())
    assert r.ledger.spent(clock()) == pytest.approx(2.5)
    calls = len(store.since)
    await lp.tick(force=True)
    assert len(store.since) == calls                      # no more reads once seeded
    clock.now = et(10, 5)
    lp.on_breakout(breakout(ts=et(10, 5)))
    await lp.drain()
    assert len(r.asked) == 1


async def test_no_store_means_no_research():
    clock = Clock(et(10, 0, 30))
    r = FakeResearcher(make=verified_up)
    lp = await started(make_loop(clock=clock, researcher=r))
    lp.on_breakout(breakout(ts=et(10)))
    await lp.drain()
    assert r.asked == [] and lp.tickers["XYZ"].last_decision.state != "go"


@pytest.mark.parametrize("bad", [float("nan"), -1.0, "x"])
async def test_garbage_spend_does_not_seed(bad):
    clock = Clock(et(10))
    lp = make_loop(clock=clock, store=FakeStore(spend=bad))
    assert await lp.seed_cost_ledger(clock()) is None and not lp.ledger_seeded(clock())


@pytest.mark.parametrize("seed_ok", [True, False])
async def test_webhook_before_the_first_tick_is_gated_on_the_seed(seed_ok):
    clock = Clock(et(10))
    r = FakeResearcher(make=verified_up)
    store = FlakySpendStore(spend=0.5)
    store.ok = seed_ok
    lp = make_loop(clock=clock, researcher=r, store=store)
    await lp.start(None, background=False)               # no tick yet
    await lp._session(clock())                            # the session is known
    assert lp.submit_event("XYZ", _news(), "reflex:1") is True
    await lp.drain()
    if seed_ok:                                           # seeded inline, then researched
        assert len(r.asked) == 1 and lp.ledger_seeded(clock())
        assert r.ledger.spent(clock()) == pytest.approx(0.5)
    else:
        assert r.asked == []
        assert store.signals[0]["detail"]["explain"]["error"] == "ledger_unseeded"


async def test_seed_is_per_ledger_day():
    clock = Clock(et(10))
    store = FakeStore(spend=1.0)
    lp = make_loop(clock=clock, store=store)
    await lp.seed_cost_ledger(clock())
    assert lp.ledger_seeded(clock())
    clock.now = et(3, 59, day=DAY + timedelta(days=1))    # same ledger day (resets 04:00)
    assert lp.ledger_seeded(clock())
    clock.now = et(4, 0, day=DAY + timedelta(days=1))
    assert not lp.ledger_seeded(clock())
    await lp.tick(force=True)
    assert lp.ledger_seeded(clock()) and store.since[-1] == et(4, day=DAY + timedelta(days=1))


async def test_prev_close_read_is_deferred_out_of_the_tradier_quiet_window():
    clock = Clock(et(8, 0))                               # a restart inside 07:00–09:30
    calls, sets = [], []

    class Tape(FakeTape):
        def set_prev_close(self, t, px, day):
            sets.append((t, px, day))

    class Market(FakeMarket):
        async def prev_closes(self, tickers):
            calls.append(clock())
            return {"XYZ": 99.0}
    lp = make_loop(clock=clock, tape=Tape(), market=Market(), store=FakeStore())
    await lp.start(None, background=False)
    out = await lp.tick(force=True)
    assert out["prev_close"] is None and calls == []
    clock.now = et(9, 29)
    await lp.tick(force=True)
    assert calls == []
    clock.now = et(9, 30)
    out = await lp.tick(force=True)
    assert out["prev_close"] == 1 and calls == [et(9, 30)] and sets == [("XYZ", 99.0, DAY)]
    await lp.tick(force=True)
    assert len(calls) == 1


async def test_prev_close_failure_is_retried():
    clock = Clock(et(4, 5))
    n = {"k": 0}

    class Market(FakeMarket):
        async def prev_closes(self, tickers):
            n["k"] += 1
            if n["k"] == 1:
                raise RuntimeError("tradier 500")
            return {"XYZ": 99.0}

    class Tape(FakeTape):
        def set_prev_close(self, *a):
            pass
    lp = make_loop(clock=clock, tape=Tape(), market=Market(), store=FakeStore())
    await lp.start(None, background=False)
    assert (await lp.tick(force=True))["prev_close"] is None
    assert (await lp.tick(force=True))["prev_close"] == 1
    assert "prev_close" not in await lp.tick(force=True)


@pytest.mark.parametrize("paper,shadow,mode", [
    (True, True, "paper ON (shadow-labelled)"), (True, False, "paper ON"),
    (False, True, "paper OFF (decisions logged only)")])
async def test_status_says_plainly_whether_paper_opens(paper, shadow, mode):
    lp = make_loop(clock=Clock(et(10)), settings={"paper_enabled": paper, "shadow": shadow})
    st = lp.status()
    assert st["paper_mode"] == mode and st["settings"]["paper_mode"] == mode
