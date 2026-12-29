"""The test ledger (owner, 2026-12-24): a volume move the stock AND the options
confirmed, with no public reason found, books a test trade — in the listeners' own
ledger, never a user's paper account, never a signal."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

from app.path_a.listen import settings as LS
from app.path_a.listen.analyst import AnalystDeps, TickerAnalyst
from app.path_a.listen.models import Step, item_row
from app.path_a.listen.ports import WhyResult
from app.path_a.listen.settings import DEFAULTS
from app.path_a.listen.trader import (TEST_ACCOUNT_KEY, TEST_HOLDER, TEST_TIER, ListenTrader,
                                      LocalBook, TraderDeps, summarize_trades)
from tests.path_a.listen import test_paper_stage2 as T
from tests.path_a.listen.fakes_analyst import (
    Clock, FakeLLM, FakeOptions, FakeStore, FakeTape, bar, bars_flat, snap, verdict)
from tests.path_a.listen.test_analyst import (HEARD, T0, confirming_options, run_one,
                                              series_with_move, tape_item)


class Calls:
    def __init__(self, result=None, error=None):
        self.calls: list[tuple] = []
        self.result = result if result is not None else {"booked": 1, "entry": 2.5}
        self.error = error

    async def __call__(self, ticker, direction, **kw):
        self.calls.append((ticker, direction, kw))
        if self.error:
            raise self.error
        return self.result


def make(llm, *, test=None, real=None, tape=None, options=None, settings=DEFAULTS, clock=None):
    clock = clock or Clock(HEARD)
    deps = AnalystDeps(settings=lambda: settings, llm=llm,
                       tape=tape or FakeTape({"TSLA": series_with_move()}),
                       options=options or confirming_options(), store=FakeStore(), clock=clock,
                       sleep=clock.sleep, is_regular=lambda t: True,
                       on_would_trade=real, on_unexplained=test)
    return TickerAnalyst("tsla", "Tesla", deps), clock


# ------------------------------------------------------------ the analyst ----

async def test_confirmed_move_with_no_reason_books_a_test_trade_and_is_no_signal():
    test, real = Calls(), Calls()
    a, _ = make(FakeLLM(why=None), test=test, real=real)
    f = await run_one(a, tape_item())
    assert f.outcome == "unconfirmed" and not real.calls and not a._fires     # no signal
    assert f.step("decision").ok is False and f.step("decision").data["unexplained"] is True
    (ticker, direction, kw), = test.calls
    assert (ticker, direction, kw["tier"], kw["item_id"]) == ("TSLA", "up", TEST_TIER, f.id)
    assert kw["confidence"] is None and kw["gist"] == f.item.headline
    st = f.step("test")
    assert st.ok is True and st.data["test"] is True and "not a signal" in st.reason
    assert "$2.50" in st.reason
    assert [x.name for x in f.steps][-2:] == ["decision", "test"]


async def test_one_test_trade_per_move():
    test = Calls()
    a, clock = make(FakeLLM(why=None), test=test)
    a.start()
    a.submit(tape_item())
    await a.drain()
    a.d.options.next = [snap("TSLA", HEARD + timedelta(minutes=2), 101, call_mid=2.5,
                             call_vol=600)]
    again = replace(tape_item(), item_key="tape-2")
    a.submit(again)
    await a.drain()
    await a.stop()
    assert len(test.calls) == 1
    second = a.items[-1]
    assert second.step("test").ok is None and "already has one" in second.step("test").reason


async def test_two_items_of_one_move_in_flight_book_one_test_trade():
    """Review 2026-12-29: the check looked for an earlier trade, awaited the booking, and
    only then recorded it — two items in flight (the volume watch's second look comes
    3 minutes after the first, §18.34) both booked."""
    import asyncio
    gate = asyncio.Event()

    class Slow(Calls):
        async def __call__(self, ticker, direction, **kw):
            self.calls.append((ticker, direction, kw))
            await gate.wait()
            return self.result

    a, _ = make(FakeLLM(why=None), test=Calls())
    f = await run_one(a, tape_item())                    # an item that reached the test step
    assert f.step("test").ok is True
    v, s = verdict(direction="up"), a.d.settings()
    a._test_fires.clear()
    slow = Slow()
    a.d = replace(a.d, on_unexplained=slow)
    f1, f2 = (replace(f, id=f"{f.id[:-1]}{i}", steps=[]) for i in (1, 2))
    both = asyncio.gather(a._test_trade(f1, v, s), a._test_trade(f2, v, s))
    for _ in range(20):
        await asyncio.sleep(0)
    gate.set()
    await both
    assert len(slow.calls) == 1                          # one booking, not two
    booked = [x for x in (f1, f2) if x.step("test").ok is True]
    other = [x for x in (f1, f2) if x.step("test").ok is None]
    assert len(booked) == 1 and len(other) == 1
    assert "already has one" in other[0].step("test").reason
    assert len(a._test_fires) == 1
    # a booking that is refused or cancelled gives the move back
    a._test_fires.clear()
    gate.clear()
    f3 = replace(f, id=f"{f.id[:-1]}3", steps=[])
    t = asyncio.create_task(a._test_trade(f3, v, s))
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(a._test_fires) == 1                       # claimed while the booking is awaited
    t.cancel()
    try:
        await t
    except asyncio.CancelledError:
        pass
    assert t.cancelled() and not a._test_fires


async def test_a_refused_booking_is_recorded_and_may_be_tried_again():
    test = Calls({"booked": 0, "reason": "limit reached: 3 news trades open"})
    a, _ = make(FakeLLM(why=None), test=test)
    f = await run_one(a, tape_item())
    st = f.step("test")
    assert st.ok is False and st.reason == "no test trade: limit reached: 3 news trades open"
    assert not a._test_fires                              # nothing booked: no "same move"
    boom = Calls(error=RuntimeError("x"))
    a2, _ = make(FakeLLM(why=None), test=boom)
    f2 = await run_one(a2, tape_item())
    assert f2.outcome == "unconfirmed"
    assert f2.step("test").reason == "no test trade: booking failed (RuntimeError)"


async def test_no_test_trade_without_both_confirms_or_without_a_real_search():
    # the stock alone (options neutral): a big move is "stock_only" — not tested
    test = Calls()
    a, _ = make(FakeLLM(why=None), test=test, options=FakeOptions())
    f = await run_one(a, tape_item())
    assert f.outcome == "unconfirmed" and not test.calls and f.step("test") is None
    # a reason WAS found (the other way / too weak): the rule was not what stopped it
    for why in (verdict("down", gist="Tesla recall"), verdict(sentiment=0.3, gist="minor")):
        test = Calls()
        a, _ = make(FakeLLM(why=why), test=test)
        f = await run_one(a, tape_item())
        assert f.outcome == "unconfirmed" and not test.calls and f.step("test") is None

    class CapLLM(FakeLLM):                                # not searched (cost cap)
        async def why(self, *args):
            self.calls.append("why")
            return WhyResult(None, Step("verdict", False, "cost cap", HEARD), [])
    test = Calls()
    a, _ = make(CapLLM(), test=test)
    f = await run_one(a, tape_item())
    assert f.step("verdict").data["fail"] == "not_searched" and not test.calls

    class BadLLM(FakeLLM):                                # searched, answer unreadable
        async def why(self, *args):
            self.calls.append("why")
            return WhyResult(None, Step("verdict", False, "bad llm output", HEARD), [])
    test = Calls()
    a, _ = make(BadLLM(), test=test)
    f = await run_one(a, tape_item())
    assert f.step("decision").data["unexplained"] is True and not test.calls
    # news WAS found but points neither way: a reason, not "no reason" (review MED)
    for d in ("none", "mixed", "unclear"):
        test = Calls()
        a, _ = make(FakeLLM(why=verdict(d, gist="Tesla and a supplier trade claims")), test=test)
        f = await run_one(a, tape_item())
        vs = f.step("verdict")
        assert f.outcome == "unconfirmed" and not test.calls and f.step("test") is None
        assert vs.data["fail"] == "no_direction" and "points neither way" in vs.reason
        assert "no reason found" not in vs.reason
        assert "points neither way" in f.step("decision").reason
    # a reason found and passing is a signal, never a test trade
    test, real = Calls(), Calls()
    a, _ = make(FakeLLM(why=verdict(gist="Tesla added to index")), test=test, real=real)
    f = await run_one(a, tape_item())
    assert f.outcome == "would_trade" and len(real.calls) == 1 and not test.calls


async def test_the_switch_and_a_missing_test_ledger():
    test = Calls()
    off = replace(DEFAULTS, paper_test_unexplained=False)
    a, _ = make(FakeLLM(why=None), test=test, settings=off)
    f = await run_one(a, tape_item())
    assert not test.calls and f.step("test") is None and f.outcome == "unconfirmed"
    a, _ = make(FakeLLM(why=None), test=None)
    f = await run_one(a, tape_item())
    assert f.step("test") is None and f.outcome == "unconfirmed"
    s, w = LS.parse({"enabled": True, "paper_test_unexplained": False})
    assert s.paper_test_unexplained is False and not w
    s, w = LS.parse({"enabled": True, "paper_test_unexplained": "yes"})
    assert s.paper_test_unexplained is False and any("paper_test_unexplained" in x for x in w)
    assert LS.DEFAULTS.paper_test_unexplained is True


async def test_news_items_never_reach_the_test_ledger():
    from tests.path_a.listen.fakes_analyst import news
    test = Calls()
    a, _ = make(FakeLLM(verdict(), verdict()), test=test, options=FakeOptions(),
                tape=FakeTape({"TSLA": bars_flat(T0, 33, vol=20_000)}))
    f = await run_one(a, news("Tesla wins a contract", HEARD, published=HEARD))
    assert f.outcome == "unconfirmed" and not test.calls


async def test_a_later_real_call_of_the_same_move_says_it_is_in_the_test_ledger_too():
    test, real = Calls(), Calls()
    llm = FakeLLM(why=None)
    a, _ = make(llm, test=test, real=real)
    a.start()
    a.submit(tape_item())
    await a.drain()
    first = a.items[-1]
    assert first.step("test").ok is True
    llm.w = verdict(gist="Tesla added to index")          # now the reason is public
    a.d.options.next = [snap("TSLA", HEARD + timedelta(minutes=2), 101, call_mid=2.5,
                             call_vol=600)]
    a.submit(replace(tape_item(), item_key="tape-2"))
    await a.drain()
    await a.stop()
    second = a.items[-1]
    assert second.outcome == "would_trade" and len(real.calls) == 1     # it still fires
    assert second.step("decision").data["test_trade_of"] == first.id


# ------------------------------------------------------- the public views ----

async def test_users_see_nothing_of_a_test_trade():
    from app.path_a.listen import public_api as P
    a, _ = make(FakeLLM(why=None), test=Calls({"booked": 1, "entry": 2.5, "contract": {
        "strike": 101, "side": "call", "expiration": "2026-12-24"}}))
    f = await run_one(a, tape_item())
    row = item_row(f)
    assert any(s["name"] == "test" for s in row["steps"])
    assert P.public_paper(row) is None
    out = P.rich_item(row, "TSLA", {}, None, HEARD + timedelta(minutes=10), paper_on=True)
    text = json.dumps(out).lower()
    assert out["paper"] is None and out["outcome"] == "unconfirmed"
    assert "test" not in text and "2.5" not in text and "101" not in text


# ------------------------------------------------------------- the trader ----

def ledger_trader(clock=None, settings=T.S, snapshot=None):
    """The test ledger's trader as service.build_test_trader wires it, on fakes."""
    from app.path_a.paper import PaperAccount
    clock = clock or T.Clock(T.et(2026, 12, 22, 10, 30))
    q = T.Quotes()

    async def holder(_t):
        return [TEST_HOLDER]

    async def no_accounts(_u):
        return []
    paper = PaperAccount(None, account_key=TEST_ACCOUNT_KEY,
                         settings={"account_key": TEST_ACCOUNT_KEY, "validate_within_min": None},
                         book=LocalBook(), users_for=holder)
    tr = ListenTrader(TraderDeps(
        settings=lambda: settings, paper=paper, options=T.Opts(snapshot or T.chain()), client=q,
        users_for=holder, accounts=no_accounts, is_regular=lambda t: True,
        session_close=T.close_at(16, 0), clock=clock, sleep=clock.sleep))
    return tr, q, clock


async def test_the_test_trader_books_in_its_own_ledger_only(monkeypatch):
    import app.simmer_paper as shared

    async def never(*a, **k):
        raise AssertionError("a test trade reached a user's paper account")
    monkeypatch.setattr(shared, "open_trade", never)
    monkeypatch.setattr(shared, "close_trade", never)
    tr, q, clock = ledger_trader()
    res = await tr.book("NVDA", "up", gist="NVDA +2.8% on 2.6× volume", tier=TEST_TIER)
    assert res["booked"] == 1 and res["exits"] == ["SL 25% / TP 40%"]      # the defaults
    (t,) = tr.d.paper.open_trades()
    assert t.account_key == TEST_ACCOUNT_KEY and t.trade_id.startswith("test-")
    assert t.tca["tier"] == TEST_TIER and set(t.shared) == {TEST_HOLDER}
    # its exits run like any news trade's: the 40 % target
    leg = t.legs[0].symbol
    q.q[leg] = (round(t.entry_premium * 1.5, 2), round(t.entry_premium * 1.5 + 0.05, 2))
    clock.t = clock.t + timedelta(minutes=5)
    out = await tr.mark()
    assert out["closed"] == 1 and not tr.d.paper.open_trades()


async def test_the_test_ledger_has_its_own_limits_and_no_late_window():
    tr, _, clock = ledger_trader()
    got = [await tr.book(sym, "up", tier=TEST_TIER) for sym in ("AAA", "BBB", "CCC", "DDD")]
    assert [g["booked"] for g in got] == [1, 1, 1, 0] and "limit" in got[3]["reason"]
    # a user's news trader is not touched by them: its own ledger counts nothing here
    real, book, _, _ = T.trader(users=("u1",))
    assert (await real.book("AAA", "up", confidence=0.9, tier="strong"))["booked"] == 1
    assert len(book.opened) == 1
    # after the cut-off only the strongest news calls book — never a test trade
    late, _, _ = ledger_trader(clock=T.Clock(T.et(2026, 12, 22, 15, 45)))
    res = await late.book("NVDA", "up", tier=TEST_TIER)
    assert res["booked"] == 0


async def test_the_test_trader_reads_below_real_trades_and_a_held_read_is_no_error():
    from app.path_a.listen import budget as B
    seen: list[str] = []

    class Held(T.Opts):
        async def snapshot(self, ticker):
            seen.append(B.PRIORITY.get())
            return self.snap
    tr, q, clock = ledger_trader()
    tr.d.read_priority = "confirm"                    # as build_test_trader wires it
    tr.d.options.__class__ = Held
    assert (await tr.book("NVDA", "up", tier=TEST_TIER))["booked"] == 1
    real, _, _, _ = T.trader(users=("u1",))
    real.d.options.__class__ = Held
    await real.book("NVDA", "up", confidence=0.9, tier="strong")
    assert seen == ["confirm", "trade"]

    async def held(symbols):                          # the watcher holds it in a back-off
        seen.append(B.PRIORITY.get())
        raise B.BudgetSkipped("quotes (confirm)")
    q.quotes = held
    out = await tr.mark()
    assert seen[-1] == "confirm" and out == {"open": 1, "closed": 0}
    assert tr.held == 1 and tr.errors == 0 and tr.health()["held"] == 1


async def test_a_real_trade_read_never_waits_behind_another_reader_of_the_ticker():
    """Review LOW 2: a baseline, a confirm or a test read hanging on a ticker must not
    hold up a real booking's read of the same ticker."""
    from app.path_a.listen import budget as B
    from app.path_a.listen.market import OptionsWatch
    from tests.path_a.listen.test_market import Client, Clock as MClock, T0 as MT0
    gate = asyncio.Event()

    class Slow(Client):
        async def options_chain(self, sym, exp, greeks=True):
            if B.PRIORITY.get() != "trade":
                await gate.wait()
            return await super().options_chain(sym, exp, greeks)
    clock = MClock(MT0)
    w = OptionsWatch(Slow(), clock=clock, sleep=clock.sleep)

    async def read(p):
        with B.priority(p):
            return await w.snapshot("TSLA")
    slow = asyncio.create_task(read("confirm"))       # a test booking / a confirm
    await asyncio.sleep(0)
    got = await asyncio.wait_for(read("trade"), 1.0)
    assert got is not None and not slow.done()
    second = asyncio.create_task(read("baseline"))    # others still share one lock
    await asyncio.sleep(0)
    assert not second.done()
    gate.set()
    assert await slow is not None and await second is not None


async def test_the_window_is_checked_again_after_the_option_read():
    clock = T.Clock(T.et(2026, 12, 22, 15, 39, 50))

    class SlowRead(T.Opts):
        async def snapshot(self, ticker):
            clock.t = T.et(2026, 12, 22, 15, 40, 30)  # the read ran past the cut-off
            return self.snap
    real, book, _, _ = T.trader(users=("u1",), clock=clock)
    real.d.options.__class__ = SlowRead
    res = await real.book("NVDA", "up", confidence=0.9, tier="stock_only")
    assert res["booked"] == 0 and not book.opened
    clock.t = T.et(2026, 12, 22, 15, 39, 50)          # the strongest tier may still open
    assert (await real.book("NVDA", "up", confidence=0.9, tier="strong"))["booked"] == 1


def test_summarize_trades():
    assert summarize_trades(None) is None
    assert summarize_trades([]) == {"trades": 0, "open": 0, "closed": 0, "wins": 0,
                                    "net_usd": 0.0, "avg_pct": None, "unsaved": 0}

    def row(net, entry=3.0, **kw):
        # the gross columns say something else on purpose: they must not be read
        return {"status": "closed", "realised_usd": 999.0, "realised_pct": 9.99,
                "entry_premium": entry, "contracts": 1,
                "detail": {"net_usd": net, "fees_usd": 1.3}, **kw}
    rows = [{"status": "open", "detail": {"net_usd": -0.65}},
            row(118.7),                                             # +$120 gross
            row(-76.8),                                             # −$75.5 gross
            # a small winner before fees is a loser after them (review 2026-12-29)
            row(-0.3, entry=0.2),                                   # +$1.00 gross
            {"status": "closed", "realised_usd": 50.0, "realised_pct": 0.5},   # no saved net
            row(0.0, detail=json.dumps({"net_usd": 6.0}))]          # detail stored as text
    got = summarize_trades(rows)
    assert got == {"trades": 6, "open": 1, "closed": 5, "wins": 2, "unsaved": 1,
                   "net_usd": 47.6,
                   "avg_pct": round((118.7 / 300 - 76.8 / 300 - 0.3 / 20 + 6.0 / 300) / 4 * 100, 1)}
    from app.path_a.listen.trader import net_result
    assert net_result({"detail": {"net_usd": True}}) is None
    assert net_result({"detail": "not json"}) is None
    assert net_result({"detail": {"net_usd": 5.0}}) == (5.0, None)   # no premium: $ only


# ------------------------------------------------------------ the service ----

async def test_build_test_trader_and_the_service_runs_its_exits_and_totals():
    from app.path_a.listen.service import (EXITS_KEY, TEST_EXITS_KEY, build_test_trader)
    from tests.path_a.listen.test_batch7 import ON, make_svc, tick

    class Sb:
        def __init__(self):
            self.asked: list[tuple] = []

        async def select_many(self, table, select="*", filters=None, **kw):
            self.asked.append((table, dict(filters or {})))
            if "realised_usd" in select:
                assert "detail" in select and "entry_premium" in select     # the net result
                return [{"status": "closed", "realised_usd": 51.3, "realised_pct": 0.2052,
                         "entry_premium": 2.5, "contracts": 1,
                         "detail": {"net_usd": 50.0, "fees_usd": 1.3}}]
            return []

        async def upsert(self, *a, **k):
            return True

    class Hours:
        is_regular = staticmethod(lambda now: True)
        session_close = staticmethod(T.close_at(16, 0))
        day_known = staticmethod(lambda now: True)
    sb = Sb()
    tr = build_test_trader(object(), lambda: ON, T.Opts(T.chain()), Hours(), sb, lambda t: False)
    assert isinstance(tr.d.paper.book, LocalBook) and tr.d.paper.account_key == TEST_ACCOUNT_KEY
    assert tr.d.read_priority == "confirm"
    assert await tr.d.users_for("NVDA") == [TEST_HOLDER] and await tr.d.accounts(["x"]) == []

    clock = Clock(T.et(2026, 12, 22, 10, 30))
    svc, state, _, _ = make_svc(clock, settings=ON)
    tr.d.sleep = lambda s: asyncio.sleep(0)
    tr.d.clock = clock
    svc.parts.test_trader = tr
    await svc.step()
    await tick()
    assert TEST_EXITS_KEY in svc._tasks and TEST_EXITS_KEY != EXITS_KEY
    await tick(5)
    h = svc.snapshot()["test_paper"]
    assert h["state"] == "on" and h["totals"] == {"trades": 1, "open": 0, "closed": 1,
                                                  "wins": 1, "net_usd": 50.0, "avg_pct": 20.0,
                                                  "unsaved": 0}
    assert any(f.get("account_key") == f"eq.{TEST_ACCOUNT_KEY}" for _, f in sb.asked)
    # switched off: shown as off; listening stopped: the exits loop stays
    state.settings = replace(ON, paper_test_unexplained=False, enabled=False)
    state.mono += 1.0
    await svc.step()
    await tick()
    assert svc.snapshot()["test_paper"]["state"] == "off"
    assert TEST_EXITS_KEY in svc._tasks and not svc._tasks[TEST_EXITS_KEY].done()
    await svc.shutdown()
