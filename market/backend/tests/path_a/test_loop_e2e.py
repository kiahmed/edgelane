"""Path A P1 end to end, every outside dependency faked (P1 brief; spec §5A, §10, §14).

stream events (trades) → LiveTape (real, P0 detector) → Breakout → loop →
research.Researcher (real, FakeBackend + fake page-time fetch: §7.3 date check runs)
→ decide (real) → plays.pick_play (real, fake chain) → playbook.pretrade_checks
(real) → PaperAccount (real, simulated fills on fake quotes) → exits → 15:55
flatten → grade (real) at 16:00–16:30 → store (fake, in memory).

No network: the calendar, the stream, Tradier REST, the LLM and Supabase are fakes.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

import pytest

from app.path_a import grade, plays
from app.path_a.contracts import Trade
from app.path_a.live_tape import LiveTape
from app.path_a.loop import Deps, PathALoop, TradingCalendar
from app.path_a.paper import PaperAccount
from app.path_a.research import FakeBackend, PageTime, Researcher
from app.path_a.settings import LoadResult, parse_settings
from tests.path_a.fake_book import FakeBook, users
from tests.path_a.test_loop import (
    ET, Clock, FakeCalendarClient, FakeMarket, FakeStore, et,
)

DAY = date(2026, 12, 21)
EXP = "2026-12-23"                         # 2 DTE — short-dated (§8.3)
NEWS_URL = "https://wire.test/xyz-fda"


class EmittingStream:
    """The stream member's surface; `emit` plays the WebSocket's trade dispatch
    (`stream.on("*", on_trade=tape.on_trade)`)."""
    def __init__(self, tape: LiveTape):
        self.tape = tape
        self.started = self.stopped = 0
        self.symbols: list[str] = []
        self.last_msg_at = None

    def set_symbols(self, syms):
        self.symbols = list(syms)

    async def start(self):
        self.started += 1

    async def stop(self):
        self.stopped += 1

    def health(self):
        return {"connected": True, "fault": None, "fatal": False,
                "last_msg_at": self.last_msg_at.isoformat() if self.last_msg_at else None,
                "symbols": self.symbols}

    def emit(self, ticker: str, t: Trade):
        self.last_msg_at = t.ts
        self.tape.on_trade(ticker, t)


def chain_rows(spot: float) -> list[dict]:
    rows = []
    for k in range(90, 111):
        for side in ("call", "put"):
            intrinsic = max(0.0, spot - k) if side == "call" else max(0.0, k - spot)
            v = intrinsic + 1.6
            sym = f"XYZ261223{'C' if side == 'call' else 'P'}{k * 1000:08d}"
            rows.append({"symbol": sym, "option_type": side, "strike": float(k),
                         "expiration_date": EXP, "bid": round(v - 0.05, 2),
                         "ask": round(v + 0.05, 2), "bidsize": 40, "asksize": 40,
                         "open_interest": 900, "volume": 50, "last": round(v, 2)})
    return rows


def explain_responder(clock: Clock):
    def respond(prompt: str):
        published = clock() - timedelta(minutes=4)
        return ("XYZ jumped after the FDA approved its lead drug.", {
            "nothing_found": False, "cause": "FDA approves XYZ lead drug",
            "event_type": "regulatory", "direction": "up", "novelty": 0.95,
            "credibility": 0.9,
            "sources": [{"url": NEWS_URL, "publisher": "Wire",
                         "published_at": published.isoformat(), "quote": "The FDA approved"}]})
    return respond


def build(clock: Clock, *, shadow=True, paper_enabled=True):
    settings, warn = parse_settings({
        "enabled": True, "shadow": shadow, "paper_enabled": paper_enabled,
        "tickers": ["XYZ"], "research_backend": "fake"})
    assert not warn

    async def loader():
        return LoadResult(settings, [], "db")

    async def fetch(url):                    # §7.3: the cited page's own publish time
        return PageTime(clock() - timedelta(minutes=4), True, url) if url == NEWS_URL else None

    researcher = Researcher({"fake": FakeBackend(explain_responder(clock),
                                                 tokens={"in": 800, "out": 200})},
                            fetch=fetch, clock=clock)
    store = FakeStore()
    market = FakeMarket(spot=100.0, chain=[])
    market.clock = clock
    paper = PaperAccount(store, users_for=users("u1"), book=FakeBook())
    deps = Deps(may_act=lambda: True, researcher=researcher,
                calendar=TradingCalendar(FakeCalendarClient()), settings_loader=loader,
                market=market, paper=paper, store=store, pick_play=plays.pick_play,
                net_quote=plays.net_quote, grade_signal=grade.grade_signal,
                grade_trade=grade.grade_trade, write_grades=grade.write_grades, clock=clock)
    lp = PathALoop(deps, settings)
    tape = LiveTape(on_breakout=lp.on_breakout)
    tape.set_prev_close("XYZ", 100.0, DAY)
    deps.tape = tape
    deps.stream = EmittingStream(tape)
    return lp, store, market, paper, researcher


async def feed_quiet_then_move(lp: PathALoop, clock: Clock, market: FakeMarket):
    """40 quiet minutes from the open, then a +4 % run on heavy, buyer-led volume."""
    stream = lp.d.stream
    t0 = et(9, 30)
    for i in range(40):
        ts = t0 + timedelta(minutes=i)
        for k in range(6):
            clock.now = ts + timedelta(seconds=10 * k)
            stream.emit("XYZ", Trade(clock.now, 100.0 + 0.01 * (k % 2), 200, 99.99, 100.01))
        await lp.tick(clock(), force=True)
    for i in range(40, 46):
        ts = t0 + timedelta(minutes=i)
        px = 100.0 + min(4.5, (i - 39) * 0.8)
        for k in range(12):
            clock.now = ts + timedelta(seconds=5 * k)
            p = px + 0.01 * k
            market.spot = p
            stream.emit("XYZ", Trade(clock.now, p, 3000, p - 0.02, p))
        await lp.tick(clock(), force=True)
        await lp.drain()
        if lp.counters["runs"]:
            return


def tape_until(lp: PathALoop, start: datetime, end: datetime, price: float = 104.6):
    """Keep the stream alive: one print a minute (the move holds)."""
    ts = start
    while ts <= end:
        lp.d.stream.emit("XYZ", Trade(ts, price, 500, price - 0.02, price))
        ts += timedelta(minutes=1)


def leg_symbol(paper: PaperAccount) -> str:
    (t,) = paper.trades.values()
    return t.legs[0].symbol


async def run_day(shadow: bool, premiums: list[tuple[time, float]]):
    clock = Clock(et(9, 29))
    lp, store, market, paper, researcher = build(clock, shadow=shadow)
    await lp.start(None, background=False)
    await lp.tick(clock(), force=True)                 # pre-market: stream up, day start
    assert lp.d.stream.started == 1 and lp.d.stream.symbols == ["XYZ"]

    market.rows = chain_rows(100.0)
    orig_chain = market.chain

    async def chain(ticker):                           # strikes priced off the live spot
        market.rows = chain_rows(market.spot)
        return await orig_chain(ticker)
    market.chain = chain
    await feed_quiet_then_move(lp, clock, market)
    return clock, lp, store, market, paper, researcher


@pytest.mark.parametrize("shadow", [True, False])
async def test_move_to_paper_to_grade(shadow):
    clock, lp, store, market, paper, researcher = await run_day(shadow, [])

    # --- detect → explain → decide → act
    assert lp.counters["runs"] == 1
    sig = store.signals[0]
    assert sig["state"] == "go", sig["reasons"]
    assert sig["direction"] == "up" and sig["shadow"] is shadow
    assert sig["detail"]["trigger"] == "breakout"
    assert sig["detail"]["breakout"]["from_detector"] is True
    assert sig["detail"]["explain"]["event_type"] == "regulatory"
    assert sig["sources"][0]["verified"] is True        # §7.3 page time checked by code
    assert researcher.calls and store.llm                # cost ledger rows → pa_llm_calls
    assert sig["detail"]["action"].startswith("paper opened")
    (trade,) = paper.trades.values()
    assert trade.shadow is shadow and trade.play_type == "long_call"
    assert trade.contracts >= 1 and trade.session_close == et(16)
    assert trade.tca["detected_at"] and trade.tca["news_at"]
    entry = trade.entry_premium

    # --- premium validates and spikes: TP ladder fills, runner trails out
    sym = leg_symbol(paper)
    path = [(1, 1.10), (3, 1.60), (5, 2.10), (7, 2.40), (9, 1.50)]
    opened = clock()
    for minute, mult in path:
        tape_until(lp, clock() + timedelta(seconds=1), opened + timedelta(minutes=minute))
        clock.now = opened + timedelta(minutes=minute)
        p = round(entry * mult, 2)
        market.quotes[sym] = (p, round(p + 0.05, 2))
        await lp.tick(clock(), force=True)
    assert trade.status == "closed", trade.exit_reason
    assert trade.realised_usd > 0 and lp.consecutive_losses == 0
    assert lp.counters["paper_closed"] == 1
    assert store.trades[trade.trade_id]["status"] == "closed"

    # --- 15:55 flatten (nothing left), then close grading 16:00–16:30
    tape_until(lp, clock() + timedelta(seconds=1), et(15, 59))
    clock.now = et(15, 55)
    out = await lp.tick(clock(), force=True)
    assert out.get("flatten") == 0
    clock.now = et(16, 5)
    out = await lp.tick(clock(), force=True)
    assert out["graded"] > 0
    kinds = {(g["subject_kind"], g["horizon"]) for g in store.grades}
    assert {("signal", h) for h in ("15m", "30m", "60m", "close")} <= kinds
    assert {("trade", h) for h in ("15m", "30m", "60m", "close")} <= kinds
    sig_grade = next(g for g in store.grades if g["subject_kind"] == "signal"
                     and g["horizon"] == "15m")
    assert sig_grade["subject_id"] == sig["detail"]["signal_id"]
    assert sig_grade["direction_right"] is True
    assert sig_grade["detail"]["shadow"] is shadow
    assert lp.auto_off is None
    json.dumps(lp.status())
    # after the grading window nothing runs and the stream is down
    clock.now = et(16, 31)
    out = await lp.tick(clock(), force=True)
    assert out["phase"] == "after" and lp.d.stream.stopped == 1


async def test_open_position_is_flattened_at_1555_and_graded():
    clock, lp, store, market, paper, _ = await run_day(True, [])
    (trade,) = paper.trades.values()
    sym = leg_symbol(paper)
    entry = trade.entry_premium
    # validates (small gain) and drifts; no rung, no stop
    for minute, mult in [(1, 1.05), (4, 1.10), (30, 1.20)]:
        tape_until(lp, clock() + timedelta(seconds=1), trade.opened_at + timedelta(minutes=minute))
        clock.now = trade.opened_at + timedelta(minutes=minute)
        market.quotes[sym] = (round(entry * mult, 2), round(entry * mult + 0.05, 2))
        await lp.tick(clock(), force=True)
    trade.plan.max_hold_min = 10_000                  # keep it open to the flatten
    trade.engine.plan = trade.plan
    assert trade.status == "open", trade.exit_reason
    tape_until(lp, clock() + timedelta(seconds=1), et(15, 55))
    clock.now = et(15, 55)
    market.quotes[sym] = (round(entry * 1.15, 2), round(entry * 1.15 + 0.05, 2))
    out = await lp.tick(clock(), force=True)
    # paper's own close − 5 exit or the loop's flatten backstop — one of them
    assert out["paper"].get("closed", 0) + out["flatten"] == 1
    assert trade.exit_reason == "hard_exit", trade.exit_reason
    assert trade.status == "closed" and paper.open_trades() == []
    assert lp.counters["paper_closed"] == 1
    clock.now = et(16, 1)
    assert (await lp.tick(clock(), force=True))["graded"] > 0


async def test_shadow_with_paper_off_logs_the_play_and_grades_the_call():
    clock = Clock(et(9, 29))
    lp, store, market, paper, _ = build(clock, paper_enabled=False)
    await lp.start(None, background=False)
    await lp.tick(clock(), force=True)

    async def chain(ticker):
        return (market.spot, chain_rows(market.spot))
    market.chain = chain
    await feed_quiet_then_move(lp, clock, market)
    sig = store.signals[0]
    assert sig["state"] == "go" and sig["detail"]["action"] == "shadow: would trade (paper off)"
    assert sig["detail"]["play"]["play_type"] == "long_call"
    assert paper.trades == {}
    tape_until(lp, clock() + timedelta(seconds=1), et(15, 59))
    clock.now = et(16, 10)
    await lp.tick(clock(), force=True)
    assert {g["subject_kind"] for g in store.grades} == {"signal"}
    assert all(g["direction_right"] for g in store.grades)
    assert lp.auto_off is None
