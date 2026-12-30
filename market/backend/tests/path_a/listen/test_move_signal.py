"""The confirmed-move signal (spec §18.35, part c): while the test rule has passed its
bar, a move it measures is also booked as a paper trade for every watching user —
beside the item, whose own result never changes. Paper only. Fakes — no network."""
from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

from app.path_a.listen import grading
from app.path_a.listen import public_api as P
from app.path_a.listen import public_path as PP
from app.path_a.listen.analyst import AnalystDeps, DailyBudget, TickerAnalyst
from app.path_a.listen.models import STEPS, item_row
from app.path_a.listen.settings import DEFAULTS
from app.path_a.listen.trader import (ACCOUNT_KEY, MOVE_ACCOUNT_KEY, MOVE_ORIGIN, MOVE_TIER,
                                      TEST_ACCOUNT_KEY, TRIAL_LABELS, paper_flags_reader,
                                      trial_account_key)
from app.path_a.paper import ORIGIN, PaperAccount
from tests.path_a.listen import test_paper_stage2 as T
from tests.path_a.listen.fakes_analyst import Clock, FakeLLM, FakeStore, verdict
from tests.path_a.listen.test_analyst import HEARD, confirming_options
from tests.path_a.listen.test_trial import NO_WINDOW, WEAK, TimedTape, day, move

CONTRACT = {"strike": 101, "side": "call", "expiration": "2026-12-24"}
BOOKED = {"booked": 3, "entry": 2.5, "contract": CONTRACT}


class Calls:
    """A trader's ``book`` (or the trials' ``on_trial``, label first)."""

    def __init__(self, result=None, error=None):
        self.calls: list[tuple] = []
        self.result = result if result is not None else {"booked": 1, "entry": 2.5}
        self.error = error

    async def __call__(self, *a, **kw):
        self.calls.append((*a, kw))
        if self.error:
            raise self.error
        return self.result


def make(llm, *, live=True, mv=None, test=None, trial=None, real=None, hooks=True,
         settings=NO_WINDOW, bars=None):
    clock = Clock(HEARD)
    state = SimpleNamespace(live=live, asked=0)

    def move_live():
        state.asked += 1
        if isinstance(state.live, Exception):
            raise state.live
        return state.live

    deps = AnalystDeps(settings=lambda: settings, llm=llm,
                       tape=TimedTape(clock, bars or day(30)), options=confirming_options(),
                       store=FakeStore(), clock=clock, sleep=clock.sleep,
                       is_regular=lambda t: True, on_would_trade=real, on_unexplained=test,
                       on_trial=trial, trial_whys=DailyBudget(lambda: 5),
                       on_move=mv if hooks else None, move_live=move_live if hooks else None)
    return TickerAnalyst("tsla", "Tesla", deps), state


async def run(a, *items):
    a.start()
    for it in items:
        a.submit(it)
    await a.drain()
    f = a.items[-1]
    await a.stop()
    return f


# ----------------------------------------------------------------- the step ----

def test_the_step_is_the_last_of_the_order():
    assert STEPS[-1] == "move_signal" and STEPS.index("trial") < STEPS.index("move_signal")


async def test_a_live_rule_books_a_paper_trade_beside_a_move_with_no_news():
    mv, test, real = Calls(dict(BOOKED)), Calls(), Calls()
    a, state = make(FakeLLM(why=None), mv=mv, test=test, real=real)
    f = await run(a, move(HEARD))
    # the item is exactly what it was: unconfirmed, no signal, counted once
    assert f.outcome == "unconfirmed" and not real.calls and not a._fires
    assert a.counters == {"unconfirmed": 1}
    assert [x.name for x in f.steps][-2:] == ["test", "move_signal"]
    (ticker, direction, kw), = mv.calls
    assert (ticker, direction, kw["tier"], kw["item_id"]) == ("TSLA", "up", MOVE_TIER, f.id)
    assert kw["confidence"] is None and kw["heard_at"] == f.item.heard_at
    st = f.step("move_signal")
    assert st.ok is True and st.data["booked"] == 3 and st.data["move_signal"] is True
    assert "for 3 users @ $2.50" in st.reason and "paper only" in st.reason
    assert len(a._move_fires) == 1


async def test_a_live_rule_books_beside_a_move_whose_news_was_too_minor():
    mv, trial, test = Calls(dict(BOOKED)), Calls(), Calls()
    a, _ = make(FakeLLM(why=verdict(**WEAK)), mv=mv, test=test, trial=trial)
    f = await run(a, move(HEARD))
    assert f.outcome == "unconfirmed" and not test.calls and not a._fires
    assert f.step("trial").ok is True and f.step("trial").data["label"] == "weak_reason"
    assert [x.name for x in f.steps][-2:] == ["trial", "move_signal"]
    (_, direction, kw), = mv.calls
    assert direction == "up" and kw["gist"] == WEAK["gist"] and kw["tier"] == MOVE_TIER
    assert f.step("move_signal").ok is True


async def test_a_rule_that_is_not_live_adds_nothing_at_all():
    """Today, and after any pull-back: the saved item, and what the customer is shown,
    are the same with the step in the code and without it."""
    rows = []
    for hooks, live in ((False, False), (True, False)):
        mv = Calls(dict(BOOKED))
        a, state = make(FakeLLM(why=None), live=live, mv=mv, test=Calls(), hooks=hooks)
        f = await run(a, move(HEARD))
        assert not mv.calls and f.step("move_signal") is None and not a._move_fires
        rows.append(item_row(f))
    strip = lambda r: json.dumps({**r, "id": "x"}, sort_keys=True, default=str)   # noqa: E731
    assert strip(rows[0]) == strip(rows[1])
    now = HEARD + timedelta(minutes=40)
    pay = [json.dumps(P.build_payload("TSLA", HEARD.date(), "open", None,
                                      [{**r_, "id": "x"}], None, now=now), sort_keys=True,
                      default=str) for r_ in rows]
    assert pay[0] == pay[1]


async def test_only_a_move_that_is_being_measured_is_signalled():
    # the test ledger refused it: no signal either — the rule is not even asked
    mv = Calls(dict(BOOKED))
    a, state = make(FakeLLM(why=None), mv=mv,
                    test=Calls({"booked": 0, "reason": "limit reached: 3 news trades open"}))
    f = await run(a, move(HEARD))
    assert f.step("test").ok is False and f.step("move_signal") is None
    assert not mv.calls and state.asked == 0
    # a weak-reason trial that books nothing: the same
    mv = Calls(dict(BOOKED))
    a, state = make(FakeLLM(why=verdict(**WEAK)), mv=mv,
                    trial=Calls({"booked": 0, "reason": "no option quoted"}))
    f = await run(a, move(HEARD))
    assert f.step("trial").ok is False and f.step("move_signal") is None and not mv.calls
    # another trial rule's trade is not this rule's: the longer-window trial books, no signal
    mv, trial = Calls(dict(BOOKED)), Calls()
    a, state = make(FakeLLM(verdict()), mv=mv, trial=trial, settings=DEFAULTS, bars=day(42))
    from tests.path_a.listen.test_trial import headline
    f = await run(a, headline())
    assert trial.calls and trial.calls[0][0] == "window" and f.step("trial").ok is True
    assert f.step("move_signal") is None and not mv.calls and state.asked == 0


async def test_one_signal_per_move_claimed_before_the_booking_is_awaited():
    gate = asyncio.Event()

    class Slow(Calls):
        async def __call__(self, *a, **kw):
            self.calls.append((*a, kw))
            await gate.wait()
            return self.result

    slow = Slow(dict(BOOKED))
    a, _ = make(FakeLLM(why=None), mv=slow, test=Calls())
    # (its own plain booking, never the gated one: a broken live check must fail here,
    # not wait on the gate for ever)
    a2, _ = make(FakeLLM(why=None), live=False, mv=Calls(dict(BOOKED)), test=Calls())
    base = await run(a2, move(HEARD))                      # an item with no move_signal step
    assert base.step("move_signal") is None
    f1, f2 = (replace(base, id=f"{base.id[:-1]}{i}", steps=list(base.steps)) for i in (1, 2))
    # the two halves of the rule on one move: a test trade's item and a weak-reason one
    both = asyncio.gather(a._move_signal(f1, "up", "g"), a._move_signal(f2, "up", "g"))
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(a._move_fires) == 1                         # claimed while it is awaited
    gate.set()
    await asyncio.wait_for(both, 5)          # (a guard that lets both in must fail, not hang)
    assert len(slow.calls) == 1
    booked = [x for x in (f1, f2) if x.step("move_signal").ok is True]
    other = [x for x in (f1, f2) if x.step("move_signal").ok is None]
    assert len(booked) == 1 and len(other) == 1
    assert "already has one" in other[0].step("move_signal").reason
    assert other[0].step("move_signal").data["same_move_of"] == booked[0].id
    # the other direction is another move; and an item never gets two such steps
    f3 = replace(base, id=f"{base.id[:-1]}3", steps=list(base.steps))
    await a._move_signal(f3, "down", "g")
    assert f3.step("move_signal").ok is True and len(slow.calls) == 2
    await a._move_signal(f3, "down", "g")
    assert [x.name for x in f3.steps].count("move_signal") == 1 and len(slow.calls) == 2
    # a booking that is cancelled gives the move back
    a._move_fires.clear()
    gate.clear()
    f4 = replace(base, id=f"{base.id[:-1]}4", steps=list(base.steps))
    t = asyncio.create_task(a._move_signal(f4, "up", "g"))
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(a._move_fires) == 1
    t.cancel()
    try:
        await t
    except asyncio.CancelledError:
        pass
    assert t.cancelled() and not a._move_fires


async def test_a_refused_or_broken_booking_is_said_on_the_step_and_never_reaches_the_item():
    for mv, why in ((Calls({"booked": 0, "reason": "paper is off for every user holding TSLA"}),
                     "no confirmed-move trade: paper is off for every user holding TSLA"),
                    (Calls(error=RuntimeError("x")),
                     "no confirmed-move trade: booking failed (RuntimeError)")):
        a, _ = make(FakeLLM(why=None), mv=mv, test=Calls())
        f = await run(a, move(HEARD))
        st = f.step("move_signal")
        assert st.ok is False and st.reason == why and not a._move_fires   # may be tried again
        assert f.outcome == "unconfirmed" and f.step("test").ok is True
    # the question itself failing is "no": nothing booked, nothing written, no crash
    mv = Calls(dict(BOOKED))
    a, _ = make(FakeLLM(why=None), live=RuntimeError("state unreadable"), mv=mv, test=Calls())
    f = await run(a, move(HEARD))
    assert not mv.calls and f.step("move_signal") is None and f.outcome == "unconfirmed"


async def test_news_wins_a_confirmed_move_is_never_a_signals_repeat():
    """It never enters the signals' own memory, so real news on the same move within the
    same-move time is still a signal."""
    a, _ = make(FakeLLM(why=None), mv=Calls(dict(BOOKED)), test=Calls())
    await run(a, move(HEARD))
    assert a._move_fires and not a._fires


# ---------------------------------------------------------------- the book ----

class Sb:
    """The database the book's parts read: who watches, who has paper on, the ledger."""

    def __init__(self, accounts):
        self.accounts = accounts
        self.asked: list[tuple] = []
        self.saved: list[dict] = []

    async def select_many(self, table, select="*", filters=None, **kw):
        self.asked.append((table, select, dict(filters or {})))
        if table == "simmer_watchlist":
            return [{"user_id": u, "symbol": "NVDA", "active": True} for u in ("u1", "u2", "u3")]
        if table == "simmer_paper_accounts":
            cols = select.split(",")
            return [{k: v for k, v in a.items() if k in cols} for a in self.accounts]
        return []

    async def upsert_row(self, table, row, *a, **k):
        assert table == "pa_paper_trades"
        self.saved.append(dict(row))
        return True


class Hours:
    is_regular = staticmethod(lambda now: True)
    session_close = staticmethod(T.close_at(16, 0))
    day_known = staticmethod(lambda now: True)


def move_trader(sb, clock):
    from app.path_a.listen.service import build_move_trader
    tr = build_move_trader(T.Quotes(), lambda: T.S, T.Opts(T.chain()), Hours(), sb,
                           lambda t: False)
    tr.d.sleep = lambda s: asyncio.sleep(0)
    tr.d.clock = clock
    book = T.Book()
    tr.d.paper.book = book                    # (the real one writes the users' accounts)
    return tr, book


async def test_the_book_is_for_every_watching_user_under_its_own_origin_and_fixed_exits():
    sb = Sb([{"user_id": "u1", "paper_enabled": True, "watchlist_sl_pct": 10,
              "watchlist_tp_pct": 20},
             {"user_id": "u2", "paper_enabled": False},
             {"user_id": "u3", "paper_enabled": True, "watchlist_sl_pct": 60,
              "watchlist_tp_pct": 300}])
    clock = Clock(T.et(2026, 12, 22, 10, 30))
    tr, book = move_trader(sb, clock)
    assert tr.d.paper.account_key == MOVE_ACCOUNT_KEY == "listen_move"
    assert tr.d.paper.origin == MOVE_ORIGIN == "move"
    assert MOVE_ACCOUNT_KEY not in (ACCOUNT_KEY, TEST_ACCOUNT_KEY,
                                    *(trial_account_key(x) for x in TRIAL_LABELS))
    got = await tr.book("NVDA", "up", gist="g", tier=MOVE_TIER, item_id="i1")
    # the users a news trade is booked for — paper on; one position, one pair of exits
    assert got["booked"] == 2 and got["exits"] == ["SL 25% / TP 40%"] and len(got["trades"]) == 1
    assert sorted(u for u, _, _ in book.opened) == ["u1", "u3"]
    assert {kw["origin"] for _, _, kw in book.opened} == {"move"}
    assert {kw["structure"] for _, _, kw in book.opened} == {"buy_call"}
    # their own news-trade exits are never read for it
    assert ("simmer_paper_accounts", "user_id,paper_enabled",
            {"user_id": "in.(u1,u2,u3)"}) in sb.asked
    assert not any("watchlist_sl_pct" in sel for _, sel, _ in sb.asked)
    t, = tr.d.paper.open_trades()
    assert t.account_key == "listen_move" and (t.tca["sl_pct"], t.tca["tp_pct"]) == (25.0, 40.0)
    assert t.tca["tier"] == MOVE_TIER and t.tca["item_id"] == "i1"


async def test_the_flag_reader_reads_the_flag_only_and_fails_closed():
    assert await paper_flags_reader(None)(["u1"]) is None          # not readable: books nothing
    sb = Sb([{"user_id": "u1", "paper_enabled": True, "watchlist_sl_pct": 10}])
    rows = await paper_flags_reader(sb.select_many)(["u1"])
    assert rows == [{"user_id": "u1", "paper_enabled": True}]
    assert await paper_flags_reader(sb.select_many)([]) == []


async def test_the_news_book_still_writes_watchlist():
    assert ORIGIN == "watchlist" and PaperAccount(None).origin == "watchlist"
    tr, book, _, _ = T.trader()
    assert (await tr.book("NVDA", "up", gist="g"))["booked"] == 3
    assert {kw["origin"] for _, _, kw in book.opened} == {"watchlist"}
    src = inspect.getsource(PaperAccount._book_open)
    assert "origin=self.origin" in src and "origin=ORIGIN" not in src


async def test_its_limits_are_its_own_and_per_user():
    sb = Sb([{"user_id": u, "paper_enabled": True} for u in ("u1", "u2", "u3")])
    clock = Clock(T.et(2026, 12, 22, 10, 30))
    tr, book = move_trader(sb, clock)
    # three open at once per user (one position a ticker), then the limit — its own count
    got = [await tr.book(sym, "up", tier=MOVE_TIER) for sym in ("AAA", "BBB", "CCC", "DDD")]
    assert [g["booked"] for g in got] == [3, 3, 3, 0]
    assert got[3]["reason"] == "limit reached: 3 confirmed-move trades open"   # not "news trades"
    assert P.paper_reason_words(got[3]["reason"]) == "the trade limit was reached"
    assert {t.account_key for t in tr.d.paper.open_trades()} == {"listen_move"}
    assert sb.saved and all(r["account_key"] == "listen_move" for r in sb.saved)
    # the limits are counted on its own partition of the ledger, never the news trades'
    asked = [f for t, _, f in sb.asked if t == "pa_paper_trades"]
    assert asked and all(f.get("account_key") == "eq.listen_move" for f in asked)
    # and a news book at ITS limit takes nothing from this one (and the other way round)
    news, nbook, _, _ = T.trader()
    assert (await news.book("NVDA", "up", gist="g"))["booked"] == 3
    assert {kw["origin"] for _, _, kw in nbook.opened} == {"watchlist"}
    assert {kw["origin"] for _, _, kw in book.opened} == {"move"}


# ------------------------------------------------------------- the service ----

def promo(effective="live", state="live"):
    seen: list[dict] = []

    def status(**kw):
        seen.append(kw)
        faults = [x for x in kw.get("series") or [] if x]
        eff = effective if not faults else "test"
        return {"state": state, "effective": eff, "faults": faults}

    async def tick():
        return None
    return SimpleNamespace(status=status, tick=tick, seen=seen)


OK_BOOK = lambda: {"open": 0, "ledger": "ok", "unsaved": 0}       # noqa: E731


def svc_with(**parts):
    from tests.path_a.listen.test_service import ON, make
    on = replace(ON, paper=True, paper_test_unexplained=True,
                 trial=replace(ON.trial, enabled=True, weak_reason=True))
    good = SimpleNamespace(health=OK_BOOK)
    kw = dict(promotion=promo(), test_trader=good, trial_traders={"weak_reason": good},
              move_trader=SimpleNamespace(health=OK_BOOK))
    kw.update(parts)
    s, state, _ = make(settings=on, **kw)
    s.settings = on
    return s


def test_move_live_is_the_state_the_page_shows_and_anything_wrong_is_no():
    s = svc_with()
    assert s.move_live() is True and s.snapshot()["promotion"]["effective"] == "live"
    assert svc_with(promotion=promo("test", "test")).move_live() is False
    assert svc_with(promotion=None).move_live() is False
    # the book that would take the trade is not running / cannot be read: not live, and said
    s = svc_with(move_trader=None)
    assert s.move_live() is False
    assert s.snapshot()["promotion"]["faults"] == [
        "the confirmed-move book is not running: no signal can be booked"]
    s = svc_with(move_trader=SimpleNamespace(health=lambda: {"open": 0, "ledger": "failed"}))
    assert s.move_live() is False and s._move_book_fault() == \
        "the confirmed-move book's stored trades could not be read"
    s = svc_with(move_trader=SimpleNamespace(health=lambda: 1 / 0))
    assert s.move_live() is False and s._move_book_fault() == \
        "the confirmed-move book's state could not be read"
    for ledger in ("ok", "unread"):                       # not read yet is not a fault
        s = svc_with(move_trader=SimpleNamespace(
            health=lambda: {"open": 0, "ledger": ledger}))          # noqa: B023
        assert s._move_book_fault() is None
    # a series of the bar that is off: not live
    s = svc_with(test_trader=None)
    assert s.move_live() is False
    # a state that cannot be read at all
    bad = SimpleNamespace(status=lambda **kw: 1 / 0, tick=promo().tick)
    assert svc_with(promotion=bad).move_live() is False


async def test_open_confirmed_move_trades_run_to_their_exits_whatever_the_rule_is():
    from app.path_a.listen.service import MOVE_EXITS_KEY
    from tests.path_a.listen.test_batch7 import ON, make_svc, tick
    ran = asyncio.Event()

    class Book:
        health = staticmethod(OK_BOOK)

        async def run(self):
            ran.set()
            await asyncio.Event().wait()
    clock = Clock(T.et(2026, 12, 22, 10, 30))
    svc, state, _, _ = make_svc(clock, settings=ON)
    svc.parts.move_trader = Book()
    assert svc.snapshot()["move_paper"]["open"] == 0
    await svc.step()
    await tick()
    assert MOVE_EXITS_KEY in svc._tasks and ran.is_set()     # no promotion part at all here
    # listening switched off: new entries stop, the exits loop goes on
    state.settings = replace(ON, enabled=False)
    state.mono += 1.0
    await svc.step()
    await tick()
    assert not svc._tasks[MOVE_EXITS_KEY].done()
    # the lease lost: stopped here (the new holder's loop re-reads the open positions)
    state.held = False
    state.mono += 1.0
    await svc.step()
    await tick()
    assert MOVE_EXITS_KEY not in svc._tasks or svc._tasks[MOVE_EXITS_KEY].done()
    await svc.shutdown()
    svc2, _, _, _ = make_svc(clock, settings=ON)
    assert svc2.snapshot()["move_paper"] is None             # not built: null


async def test_the_books_own_results_are_read_apart_from_the_test_ledgers():
    asked: list[str] = []

    def book(net):
        async def paper_trades_of(key):
            asked.append(key)
            return [{"status": "closed", "realised_usd": net + 1.3, "realised_pct": 9.9,
                     "entry_premium": 2.5, "contracts": 1, "detail": {"net_usd": net}}]
        return SimpleNamespace(health=OK_BOOK, d=SimpleNamespace(paper=SimpleNamespace(
            store=SimpleNamespace(paper_trades_of=paper_trades_of))))
    s = svc_with(move_trader=book(-20.0), test_trader=book(50.0),
                 trial_traders={"weak_reason": book(7.0)})
    await s._read_test_totals()
    assert sorted(asked) == ["listen_move", "listen_test", "listen_trial_weak_reason"]
    snap_ = s.snapshot()
    assert snap_["move_paper"]["totals"]["net_usd"] == -20.0
    assert snap_["test_paper"]["totals"]["net_usd"] == 50.0
    assert snap_["trial"]["labels"]["weak_reason"]["totals"]["net_usd"] == 7.0


def test_build_listen_wires_the_book_and_asks_the_rule_at_each_item():
    from app.path_a.listen import service
    src = inspect.getsource(service.build_listen)
    assert "build_move_trader(" in src and "move_trader=move_trader" in src
    assert "on_move=move_trader.book if move_trader is not None else None" in src
    assert 'move_live=lambda: (holder["svc"].move_live()' in src
    # the book is no alert sender and is not one of the two ledgers the bar counts
    from app.path_a.listen import promotion
    assert MOVE_ACCOUNT_KEY not in promotion.LEDGERS
    mt = inspect.getsource(service.build_move_trader)
    assert "alert" not in mt and "LocalBook" not in mt and "origin=MOVE_ORIGIN" in mt
    assert "paper_flags_reader(sm)" in mt and "accounts_reader" not in mt


# ---------------------------------------------------------- what users see ----

def step(name, ok, reason="", data=None):
    return {"name": name, "ok": ok, "reason": reason, "at": "2026-12-22T15:31:00+00:00",
            "data": data or {}}


def tape_row(*extra, rid="m1", weak=False):
    """A volume move the stock and the options confirmed that ended ``unconfirmed``:
    no reason found, or (``weak``) one rated too minor."""
    verdict_step = step("verdict", False, "reason too weak" if weak else "no reason found",
                        {"why": True, "searched": True, "move_first": True,
                         **({"gist": "A TV host's trust opened a position",
                             "rating": {"sentiment": 0.8, "materiality": 0.5}} if weak else {})})
    return {"id": rid, "ticker": "TSLA", "day": "2026-12-22", "platform": "tape",
            "author": None, "headline": "TSLA +1.0% on 4.0× volume", "direction": "up",
            "heard_at": "2026-12-22T15:30:00+00:00", "outcome": "unconfirmed", "url": None,
            "verdict": None, "grading": {},
            "steps": [step("filter", True), step("stock", True, "confirmed", {"confirm_s": 60}),
                      step("options", True, "calls mid +20%"), verdict_step,
                      step("decision", False, "not confirmed: no public reason found",
                           {"tier": None, "unexplained": True}),
                      step("trial" if weak else "test", True, "booked",
                           {"booked": 1, "entry": 2.4}),
                      *extra]}


MOVE_STEP = step("move_signal", True, "confirmed-move paper trade booked for 3 users @ $2.50",
                 {"booked": 3, "entry": 2.5, "contract": CONTRACT, "move_signal": True,
                  "trades": ["t1"], "exits": ["SL 25% / TP 40%"]})
NOW = HEARD.replace(year=2026, month=12, day=22, hour=16, minute=10)
DAY = NOW.date()


def payload(rows):
    return P.build_payload("TSLA", DAY, "open", None, rows, None, now=NOW, paper_on=True)


def test_a_booked_confirmed_move_is_listed_in_words_true_for_both_halves():
    for weak in (False, True):
        row = tape_row(MOVE_STEP, weak=weak)
        assert P.plain_spike(row) is False and P.move_paper(row)["contract"] == "101C Dec 24"
        out = payload([row])
        it, = out["earlier"]
        assert it["gist"] == P.MOVE_GIST and it["outcome"] == "confirmed_move"
        assert it["outcome_word"] == PP.MOVE_WORD == "Paper trade"
        assert it["paper"] == {"booked": True, "contract": "101C Dec 24", "entry": 2.5,
                               "reason": None, "kind": "move"}
        assert it["summary"]["tone"] == "confirmed" and it["direction"] == "up"
        assert "Paper only — not sent to your broker." in it["summary"]["text"]
        trade = it["path"][-1]
        assert (trade["key"], trade["state"], trade["value"]) == ("trade", "passed", "101C Dec 24")
        assert "Paper only — not sent to your broker." in trade["why"]
        assert not any(n["state"] in ("stopped", "checking") for n in it["path"])
        by = {n["key"]: n for n in it["path"]}
        assert by["stock"]["why"] == "The stock made a sharp move on heavy volume."
        assert by["relevant"]["value"] == "no strong news" and by["relevant"]["state"] == "neutral"
        assert "with the news" not in json.dumps(it)
        text = json.dumps(out).lower()
        for banned in ("not confirmed", "unconfirmed", "no trade", "stopped", "tv host",
                       "25%", "40%", "0.5"):
            assert banned not in text, (weak, banned)
        import re
        for word in ("test", "trial", "users", "ledger", "bar", "block"):
            assert not re.search(rf"\b{word}\b", text), (weak, word)
        # it is not news: never the latest item, never material, never a news signal
        assert out["has_news"] is False and out["latest"] is None and out["items"] == []
        assert out["watch_result"] is None and out["volume_spikes"] is None
        assert out["pills"]["paper_booked_n"] == 1 and out["pills"]["material_n"] == 0


def test_a_row_follows_its_own_booked_step_never_the_rules_state_now():
    """A day with no booked ``move_signal`` reads byte for byte as it did before: a step
    that booked nothing (refused, or the move already had one) changes nothing."""
    base = json.dumps(payload([tape_row(), tape_row(rid="m2")]), sort_keys=True)
    for st in (step("move_signal", False, "no confirmed-move trade: the trade limit was reached",
                    {"booked": 0, "reason": "limit reached", "move_signal": True}),
               step("move_signal", None, "no signal: this move already has one",
                    {"booked": 0, "same_move_of": "m0", "move_signal": True}),
               step("move_signal", True, "odd", {"booked": 0, "move_signal": True}),
               step("move_signal", True, "odd", {"booked": "x", "move_signal": True})):
        assert P.move_paper(tape_row(st)) is None and P.plain_spike(tape_row(st)) is True
        got = json.dumps(payload([tape_row(st), tape_row(st, rid="m2")]), sort_keys=True)
        assert got == base
    assert json.loads(base)["volume_spikes"] == {"before_open": 0, "since_open": 2}
    # a move listed while the rule was live stays listed; the plain ones beside it are counted
    out = payload([tape_row(MOVE_STEP), tape_row(rid="m2")])
    assert len(out["earlier"]) == 1 and out["volume_spikes"] == {"before_open": 0, "since_open": 1}


def test_real_news_beside_a_confirmed_move_keeps_its_own_place():
    news_row = {"id": "n1", "ticker": "TSLA", "day": "2026-12-22", "platform": "benzinga",
                "author": None, "headline": "x", "direction": "up", "url": None,
                "heard_at": "2026-12-22T15:40:00+00:00", "outcome": "would_trade",
                "verdict": {"gist": "Tesla wins a large contract", "direction": "up",
                            "materiality": 0.9},
                "grading": {},
                "steps": [step("filter", True), step("verdict", True),
                          step("stock", True, "confirmed", {"confirm_s": 30}),
                          step("options", True), step("decision", True, "would trade (strong)",
                                                      {"tier": "strong", "confirm_s": 30}),
                          step("paper", True, "booked", {"booked": 2, "entry": 1.5,
                                                         "contract": CONTRACT})]}
    out = payload([tape_row(MOVE_STEP), news_row])
    assert out["has_news"] is True and out["latest"]["gist"] == "Tesla wins a large contract"
    assert out["latest"]["outcome_word"] == "Traded" and out["watch_result"]["count"] == 1
    assert [x["outcome_word"] for x in out["earlier"]] == ["Paper trade"]
    assert out["pills"]["paper_booked_n"] == 2 and out["pills"]["material_n"] == 1


def test_the_day_report_counts_them_on_a_line_of_their_own():
    rows = [tape_row(MOVE_STEP), tape_row(rid="m2"),
            tape_row(step("move_signal", False, "no", {"booked": 0}), rid="m3"),
            tape_row(step("move_signal", None, "same", {"booked": 0, "same_move_of": "m1"}),
                     rid="m4")]
    got = grading.summarize(rows)
    assert got["move_signals"] == {"booked": 1, "not_booked": 1, "same_move": 1}
    assert got["would_trade"]["count"] == 0 and got["outcomes"]["would_trade"] == 0
    assert grading.summarize([tape_row()])["move_signals"] == {
        "booked": 0, "not_booked": 0, "same_move": 0}
