"""The shared market-data watcher: one list, one fetch per ticker, one budget (spec §11)."""
from __future__ import annotations

import ast
import asyncio
from datetime import datetime
from pathlib import Path

import pytest

from app import simmer_quotes as sq
from app.simmer_data_provider import TradierDataProvider
from app.tradier_client import TradierError, TradierRateLimitError

WED_NOON = datetime(2026, 12, 23, 12, 0, tzinfo=sq._ET)


class Client:
    def __init__(self):
        self.calls, self.fail, self.gate = [], None, None

    async def _hit(self, *what):
        self.calls.append(what)
        if self.gate:
            await self.gate.wait()
        await asyncio.sleep(0)
        if self.fail:
            raise self.fail

    async def stock_quotes(self, syms):
        await self._hit("quotes", tuple(syms))
        return {s: {"symbol": s, "last": 1.0} for s in syms if s != "NOPE"}

    async def options_chain(self, s, e, greeks=True):
        await self._hit("chain", s, e)
        return [{"strike": 1, "bid": 1, "ask": 2}]

    async def option_expirations(self, s):
        await self._hit("exp", s)
        return ["2026-12-24"]

    async def _get(self, path, params=None):
        await self._hit(path, params["symbol"], params.get("session_filter"))
        return {"series": {"data": []}}

    async def place_order(self, *a):
        raise AssertionError("never")


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def rig():
    clock, client = Clock(), Client()

    async def sleep(s):
        clock.t += s
    w = sq.QuoteWatcher(client, clock=clock, sleep=sleep, now=lambda: WED_NOON)
    return w, client, clock


BARS = {"symbol": "MU", "interval": "1min", "start": "a", "end": "b", "session_filter": "all"}


async def test_readers_at_the_same_moment_share_one_fetch(rig):
    w, c, _ = rig
    await asyncio.gather(*[w.options_chain("MU", "2026-12-24", greeks=g) for g in (True, False, True)])
    assert len(c.calls) == 1


async def test_a_quote_miss_reads_the_whole_list_in_one_call(rig):
    w, c, clock = rig
    w.tickers = ["AMAT", "MRVL", "MU"]
    assert (await w.stock_quote("mu"))["last"] == 1.0
    await w.stock_quote("AMAT")
    await w.stock_quotes(["MRVL"])
    assert len(c.calls) == 1 and set(c.calls[0][1]) == {"AMAT", "MRVL", "MU"}
    assert await w.stock_quote("NOPE") == {}                    # not on the list: read anyway
    assert len(await w.quotes("MU261224P00100000,MU")) == 2     # an option contract too
    clock.t += 6
    await w.stock_quote("MU")
    assert len(c.calls) == 4


async def test_the_reader_says_how_old_is_too_old(rig):
    w, c, clock = rig
    await w.options_chain("MU", "2026-12-24")
    clock.t += 100
    with w.reading(max_age=180):
        await w.options_chain("MU", "2026-12-24")
    assert len(c.calls) == 1
    with w.reading(max_age=0):
        await w.options_chain("MU", "2026-12-24")
    assert len(c.calls) == 2


async def test_old_data_is_never_served_when_a_fetch_fails(rig):
    w, c, clock = rig
    await w.options_chain("MU", "2026-12-24")
    clock.t += 60
    c.fail = TradierError("down")
    for _ in range(4):
        with pytest.raises(TradierError):
            await w.options_chain("MU", "2026-12-24")
        clock.t += 50
    assert w.health()["ok"] is False
    clock.t += 3600                                             # then silence: not an outage
    assert w.health()["ok"] is True
    with pytest.raises(TradierError):
        await w.options_chain("MU", "2026-12-24")
    assert w.health()["ok"] is True                             # one failure isn't one either
    c.fail = None
    await w.options_chain("MU", "2026-12-24")
    assert w.health()["ok"] is True


async def test_regular_and_extended_hours_bars_are_separate(rig):
    w, c, _ = rig
    await w._get("markets/timesales", BARS)
    await w._get("markets/timesales", {**BARS, "session_filter": "open"})
    await w._get("markets/timesales", dict(reversed(BARS.items())))
    assert [x[2] for x in c.calls] == ["all", "open"]


@pytest.mark.parametrize("err", [TradierRateLimitError("429", retry_after_sec=5),
                                 TradierError("HTTP 400 — Quota Violation")])
async def test_either_limit_error_holds_everything_but_trades(rig, err):
    w, c, clock = rig
    c.fail = err
    with pytest.raises(TradierError):
        await w.options_chain("MU", "2026-12-24")
    c.fail = None
    for p in ("confirm", "background"):
        with w.reading(priority=p), pytest.raises(sq.ReadHeld) as held:
            await w.options_chain("MU", "2026-12-24")
        assert held.value.skipped
    with w.reading(priority="trade"):
        assert await w.options_chain("MU", "2026-12-24")
    t = clock.t
    assert await w.options_chain("AMAT", "2026-12-24")          # normal: waits the hold out
    assert 29 < clock.t - t < 40 and w.health()["limit_hits"] == 1


async def test_background_gives_way_first_and_trades_never_wait(rig):
    w, c, clock = rig
    w._per_min = lambda: 8.0
    w._tokens = 2.0
    with w.reading(priority="background"), pytest.raises(sq.ReadHeld):
        await w.options_chain("A", "2026-12-24")
    await w.options_chain("B", "2026-12-24")
    await w.options_chain("C", "2026-12-24")
    t = clock.t
    with w.reading(priority="trade"):
        await w.options_chain("D", "2026-12-24")
    assert clock.t == t
    await w.options_chain("E", "2026-12-24")                    # normal: waits its turn
    assert clock.t > t


async def test_a_reader_waiting_for_the_budget_does_not_block_a_trade(rig):
    w, c, _ = rig
    w._tokens = 0.0
    stuck = asyncio.Event()
    w._sleep = lambda s: stuck.wait()
    slow = asyncio.create_task(w.options_chain("MU", "2026-12-24"))
    await asyncio.sleep(0)
    with w.reading(priority="trade"):
        assert await asyncio.wait_for(w.options_chain("MU", "2026-12-24"), 1)
    slow.cancel()


async def test_settings_of_one_task_never_reach_another(rig):
    w, _, _ = rig
    seen = {}

    async def reader(name, age):
        with w.reading(max_age=age, priority=name):
            await asyncio.sleep(0)
            seen[name] = (w._age("chain"), sq._priority.get())
    await asyncio.gather(reader("confirm", 30), reader("background", 180))
    assert seen == {"confirm": (30, "confirm"), "background": (180, "background")}
    assert w._age("chain") == sq.MAX_AGE["chain"]


async def test_what_is_read_is_kept_fresh_until_nobody_reads_it(rig):
    w, c, clock = rig
    w.tickers = ["MU"]
    with w.reading(max_age=175):
        await w._get("markets/timesales", BARS)
        await w.options_chain("MU", "2026-12-24")
        await w.options_chain("DESK", "2026-12-24")             # not on the list: read on demand only
    c.calls.clear()
    clock.t += 61
    assert await w.refresh_wanted() == 1 and c.calls[0][0] == "markets/timesales"
    clock.t += 120
    assert await w.refresh_wanted() == 2
    assert not [x for x in c.calls if x[1] == "DESK"]
    clock.t += sq.WANTED_FOR
    c.calls.clear()
    assert await w.refresh_wanted() == 0 and not w._wanted      # its own refreshes don't count as reading


async def test_no_background_reads_outside_hours_or_on_standby(rig):
    w, c, clock = rig
    w.tickers = ["MU"]
    with w.reading(max_age=175):
        await w.options_chain("MU", "2026-12-24")
    clock.t += 200
    w._now = lambda: WED_NOON.replace(hour=9, minute=32)
    assert await w.refresh_wanted() == 0
    w._now = lambda: WED_NOON
    ticks = 0

    async def lists():
        return ["MU"]

    async def sleep(s):
        nonlocal ticks
        ticks += 1
        if ticks > 2:
            raise asyncio.CancelledError
    w._sleep = sleep
    c.calls.clear()
    with pytest.raises(asyncio.CancelledError):
        await w.run(lists, may_act=lambda: False)
    assert w.tickers == ["MU"] and not c.calls


async def test_it_never_offers_an_order(rig):
    w, _, _ = rig
    for name in ("place_order", "cancel_order", "modify_order", "get_orders", "_post"):
        with pytest.raises(AttributeError):
            getattr(w, name)


async def test_the_reader_of_path_b_adds_no_second_cache(rig):
    w, c, clock = rig
    p = TradierDataProvider(w)
    await p.chain("MU", "2026-12-24")
    clock.t += 11
    await p.chain("MU", "2026-12-24")
    assert len(c.calls) == 2
    with sq.reads(p, priority="trade"):
        assert sq._priority.get() == "trade"
    with sq.reads(object(), priority="trade"):
        assert sq._priority.get() == "normal"


async def test_the_list_is_every_watchlist_plus_todays_rq_once_each(monkeypatch):
    from app import supabase_admin

    async def rows(table, *a, **k):
        return {"simmer_watchlist": [{"symbol": "mu"}, {"symbol": "AMAT"}, {"symbol": "MU"}],
                "simmer_overnight": [{"symbol": "AMAT"}, {"symbol": "LRCX"}]}[table]
    monkeypatch.setattr(supabase_admin, "select_many", rows)
    assert await sq.simmer_tickers() == ["AMAT", "LRCX", "MU"]


def test_it_belongs_to_neither_path():
    """It must keep working with either path off, so it may import neither."""
    app = Path(sq.__file__).parent
    names = {n for node in ast.walk(ast.parse((app / "simmer_quotes.py").read_text()))
             if isinstance(node, (ast.Import, ast.ImportFrom))
             for n in [getattr(node, "module", None) or "", *[a.name for a in node.names]]}
    assert not [n for n in names if "path_a" in n or "overnight" in n or "watcher" in n]
    # started before both paths, in Simmer's own start-up (the shared starter, main.py,
    # holds no Simmer code)
    boot = (app / "simmer_boot.py").read_text()
    assert boot.index("QuoteWatcher(") < boot.index("simmer_loop(quotes") < boot.index("settings, quotes, may_act")
    assert "QuoteWatcher" not in (app / "main.py").read_text()


async def test_a_limit_error_stops_the_readers_already_queueing(rig):
    w, c, _ = rig
    c.gate, c.fail = asyncio.Event(), TradierRateLimitError("429")

    async def read(s):
        with w.reading(priority="confirm"):
            return await w.stock_quote(s)
    tasks = [asyncio.create_task(read(s)) for s in "ABCDE"]
    await asyncio.sleep(0.01)
    c.gate.set()
    got = await asyncio.gather(*tasks, return_exceptions=True)
    assert len(c.calls) == 1 and all(isinstance(g, TradierRateLimitError) for g in got)


async def test_readers_waiting_on_a_slow_answer_share_it(rig):
    w, c, clock = rig
    w.tickers = ["A", "B"]
    c.gate = asyncio.Event()
    tasks = [asyncio.create_task(w.stock_quote(s)) for s in "ABAB"]
    await asyncio.sleep(0.01)
    clock.t += 8                                                # slower than the 5 s a quote may be old
    c.gate.set()
    assert all(await asyncio.gather(*tasks)) and len(c.calls) == 1


async def test_only_what_a_reader_can_use_is_refreshed(rig):
    w, c, _ = rig
    await w.options_chain("MU", "2026-12-24")                   # wants it 10 s old at most
    assert not w._wanted
    with w.reading(max_age=175):
        await w.options_chain("MU", "2026-12-24")
    assert len(w._wanted) == 1


async def test_a_failed_refresh_waits_its_interval(rig):
    w, c, clock = rig
    w.tickers = ["MU"]
    with w.reading(max_age=175):
        await w.options_chain("MU", "2026-12-24")
    clock.t += 181
    c.fail = TradierError("HTTP 503")
    c.calls.clear()
    for _ in range(10):
        await w.refresh_wanted()
        clock.t += 5
    assert len(c.calls) == 1


@pytest.mark.parametrize("value,cap", [("60/min", 60), (None, 60), (float("nan"), 60), (-1, 10), (500, 110), ("45", 45)])
async def test_a_bad_limit_setting_never_stops_market_data(value, cap):
    w = sq.QuoteWatcher(Client(), per_min=lambda: value)
    assert await w.options_chain("MU", "2026-12-24") and w.health()["cap_per_min"] == cap


async def test_a_held_read_is_never_taken_for_data(monkeypatch):
    """ "Not now" must not become a calm market, an empty history or a priceless reading."""
    from app import simmer_overnight_catalyst as cat, simmer_watcher as sw

    class Held:
        provider_name, has_bars = "tradier", True

        async def quote(self, s): raise sq.ReadHeld("held")
        chain = daily_bars = lambda self, *a: self.quote("x")
    panic = {"state": "backwardation", "calm": False, "suppress": ["bull_put"], "data_quality": [],
             "computed_at": sw._utc_iso()}
    monkeypatch.setattr(sw.state, "regime", panic)
    got = await sw.compute_regime(Held())
    assert got["suppress"] == ["bull_put"] and got["data_quality"] == ["kept_previous_regime"]
    assert panic["data_quality"] == []
    monkeypatch.setattr(sw.state, "regime", {**panic, "computed_at": "2026-01-02T15:00:00Z"})
    assert (await sw.compute_regime(Held()))["state"] == "calm"          # not another day's

    written = []

    class Db:
        def insert_simmer_iv_history(self, row): written.append(row)
    monkeypatch.setattr(sw, "_is_capture_window", lambda: True)
    monkeypatch.setattr(sw.state, "last_iv_history_date", None)
    assert await sw.record_iv_history(Db(), {"k": {"symbol": "MU", "spot": 1.0}}, Held()) == 0
    assert not written and sw.state.last_iv_history_date is None

    async def rows(session):
        return [{"symbol": "MU", "expiration": "2026-12-24", "strikes": [1.0], "side": "put"}]

    async def none(*a):
        return None
    monkeypatch.setattr(cat.simmer_config, "overnight_llm", lambda: {"enabled": True})
    monkeypatch.setattr(cat.supabase_admin, "list_simmer_overnight", rows)
    monkeypatch.setattr(cat.supabase_admin, "get_simmer_overnight_analysis", none)
    monkeypatch.setattr(cat.supabase_admin, "upsert_simmer_overnight_analysis",
                        lambda p: pytest.fail("a held reading was saved"))
    with pytest.raises(sq.ReadHeld):
        await cat.capture_reading(Held(), "16:00", "2026-12-23")

    with pytest.raises(sq.ReadHeld):
        w = sq.QuoteWatcher(Client())
        w._stop_until = w._clock() + 50
        with w.reading(priority="confirm"):
            await TradierDataProvider(w).daily_bars("MU", 5)


async def test_the_overnight_engine_never_queues_ahead_of_its_trades(monkeypatch):
    from app import simmer_watcher as sw
    seen = []

    async def ticks(provider, tz):
        seen.append(sq._priority.get())
    monkeypatch.setattr(sw, "_overnight_ticks", ticks)
    await sw.overnight_loop(TradierDataProvider(sq.QuoteWatcher(Client())), "America/New_York")
    assert seen == ["confirm"]


@pytest.mark.parametrize("read", ["chain", "quote"])
async def test_a_trade_never_waits_behind_a_slow_routine_read(rig, read):
    w, c, _ = rig
    c.gate = stuck = asyncio.Event()
    go = (lambda: w.options_chain("MU", "2026-12-24")) if read == "chain" else (lambda: w.stock_quote("MU"))
    routine = [asyncio.create_task(go()) for _ in range(4)]
    await asyncio.sleep(0.01)
    c.gate = None                                               # Tradier answers new calls at once

    async def trade():
        with w.reading(priority="trade"):
            return await go()
    assert all(await asyncio.wait_for(asyncio.gather(trade(), trade()), 1))
    assert len(c.calls) == 2                                    # the stuck one, and one for both trades
    stuck.set()
    assert all(await asyncio.gather(*routine)) and len(c.calls) == 2


async def test_an_unreadable_list_is_asked_for_once_a_minute(rig):
    w, _, clock = rig
    asked = []

    async def lists():
        asked.append(clock.t)
        return None

    async def sleep(s):
        clock.t += s
        if clock.t > 1125:
            raise asyncio.CancelledError
    w._sleep, w.tickers = sleep, ["MU"]
    with pytest.raises(asyncio.CancelledError):
        await w.run(lists)
    assert len(asked) == 3 and w.tickers == ["MU"]


async def test_a_slow_old_answer_never_replaces_a_newer_one(rig):
    w, c, clock = rig
    c.gate = stuck = asyncio.Event()
    slow = asyncio.create_task(w.options_chain("MU", "2026-12-24"))
    await asyncio.sleep(0.01)
    c.gate = None
    clock.t += 20
    with w.reading(priority="trade"):
        await w.options_chain("MU", "2026-12-24")
    stuck.set()
    await slow
    await w.options_chain("MU", "2026-12-24")
    assert len(c.calls) == 2


async def test_the_overnight_pass_stops_at_the_first_limit_error(monkeypatch):
    from app import simmer_overnight as ov
    asked = []

    class Limited:
        async def live_chain(self, s, e):
            asked.append(s)
            raise TradierRateLimitError("429")

    async def rows(session):
        return [{"symbol": s, "expiration": "2026-12-24", "dir": "up", "strikes": [1.0], "baseline": {},
                 "live_baseline_at": "x"} for s in ("A", "B", "C")]

    async def none(*a):
        return []
    monkeypatch.setattr(ov.supabase_admin, "list_simmer_overnight", rows)
    monkeypatch.setattr(ov.supabase_admin, "list_simmer_overnight_analysis", none)
    assert await ov.refresh_analysis(Limited()) == 0 and asked == ["A"]
