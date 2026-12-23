"""Stage 2 — the listeners' paper trades (spec §18.16): contract pick, refusals, per-user
SL / TP groups, the exits (stop, target, 15:55), the analyst's "paper" step, settings,
migration 0059 and the paper-account API fields. Hermetic: fake book, fake quotes."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

import pytest

from app.path_a.listen import settings as LS
from app.path_a.listen.ports import OptionLeg, OptionSnap
from app.path_a.listen.trader import (
    ListenTrader, TraderDeps, accounts_reader, booking_cutoff, booking_stop, day_counts,
    exits_for, in_booking_window, pick_contract)
from app.path_a.paper import PaperAccount
from tests.path_a.listen.fakes_analyst import Clock, et

S = replace(LS.DEFAULTS, enabled=True)
TODAY = date(2026, 12, 22)
EXP = "2026-12-24"


def leg(k, bid, ask, vol=50, oi=0, side="C"):
    return OptionLeg(strike=k, bid=bid, ask=ask, volume=vol, symbol=f"NVDA{side}{k}",
                     open_interest=oi)


def chain(spot=100.0, exp=EXP, calls=None, puts=None):
    calls = calls if calls is not None else (
        leg(98, 3.00, 3.20), leg(99, 2.40, 2.50), leg(100, 1.90, 2.10), leg(101, 1.40, 1.50),
        leg(102, 1.00, 1.05))
    puts = puts if puts is not None else (
        leg(98, 1.00, 1.10, side="P"), leg(99, 1.40, 1.46, side="P"),
        leg(100, 1.90, 2.00, side="P"), leg(101, 2.40, 2.60, side="P"))
    return OptionSnap("NVDA", et(2026, 12, 22, 10, 0), spot, exp, tuple(calls), tuple(puts))


# ------------------------------------------------------------ the pick ----

def test_pick_tightest_of_the_three_nearest():
    c, why = pick_contract(chain(), "up", TODAY, min_mid=0.20)
    # nearest 3 to 100: 100, 99, 101 → spreads 10%, 4.1%, 6.9% → 99
    assert why == "" and c.strike == 99 and c.ask == 2.50
    p, _ = pick_contract(chain(), "down", TODAY, min_mid=0.20)
    assert p.strike == 99 and p.symbol == "NVDAP99"           # 99 / 100 / 101 → 99 (4.2%)
    # 102 is the tightest overall but not among the 3 nearest
    assert pick_contract(chain(spot=100.4), "up", TODAY, min_mid=0.2)[0].strike in (99, 100, 101)


def test_pick_refusals():
    assert pick_contract(None, "up", TODAY, min_mid=0.2)[0] is None
    leg0, why = pick_contract(chain(exp="2026-12-22"), "up", TODAY, min_mid=0.2)
    assert leg0 is None and "0DTE" in why
    dead = tuple(leg(k, 1.0, 1.1, vol=0, oi=0) for k in (99, 100, 101))
    leg0, why = pick_contract(chain(calls=dead), "up", TODAY, min_mid=0.2)
    assert leg0 is None and "volume or open interest" in why
    # open interest alone is enough
    oi_only = tuple(leg(k, 1.0, 1.1, vol=0, oi=500) for k in (99, 100, 101))
    assert pick_contract(chain(calls=oi_only), "up", TODAY, min_mid=0.2)[0] is not None
    cheap = tuple(leg(k, 0.05, 0.15) for k in (99, 100, 101))
    assert pick_contract(chain(calls=cheap), "up", TODAY, min_mid=0.2)[0] is None
    assert pick_contract(chain(), "none", TODAY, min_mid=0.2)[0] is None


def test_exits_for_defaults_and_clamps():
    assert exits_for(None, S) == (25.0, 40.0)
    assert exits_for({"watchlist_sl_pct": None, "watchlist_tp_pct": 60}, S) == (25.0, 60.0)
    assert exits_for({"watchlist_sl_pct": 200, "watchlist_tp_pct": 1}, S) == (90.0, 5.0)
    assert exits_for({"watchlist_sl_pct": "x"}, S) == (25.0, 40.0)


def close_at(h, m=0):
    """A calendar fake: every day closes at h:m ET."""
    return lambda now: datetime.combine(now.astimezone(LS_ET).date(),
                                        datetime.min.time().replace(hour=h, minute=m),
                                        tzinfo=LS_ET)


def test_booking_window():
    reg = lambda t: True                                           # noqa: E731
    c16 = close_at(16)
    assert not in_booking_window(et(2026, 12, 22, 9, 32), S, reg, c16)[0]
    assert in_booking_window(et(2026, 12, 22, 9, 33), S, reg, c16)[0]
    assert in_booking_window(et(2026, 12, 22, 15, 39), S, reg, c16)[0]
    ok, why = in_booking_window(et(2026, 12, 22, 15, 40), S, reg, c16)
    assert not ok and "15:40" in why
    assert not in_booking_window(et(2026, 12, 22, 11, 0), S, lambda t: False, c16)[0]


def test_booking_cutoff_follows_the_calendars_close():
    """No date is hardcoded: the cut-off is the day's close from the calendar minus
    the gap paper_until keeps before a normal 16:00 close."""
    reg = lambda t: True                                           # noqa: E731
    half = close_at(13)                                            # e.g. Dec 24
    now = et(2026, 12, 24, 12, 39)
    assert booking_cutoff(now, S, half).strftime("%H:%M") == "12:40"
    assert in_booking_window(now, S, reg, half)[0]
    ok, why = in_booking_window(et(2026, 12, 24, 12, 40), S, reg, half)
    assert not ok and "12:40" in why
    # a different gap, a different close: still close − gap
    s30 = replace(S, paper_until="15:30")
    assert booking_cutoff(now, s30, close_at(14, 15)).strftime("%H:%M") == "13:45"
    assert booking_cutoff(now, S, close_at(16)).strftime("%H:%M") == "15:40"
    # the calendar has not been read for today → nothing is booked
    ok, why = in_booking_window(now, S, reg, half, lambda t: False)
    assert not ok and "calendar" in why


# ------------------------------------------------------------ the trader ----

class Book:
    def __init__(self, off: tuple = ()):
        self.opened: list[tuple] = []
        self.closed: list[tuple] = []
        self.off = set(off)
        self.n = 0

    async def open_trade(self, user_id, symbol, **kw):
        if user_id in self.off:
            return None                                      # paper off (open_trade's rule)
        self.n += 1
        self.opened.append((user_id, symbol, kw))
        return {"id": f"row{self.n}"}

    async def close_trade(self, trade_id, exit_price, **kw):
        self.closed.append((trade_id, round(exit_price, 4), kw.get("reason")))
        return True


class Opts:
    def __init__(self, snap):
        self.snap = snap

    async def snapshot_shared(self, ticker, max_age_s=60.0):
        return self.snap

    async def snapshot(self, ticker):                 # a booking reads its own
        return self.snap


class Quotes:
    def __init__(self):
        self.q: dict[str, tuple] = {}
        self.calls = 0

    async def quotes(self, symbols):
        self.calls += 1
        return [{"symbol": s, "bid": self.q[s][0], "ask": self.q[s][1]} for s in symbols
                if s in self.q]


def trader(*, users=("u1", "u2", "u3"), accounts=None, snap=None, settings=S, clock=None,
           excluded=(), book=None, close=(16, 0), day_known=True, day_trades=None):
    clock = clock or Clock(et(2026, 12, 22, 10, 30))
    book = book or Book()
    q = Quotes()
    accts = accounts if accounts is not None else [
        {"user_id": "u1", "paper_enabled": True},
        {"user_id": "u2", "paper_enabled": True, "watchlist_sl_pct": None,
         "watchlist_tp_pct": None},
        {"user_id": "u3", "paper_enabled": True, "watchlist_sl_pct": 10, "watchlist_tp_pct": 20}]

    async def users_for(t):
        return list(users)

    async def read(us):
        return [a for a in accts if a["user_id"] in us]

    paper = PaperAccount(None, account_key="listen",
                         settings={"account_key": "listen", "validate_within_min": None},
                         book=book)
    tr = ListenTrader(TraderDeps(
        settings=lambda: settings, paper=paper, options=Opts(snap or chain()), client=q,
        users_for=users_for, accounts=read, is_regular=lambda t: True,
        session_close=close if callable(close) else close_at(*close),
        excluded=lambda t: t in excluded, clock=clock, sleep=clock.sleep,
        day_known=lambda now: day_known, day_trades=day_trades))
    return tr, book, q, clock


from zoneinfo import ZoneInfo                                       # noqa: E402
LS_ET = ZoneInfo("America/New_York")


async def test_books_one_position_per_exit_group():
    tr, book, _, _ = trader()
    res = await tr.book("NVDA", "up", gist="Nvidia wins", confidence=0.8, tier="strong")
    assert res["booked"] == 3 and res["entry"] == 2.50
    assert res["contract"]["strike"] == 99 and res["contract"]["side"] == "call"
    assert res["contract"]["expiration"] == EXP
    assert sorted(res["exits"]) == ["SL 10% / TP 20%", "SL 25% / TP 40%"]
    opens = tr.d.paper.open_trades()
    assert len(opens) == 2                                   # u1+u2 share the defaults; u3 alone
    assert {o.tca["group"] for o in opens} == {"sl25-tp40", "sl10-tp20"}
    kws = {u: kw for u, _, kw in book.opened}
    assert kws["u1"]["structure"] == "buy_call" and kws["u1"]["entry_price"] == 2.50
    assert kws["u1"]["origin"] == "watchlist" and kws["u1"]["short_strike"] is None
    assert kws["u1"]["confidence"] == 80
    # one position per ticker per user: the same move again is refused
    again = await tr.book("NVDA", "up", gist="again", confidence=0.8)
    assert again["booked"] == 0 and "already a paper trade open" in again["reason"]


async def test_put_for_down():
    tr, book, _, _ = trader(users=("u1",))
    res = await tr.book("NVDA", "down", confidence=0.7)
    assert res["booked"] == 1 and book.opened[0][2]["structure"] == "buy_put"


@pytest.mark.parametrize("kw,why", [
    (dict(excluded=("NVDA",)), "excluded"),
    (dict(users=()), "no watchlist user"),
    (dict(accounts=[{"user_id": u, "paper_enabled": False} for u in ("u1", "u2", "u3")]),
     "paper is off"),
    (dict(snap=chain(exp="2026-12-22")), "0DTE"),
    (dict(settings=replace(S, paper=False)), "off"),
    (dict(clock=Clock(et(2026, 12, 22, 9, 31))), "09:33"),
    (dict(clock=Clock(et(2026, 12, 22, 15, 45))), "15:40"),
])
async def test_refusals_carry_a_reason(kw, why):
    tr, book, _, _ = trader(**kw)
    res = await tr.book("NVDA", "up", confidence=0.8)
    assert res["booked"] == 0 and why in res["reason"], res
    assert not book.opened


async def test_wide_spread_refused_with_the_contract():
    wide = tuple(leg(k, 1.0, 1.4) for k in (99, 100, 101))       # 33 % > 15 %
    tr, book, _, _ = trader(snap=chain(calls=wide))
    res = await tr.book("NVDA", "up", confidence=0.8)
    assert res["booked"] == 0 and "spread" in res["reason"] and res["contract"]["strike"]
    assert not book.opened


async def test_a_user_with_paper_off_is_skipped():
    accts = [{"user_id": "u1", "paper_enabled": False}, {"user_id": "u2", "paper_enabled": True}]
    tr, book, _, _ = trader(users=("u1", "u2"), accounts=accts)
    res = await tr.book("NVDA", "up", confidence=0.8)
    assert res["booked"] == 1 and [u for u, _, _ in book.opened] == ["u2"]


async def test_accounts_reader_falls_back_before_the_migration():
    calls = []

    async def sm(table, select, filters):
        calls.append(select)
        return None if "watchlist_sl_pct" in select else [{"user_id": "u1", "paper_enabled": True}]

    rows = await accounts_reader(sm)(["u1"])
    assert rows == [{"user_id": "u1", "paper_enabled": True}] and len(calls) == 2


# ------------------------------------------------------------ the exits ----

async def _booked(**kw):
    tr, book, q, clock = trader(**kw)
    await tr.book("NVDA", "up", confidence=0.8)
    return tr, book, q, clock


async def test_stop_loss_per_group():
    tr, book, q, clock = await _booked()
    clock.t += timedelta(minutes=5)
    q.q["NVDAC99"] = (2.20, 2.30)            # −12 %: u3's 10 % stop, not the 25 % group
    await tr.mark()
    stops = [c for c in book.closed if c[2] == "stop"]
    assert len(stops) == 1 and stops[0][1] == 2.20
    assert len(tr.d.paper.open_trades()) == 1
    clock.t += timedelta(minutes=5)
    q.q["NVDAC99"] = (1.85, 1.95)            # −26 %: the defaults' stop
    out = await tr.mark()
    assert out["open"] == 0 and len([c for c in book.closed if c[2] == "stop"]) == 3


async def test_take_profit_at_the_target():
    tr, book, q, clock = await _booked(users=("u1",))
    clock.t += timedelta(minutes=8)
    q.q["NVDAC99"] = (3.60, 3.70)            # +44 % ≥ 40 %
    await tr.mark()
    (c,) = book.closed
    assert c[2] == "target" and c[1] == pytest.approx(3.50)   # fills at entry × 1.40


async def test_hard_close_at_1555():
    tr, book, q, clock = await _booked(users=("u1", "u3"))
    q.q["NVDAC99"] = (2.45, 2.55)
    clock.t = et(2026, 12, 22, 15, 55)
    out = await tr.mark()
    assert out["open"] == 0 and {c[2] for c in book.closed} == {"close"}
    assert len(book.closed) == 2


async def test_no_quote_keeps_it_open_until_the_close():
    tr, book, q, clock = await _booked(users=("u1",))
    clock.t += timedelta(minutes=10)
    await tr.mark()
    assert tr.d.paper.open_trades() and not book.closed
    clock.t = et(2026, 12, 22, 15, 56)
    await tr.mark()
    assert not tr.d.paper.open_trades() and book.closed[0][2] == "close"


async def test_run_loop_marks_and_never_raises():
    tr, book, q, clock = await _booked(users=("u1",))
    q.q["NVDAC99"] = (3.60, 3.70)
    task = asyncio.create_task(tr.run())
    for _ in range(20):
        await asyncio.sleep(0)
        if book.closed:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert book.closed and q.calls >= 1


# ------------------------------------------------------------ analyst hook ----

async def test_analyst_writes_the_paper_step():
    from tests.path_a.listen.test_analyst import (
        HEARD, confirming_options, make, run_one, series_with_move)
    from tests.path_a.listen.fakes_analyst import FakeLLM, FakeTape, news, verdict
    seen = {}

    async def hook(ticker, direction, **kw):
        seen.update(kw, ticker=ticker, direction=direction)
        return {"booked": 2, "entry": 2.5, "contract": {"strike": 100, "side": "call",
                                                         "expiration": EXP}}
    llm = FakeLLM(verdict(), verdict(tier="paid"))
    a, store, _ = make(llm, tape=FakeTape({"TSLA": series_with_move("up")}),
                       options=confirming_options())
    a.d.on_would_trade = hook
    f = await run_one(a, news("Tesla wins", HEARD, published=HEARD - timedelta(seconds=30)))
    assert f.outcome == "would_trade" and f.steps[-1].name == "paper"
    st = f.step("paper")
    assert st.ok and st.reason == "paper trade booked for 2 users @ $2.50"
    assert st.data["booked"] == 2 and seen["ticker"] == "TSLA" and seen["direction"] == "up"
    assert seen["tier"] == "strong" and seen["item_id"] == f.id
    assert "simulated" in f.step("decision").data["note"]
    assert store.saved[-1]["steps"][-1]["name"] == "paper"


async def test_analyst_paper_refusal_and_failure():
    from tests.path_a.listen.test_analyst import (
        HEARD, confirming_options, make, run_one, series_with_move)
    from tests.path_a.listen.fakes_analyst import FakeLLM, FakeTape, news, verdict
    for hook_res, want in (({"booked": 0, "reason": "no watchlist user holds TSLA"},
                            "no paper trade: no watchlist user holds TSLA"),
                           (RuntimeError("boom"), "no paper trade: booking failed (RuntimeError)")):
        async def hook(ticker, direction, _r=hook_res, **kw):
            if isinstance(_r, Exception):
                raise _r
            return _r
        a, _, _ = make(FakeLLM(verdict(), verdict(tier="paid")),
                       tape=FakeTape({"TSLA": series_with_move("up")}),
                       options=confirming_options())
        a.d.on_would_trade = hook
        f = await run_one(a, news("Tesla wins", HEARD, published=HEARD - timedelta(seconds=30)))
        assert f.outcome == "would_trade"
        assert f.step("paper").ok is False and f.step("paper").reason == want


async def test_no_hook_no_paper_step():
    from tests.path_a.listen.test_analyst import (
        HEARD, confirming_options, make, run_one, series_with_move)
    from tests.path_a.listen.fakes_analyst import FakeLLM, FakeTape, news, verdict
    a, _, _ = make(FakeLLM(verdict(), verdict(tier="paid")),
                   tape=FakeTape({"TSLA": series_with_move("up")}), options=confirming_options())
    f = await run_one(a, news("Tesla wins", HEARD, published=HEARD - timedelta(seconds=30)))
    assert f.outcome == "would_trade" and f.step("paper") is None


# ------------------------------------------------------------ settings / wiring ----

def test_settings_parse_paper_keys():
    s, w = LS.parse({"enabled": True, "paper": False, "paper_until": "15:30",
                     "paper_sl_default_pct": 30, "paper_tp_default_pct": 600})
    assert (s.paper, s.paper_until, s.paper_sl_default_pct) == (False, "15:30", 30.0)
    assert s.paper_tp_default_pct == 500.0 and any("paper_tp_default_pct" in x for x in w)
    s, w = LS.parse({"enabled": True, "paper": "yes", "paper_until": "16:30"})
    assert s.paper is False and s.paper_until == "15:40" and len(w) == 2
    assert LS.DEFAULTS.paper is True and LS.DEFAULTS.paper_until == "15:40"


def test_build_listen_wires_the_trader():
    from app.path_a.listen.service import build_listen

    class SB:
        async def select_many(self, *a, **k):
            return []

    class Client:
        async def quotes(self, symbols):
            return []

    class Cfg:
        pass
    svc = build_listen(Cfg(), Client(), may_act=lambda: False, supabase=SB())
    # the exits loop is not a background part (those stop with listening): the service
    # runs trader.run whenever it holds the lease (review batch 9 MED 2)
    assert svc.parts.trader is not None and "paper" not in svc.parts.background
    assert svc.parts.trader.d.paper.account_key == "listen"
    assert svc.parts.trader.d.paper.s["validate_within_min"] is None
    h = svc.snapshot()["paper"]
    assert h["state"] == "off" and h["booked"] == 0          # fail-closed settings until loaded


def test_snap_from_chain_reads_open_interest():
    from app.path_a.listen import market
    rows = [{"symbol": "X1", "option_type": "call", "strike": 100, "bid": 1.0, "ask": 1.1,
             "volume": 0, "open_interest": 321, "expiration_date": EXP}]
    snap = market.snap_from_chain("X", et(2026, 12, 22, 10, 0), 100.0, EXP, rows)
    assert snap is not None and snap.calls[0].open_interest == 321


# ------------------------------------------------------------ migration + API ----

MIG = Path(__file__).resolve().parents[5] / "supabase/migrations/0059_watchlist_exits.sql"


def test_migration_0059_is_additive_and_idempotent():
    sql = MIG.read_text()
    low = sql.lower()
    assert "add column if not exists watchlist_sl_pct numeric" in low
    assert "add column if not exists watchlist_tp_pct numeric" in low
    assert "watchlist_sl_pct >= 5 and watchlist_sl_pct <= 90" in low
    assert "watchlist_tp_pct >= 5 and watchlist_tp_pct <= 500" in low
    assert low.count("if not exists (select 1 from pg_constraint") == 2
    for bad in ("drop ", "row level security", "policy", "grant ", "revoke "):
        assert bad not in low.replace("-- ", ""), bad


def _api(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app import simmer_paper, supabase_admin
    from app.routes import simmer as sroute
    saved = []

    async def acct(uid):
        return {"starting_balance": 10000, "paper_enabled": True, "broker": None,
                "created_at": "2026-12-01", "watchlist_sl_pct": 30, "watchlist_tp_pct": None}

    async def sel(*a, **k):
        return []

    async def upd(table, filters, values):
        saved.append((table, values))
        return True
    monkeypatch.setattr(simmer_paper, "ensure_account", acct)
    monkeypatch.setattr(simmer_paper, "select_all", sel, raising=False)
    monkeypatch.setattr(supabase_admin, "select_many", sel)
    monkeypatch.setattr(supabase_admin, "update_rows", upd)
    app = FastAPI()
    app.include_router(sroute.router)
    app.dependency_overrides[sroute.require_simmer_access] = lambda: {"id": "u1"}
    return TestClient(app), saved


def test_api_reads_and_writes_the_news_exits(monkeypatch):
    c, saved = _api(monkeypatch)
    r = c.get("/simmer/paper")
    assert r.status_code == 200, r.text
    a = r.json()["account"]
    assert a["watchlist_sl_pct"] == 30 and a["watchlist_tp_pct"] is None
    r = c.post("/simmer/paper/account", json={"watchlist_sl_pct": 20, "watchlist_tp_pct": 55.5})
    assert r.status_code == 200 and saved[-1] == (
        "simmer_paper_accounts", {"watchlist_sl_pct": 20.0, "watchlist_tp_pct": 55.5})
    r = c.post("/simmer/paper/account", json={"watchlist_tp_pct": None})     # back to default
    assert r.status_code == 200 and saved[-1][1] == {"watchlist_tp_pct": None}
    n = len(saved)
    for bad in ({"watchlist_sl_pct": 4}, {"watchlist_sl_pct": 91}, {"watchlist_tp_pct": 501}):
        assert c.post("/simmer/paper/account", json=bad).status_code == 422
    assert len(saved) == n
    r = c.post("/simmer/paper/account", json={"paper_enabled": False})        # untouched exits
    assert saved[-1][1] == {"paper_enabled": False}


# ------------------------------------------- half days, limits (review 2026-12-22) ----

async def test_half_day_books_until_1240_and_closes_at_1255():
    half = dict(close=(13, 0), snap=chain(exp="2026-12-28"))
    tr, book, q, clock = trader(users=("u1",), clock=Clock(et(2026, 12, 24, 12, 41)), **half)
    res = await tr.book("NVDA", "up", confidence=0.8)
    assert res["booked"] == 0 and "12:40" in res["reason"] and not book.opened
    tr, book, q, clock = trader(users=("u1",), clock=Clock(et(2026, 12, 24, 12, 30)), **half)
    assert (await tr.book("NVDA", "up", confidence=0.8))["booked"] == 1
    h = tr.health()
    assert h["window"] == "09:33–12:40 ET, strongest calls to 12:50 ET"
    assert h["exits"].endswith("12:55 close")
    q.q["NVDAC99"] = (2.45, 2.55)
    clock.t = et(2026, 12, 24, 12, 54)
    assert (await tr.mark())["open"] == 1
    clock.t = et(2026, 12, 24, 12, 55)
    assert (await tr.mark())["open"] == 0 and book.closed[0][2] == "close"


async def test_no_booking_while_the_calendar_is_unread():
    tr, book, _, _ = trader(users=("u1",), day_known=False)
    res = await tr.book("NVDA", "up", confidence=0.8)
    assert res["booked"] == 0 and "calendar" in res["reason"] and not book.opened


async def test_flatten_keeps_the_close_a_position_was_booked_with():
    """Booked on a known half day; later the calendar read fails and the hours fall
    back to 16:00 — the position still closes at 12:55."""
    state = {"close": (13, 0)}
    cal = lambda now: close_at(*state["close"])(now)               # noqa: E731
    tr, book, q, clock = trader(users=("u1",), clock=Clock(et(2026, 12, 24, 11, 0)),
                                close=cal, snap=chain(exp="2026-12-28"))
    assert (await tr.book("NVDA", "up", confidence=0.8))["booked"] == 1
    state["close"] = (16, 0)
    q.q["NVDAC99"] = (2.45, 2.55)
    clock.t = et(2026, 12, 24, 12, 56)
    assert (await tr.mark())["open"] == 0 and book.closed[0][2] == "close"


def test_day_counts_merges_ledger_and_memory():
    from types import SimpleNamespace as NS
    rows = [{"trade_id": "a", "ticker": "NVDA", "status": "closed",
             "detail": {"shared": {"u1": "r1", "u2": "r2"}}},
            {"trade_id": "b", "ticker": "NVDA", "status": "open", "detail": {"shared": {"u1": "r3"}}},
            {"trade_id": "c", "ticker": "TSLA", "status": "open", "shared": {"u2": "r4"}},
            {"ticker": "NVDA"}, "junk"]
    mem = [NS(trade_id="b", ticker="NVDA", is_open=False, shared={"u1": "r3"}),   # closed since
           NS(trade_id="d", ticker="AMD", is_open=True, shared={"u1": "r5"})]     # not saved yet
    per, open_n = day_counts(rows, mem, "nvda")
    assert per == {"u1": 2, "u2": 1} and open_n == {"u2": 1, "u1": 1}


async def _stop_out(tr, q, clock, price=(1.0, 1.1)):
    clock.t += timedelta(minutes=30)
    q.q["NVDAC99"] = price
    await tr.mark()
    q.q.pop("NVDAC99", None)


async def test_two_news_trades_per_ticker_a_day():
    tr, book, q, clock = trader(users=("u1",))
    for _ in range(2):
        assert (await tr.book("NVDA", "up", confidence=0.8))["booked"] == 1
        await _stop_out(tr, q, clock)
    res = await tr.book("NVDA", "up", confidence=0.8)
    assert res["booked"] == 0 and res["reason"] == "limit reached: 2 news trades on NVDA today"
    assert len(book.opened) == 2
    # a setting, not a constant
    tr3, book3, q3, clock3 = trader(users=("u1",),
                                    settings=replace(S, paper_max_per_ticker_day=1))
    assert (await tr3.book("NVDA", "up", confidence=0.8))["booked"] == 1
    await _stop_out(tr3, q3, clock3)
    assert (await tr3.book("NVDA", "up", confidence=0.8))["booked"] == 0


async def test_the_ticker_limit_survives_a_restart():
    """Counted from the ledger: a fresh process (empty memory) still refuses."""
    async def ledger(day):
        assert day == TODAY
        return [{"trade_id": f"t{i}", "ticker": "NVDA", "status": "closed",
                 "detail": {"shared": {"u1": f"r{i}"}}} for i in range(2)]
    tr, book, _, _ = trader(users=("u1", "u2"), day_trades=ledger,
                            accounts=[{"user_id": "u1", "paper_enabled": True},
                                      {"user_id": "u2", "paper_enabled": True}])
    res = await tr.book("NVDA", "up", confidence=0.8)
    # u1 is at the limit, u2 is not: only u2 is booked
    assert res["booked"] == 1 and [u for u, _, _ in book.opened] == ["u2"]


async def test_three_open_news_trades_per_user():
    async def ledger(day):
        return [{"trade_id": f"t{i}", "ticker": tk, "status": "open",
                 "detail": {"shared": {"u1": f"r{i}"}}}
                for i, tk in enumerate(("TSLA", "AMD", "MU"))]
    tr, book, _, _ = trader(users=("u1",), day_trades=ledger)
    res = await tr.book("NVDA", "up", confidence=0.8)
    assert res["booked"] == 0 and res["reason"] == "limit reached: 3 news trades open"
    assert not book.opened


async def test_a_failed_ledger_read_books_nothing():
    async def down(day):
        return None

    async def boom(day):
        raise RuntimeError("x")
    for fn in (down, boom):
        tr, book, _, _ = trader(users=("u1",), day_trades=fn)
        res = await tr.book("NVDA", "up", confidence=0.8)
        assert res["booked"] == 0 and "ledger read failed" in res["reason"] and not book.opened


def test_limit_settings_parse_and_clamp():
    s, w = LS.parse({"enabled": True, "paper_max_per_ticker_day": 1, "paper_max_open": 5})
    assert (s.paper_max_per_ticker_day, s.paper_max_open) == (1, 5) and not w
    s, w = LS.parse({"enabled": True, "paper_max_per_ticker_day": 0, "paper_max_open": 999})
    assert (s.paper_max_per_ticker_day, s.paper_max_open) == (1, 50)
    assert (LS.DEFAULTS.paper_max_per_ticker_day, LS.DEFAULTS.paper_max_open) == (2, 3)


def test_limit_and_calendar_refusals_have_public_words():
    from app.path_a.listen.public_api import paper_reason_words
    assert paper_reason_words("limit reached: 2 news trades on NVDA today") \
        == "the trade limit was reached"
    assert paper_reason_words("limit reached: 3 news trades open") == "the trade limit was reached"
    assert paper_reason_words("market calendar not read yet") == "market hours were not confirmed"
    # our own failed read is not a limit
    assert paper_reason_words("trade limits not checked (ledger read failed)") == "not booked"
    assert paper_reason_words("no new paper trades after 12:40 ET") == "outside paper-trading hours"


async def test_store_reads_a_days_trades():
    from app.path_a.store import PathAStore
    seen = {}

    class C:
        async def select_many(self, table, select="*", filters=None, order=None, limit=None,
                              offset=None):
            seen.update(table=table, select=select, filters=filters)
            return [{"trade_id": "a"}]

    class Down:
        async def select_many(self, *a, **k):
            raise RuntimeError("down")
    assert await PathAStore(C()).paper_trades_of_day("listen", TODAY) == [{"trade_id": "a"}]
    assert seen["table"] == "pa_paper_trades"
    assert seen["filters"] == {"account_key": "eq.listen", "trading_day": "eq.2026-12-22"}
    assert await PathAStore(Down()).paper_trades_of_day("listen", TODAY) is None


async def test_a_users_own_ticker_on_the_rq_list_is_an_rq_ticker():
    from tests.path_a.listen.test_desk import svc
    sv, _, _, _ = svc(watch=("TSLA",))

    async def rows(table, select="*", filters=None, **kw):
        assert "overrides" in select
        return [{"symbol": "SNDK", "active": True, "source": "user",
                 "overrides": {"overnight": {"sl": 20}}},
                {"symbol": "NVDA", "active": True, "source": "user", "overrides": {}},
                {"symbol": "AMD", "active": True, "source": "user", "overrides": None},
                {"symbol": "TSLA", "active": True, "source": "rq"}]
    sv._select_many = rows
    assert await sv.read_tickers() == ["AMD", "NVDA", "SNDK", "TSLA"]
    assert sv.rq_tickers == {"SNDK", "TSLA"}


async def test_a_failed_ledger_save_is_retried_on_the_next_exit_pass():
    """Open or closed: the ledger is what a restart restores from and the limits count."""
    class Flaky:
        def __init__(self):
            self.ok, self.rows = True, {}

        async def upsert_paper_trade(self, row):
            if self.ok:
                self.rows[row["trade_id"]] = row["status"]
            return self.ok

        async def open_paper_trades(self, key):
            return []

    tr, book, q, clock = trader(users=("u1",))
    st = Flaky()
    tr.d.paper.store = st
    st.ok = False
    assert (await tr.book("NVDA", "up", confidence=0.8))["booked"] == 1
    assert st.rows == {} and tr.d.paper.store_errors == 1
    st.ok = True
    clock.t += timedelta(seconds=5)                   # well inside the 60 s save throttle
    await tr.mark()
    assert list(st.rows.values()) == ["open"]
    # the close's save fails too → written on the next pass although nothing is open
    st.ok = False
    clock.t += timedelta(minutes=5)
    q.q["NVDAC99"] = (1.0, 1.1)
    assert (await tr.mark())["open"] == 0 and list(st.rows.values()) == ["open"]
    st.ok = True
    assert await tr.mark() == {"open": 0}
    assert list(st.rows.values()) == ["closed"] and not tr.d.paper._unsaved


async def test_a_ledger_reload_keeps_trades_whose_save_failed():
    """A lease regained inside the retry window: the reload must not drop an unsaved
    open trade, nor bring a closed one back as open (review batch 13 re-check)."""
    class Flaky:
        def __init__(self):
            self.ok, self.rows = True, {}

        async def upsert_paper_trade(self, row):
            if self.ok:
                self.rows[row["trade_id"]] = dict(row)
            return self.ok

        async def open_paper_trades(self, key):
            return [r for r in self.rows.values() if r["status"] == "open"]

    tr, book, q, clock = trader(users=("u1",))
    st = Flaky()
    acct = tr.d.paper
    acct.store = st
    st.ok = False
    assert (await tr.book("NVDA", "up", confidence=0.8))["booked"] == 1
    assert await acct.load(replace_open=True) and len(acct.open_trades()) == 1
    st.ok = True
    await tr.mark()
    assert [r["status"] for r in st.rows.values()] == ["open"]
    st.ok = False                                     # now the close's save fails
    clock.t += timedelta(minutes=5)
    q.q["NVDAC99"] = (1.0, 1.1)
    await tr.mark()
    assert await acct.load(replace_open=True) and not acct.open_trades()   # not reopened
    st.ok = True
    await tr.mark()
    assert [r["status"] for r in st.rows.values()] == ["closed"] and len(book.closed) == 1


# ----------------------------- the last 20 minutes (owner, 2026-12-22) ----

def test_last_20_minutes_only_the_strongest_calls():
    reg = lambda t: True                                           # noqa: E731
    c16, known = close_at(16), (lambda t: True)
    at = et(2026, 12, 22, 15, 45)
    assert in_booking_window(at, S, reg, c16, known, "strong") == (True, "")
    for tier in ("stock_only", "flow_lead", None):
        ok, why = in_booking_window(at, S, reg, c16, known, tier)
        assert not ok and "late in the day (15:40–15:50 ET)" in why
    # before the cut-off every tier trades; from the stop nothing does
    assert in_booking_window(et(2026, 12, 22, 15, 39), S, reg, c16, known, "stock_only")[0]
    ok, why = in_booking_window(et(2026, 12, 22, 15, 50), S, reg, c16, known, "strong")
    assert not ok and why == "no new paper trades after 15:50 ET"
    # both follow the calendar's close
    half = close_at(13)
    d24 = et(2026, 12, 24, 12, 45)
    assert booking_stop(d24, S, half).strftime("%H:%M") == "12:50"
    assert in_booking_window(d24, S, reg, half, known, "strong")[0]
    assert not in_booking_window(d24, S, reg, half, known, "stock_only")[0]
    assert not in_booking_window(et(2026, 12, 24, 12, 50), S, reg, half, known, "strong")[0]
    # a stop set before the cut-off never opens a gap: it is the cut-off
    odd = replace(S, paper_until="15:45", paper_late_until="15:30")
    assert booking_stop(at, odd, c16) == booking_cutoff(at, odd, c16)


async def test_a_late_strong_call_books_on_the_next_expiry_and_closes_with_the_rest():
    tr, book, q, clock = trader(users=("u1",), clock=Clock(et(2026, 12, 22, 15, 45)))
    res = await tr.book("NVDA", "up", confidence=0.9, tier="stock_only")
    assert res["booked"] == 0 and "late in the day" in res["reason"] and not book.opened
    res = await tr.book("NVDA", "up", confidence=0.9, tier="strong")
    assert res["booked"] == 1 and res["contract"]["expiration"] == EXP      # not today's
    assert EXP > TODAY.isoformat()
    q.q["NVDAC99"] = (2.45, 2.55)
    clock.t = et(2026, 12, 22, 15, 55)
    assert (await tr.mark())["open"] == 0 and book.closed[0][2] == "close"
    # a chain that only has today's expiry is refused, late or not
    tr2, book2, _, _ = trader(users=("u1",), clock=Clock(et(2026, 12, 22, 15, 45)),
                              snap=chain(exp="2026-12-22"))
    res = await tr2.book("NVDA", "up", confidence=0.9, tier="strong")
    assert res["booked"] == 0 and "0DTE" in res["reason"]


def test_late_setting_parses_and_has_public_words():
    from app.path_a.listen.public_api import paper_reason_words
    s, w = LS.parse({"enabled": True, "paper_late_until": "15:45"})
    assert s.paper_late_until == "15:45" and not w
    s, w = LS.parse({"enabled": True, "paper_late_until": "15:58"})       # inside the close-out
    assert s.paper_late_until == "15:50" and len(w) == 1
    assert LS.DEFAULTS.paper_late_until == "15:50"
    words = paper_reason_words("late in the day (15:40–15:50 ET) only a call the stock and "
                               "the options both back is traded")
    assert words == "only the strongest calls trade this late in the day" and "15" not in words
