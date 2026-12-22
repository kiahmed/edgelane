"""Path A wiring (P2 "wire"): config, roles, lease supervisor, router, feed-off
mode, and the real adapters on fakes. No network."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from app import config as config_module
from app import main
from app.config import Settings, _coerce
from app.path_a import wiring
from app.path_a.loop import PathALoop, TradingCalendar
from app.path_a.settings import LoadResult, parse_settings
from tests.test_role import _paths, boot  # noqa: F401  (fixture)

ET = wiring.ET
DAY = date(2026, 12, 21)                     # a Monday


def et(h: int, m: int = 0, day: date = DAY) -> datetime:
    return datetime.combine(day, time(h, m), tzinfo=ET)


# ============================================================ config

def test_path_a_settings_default_off_and_empty():
    s = Settings()
    assert s.path_a_stream_source == "off" and s.path_a_stream_separate_account is False
    assert s.path_a_webhook_secrets == s.path_a_relay_url == s.path_a_relay_key == ""
    assert s.path_a_tradier_stream_token == ""


def test_path_a_settings_parse_and_secrets_stay_out_of_repr():
    s = Settings(**_coerce({
        "PATH_A_WEBHOOK_SECRETS": " src:abcdefghijklmnopqrstuv ",
        "PATH_A_STREAM_SOURCE": "Tradier", "PATH_A_RELAY_URL": "https://relay.test",
        "PATH_A_RELAY_KEY": "relaykey-secret-value", "PATH_A_TRADIER_STREAM_TOKEN": "tok-secret-value",
        "PATH_A_STREAM_SEPARATE_ACCOUNT": "true"}))
    assert s.path_a_stream_source == "tradier" and s.path_a_stream_separate_account is True
    assert s.path_a_webhook_secrets == "src:abcdefghijklmnopqrstuv"
    text = repr(s) + str(s)
    for secret in ("abcdefghijklmnopqrstuv", "relaykey-secret-value", "tok-secret-value"):
        assert secret not in text
    assert Settings(**_coerce({"PATH_A_STREAM_SOURCE": "websocket"})).path_a_stream_source == "off"


# ============================================================ roles + router

class FakeSupabase:
    """The subset of supabase_admin Path A reads; every read 'unconfigured'."""
    def __init__(self, watch_rows=None):
        self.watch_rows = watch_rows
        self.reads: list[tuple] = []

    async def select_many(self, table, select="*", filters=None, order=None, limit=None,
                          offset=None):
        self.reads.append((table, select, dict(filters or {})))
        return self.watch_rows if table == "simmer_watchlist" else None

    async def insert_row(self, table, row): return False
    async def insert_row_report_created(self, table, row, on_conflict): return None
    async def upsert_row(self, table, row, on_conflict): return False
    async def update_rows(self, table, filters, values): return False
    async def _rpc(self, fn, payload): return None
    async def get_simmer_tickers_setup(self): return None


class NoCalendarClient:
    """A Tradier client without market_calendar → the 09:30–16:00 fallback."""


def app_settings(**kw):
    return SimpleNamespace(**{**dict(
        path_a_webhook_secrets="", path_a_stream_source="off", path_a_relay_url="",
        path_a_relay_key="", path_a_tradier_stream_token="", path_a_stream_separate_account=False,
        gemini_api_key="", openai_api_key=""), **kw})


@pytest.mark.parametrize("role", ["core", "all"])
async def test_start_task_builds_nothing_outside_the_simmer_role(role):
    state = SimpleNamespace()
    assert wiring.start_task(role, state, app_settings(), NoCalendarClient(),
                             may_act=lambda: True, supabase=FakeSupabase()) is None
    assert vars(state) == {}


async def test_start_task_in_simmer_role_publishes_state_and_waits_for_the_lease():
    state = SimpleNamespace()
    task = wiring.start_task("simmer", state, app_settings(), NoCalendarClient(),
                             may_act=lambda: False, supabase=FakeSupabase())
    try:
        await asyncio.sleep(0.05)
        assert state.path_a_intake is not None and state.path_a_store is not None
        assert state.path_a_feed == "off"
        assert not hasattr(state, "path_a_loop")             # no lease → no loop
        listen = state.path_a_listen                         # §18 listeners built too
        assert listen.held is False and listen.active is False
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_start_task_runs_without_listeners_when_they_fail_to_build(monkeypatch):
    from app.path_a.listen import service as listen_service

    def boom(*a, **kw):
        raise RuntimeError("no")
    monkeypatch.setattr(listen_service, "build_listen", boom)
    state = SimpleNamespace()
    task = wiring.start_task("simmer", state, app_settings(), NoCalendarClient(),
                             may_act=lambda: False, supabase=FakeSupabase())
    try:
        await asyncio.sleep(0.05)
        assert state.path_a_intake is not None and not hasattr(state, "path_a_listen")
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_run_all_cancels_both():
    import app.path_a.wiring as w
    seen = []

    async def forever(tag):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            seen.append(tag)
            raise

    async def ends():
        return None
    t = asyncio.create_task(w._run_all(forever("a"), ends(), None, forever("b")))
    await asyncio.sleep(0.02)
    assert not t.done()                                     # one ending never stops the other
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)
    assert sorted(seen) == ["a", "b"]


async def test_lifespan_calls_path_a_only_in_the_simmer_role(boot, monkeypatch):  # noqa: F811
    calls = []
    monkeypatch.setattr(wiring, "start_task",
                        lambda role, *a, **k: calls.append((role, k.get("may_act"))) or None)
    monkeypatch.setattr("app.level_view.levels_mode", lambda s: True)
    await boot("core")
    assert calls == []
    await boot("simmer")
    from app import simmer_runner
    assert calls == [("simmer", simmer_runner.may_act)]
    calls.clear()
    await boot("all")                                        # start_task itself says no to "all"
    assert [c[0] for c in calls] == ["all"]


def test_router_is_mounted_where_simmer_is_served():
    for role, has in (("simmer", True), ("all", True), ("core", False)):
        app = FastAPI()
        main.mount_routers(app, role)
        paths = _paths(app)
        assert ("/simmer/path-a/events" in paths) is has, role
        assert ("/simmer/path-a/status" in paths) is has, role


# ============================================================ lease supervisor

class FakeLoop:
    def __init__(self):
        self._running = False
        self.starts = self.stops = 0

    async def start(self, app_state=None, *, background=True):
        self._running = True
        self.starts += 1
        app_state.path_a_loop = self

    async def stop(self):
        self._running = False
        self.stops += 1


class FakePaper:
    def __init__(self):
        self.loads = 0

    async def load(self):
        self.loads += 1


async def test_run_under_lease_starts_and_stops_with_the_lease():
    lease = {"held": False}
    pa = wiring.PathA(loop=FakeLoop(), intake=None, store=None, paper=FakePaper(), tape=None,
                      market=None, feed="off")
    steps: list[bool] = [False, True, True, False, True]
    state = SimpleNamespace()

    async def sleep(_):
        if not steps:
            raise asyncio.CancelledError
        lease["held"] = steps.pop(0)

    with pytest.raises(asyncio.CancelledError):
        await wiring.run_under_lease(pa, state, lambda: lease["held"], sleep=sleep,
                                     read_setup=None)
    assert pa.loop.starts == 2 and pa.loop.stops == 2        # lost once, then shutdown
    assert pa.paper.loads == 1                               # restored once only


async def test_run_under_lease_never_starts_without_the_lease():
    pa = wiring.PathA(loop=FakeLoop(), intake=None, store=None, paper=FakePaper(), tape=None,
                      market=None, feed="off")
    n = {"k": 0}

    async def sleep(_):
        n["k"] += 1
        if n["k"] > 3:
            raise asyncio.CancelledError

    def boom():
        raise RuntimeError("lease check broke")
    with pytest.raises(asyncio.CancelledError):
        await wiring.run_under_lease(pa, SimpleNamespace(), boom, sleep=sleep)
    assert pa.loop.starts == 0 and pa.paper.loads == 0


# ============================================================ feed-off mode

def feed_off_loop(clock):
    pa = wiring.build(app_settings(), NoCalendarClient(), may_act=lambda: True,
                      supabase=FakeSupabase())
    s, warn = parse_settings(dict(enabled=True, shadow=True, paper_enabled=False,
                                  tickers=["XYZ"], research_backend="gemini"))
    assert not warn

    async def loader():
        return LoadResult(s, [], "db")
    pa.loop.d.settings_loader = loader
    pa.loop.d.clock = clock
    pa.loop.d.calendar = TradingCalendar(NoCalendarClient())
    return pa


async def test_feed_off_runs_webhook_only_and_never_auto_offs():
    now = {"t": et(9, 31)}
    pa = feed_off_loop(lambda: now["t"])
    assert pa.feed == "off" and pa.loop.d.stream is None and pa.market is not None
    lp: PathALoop = pa.loop
    await lp.start(None, background=False)
    for minutes in (0, 10, 60, 180, 300):                   # far past feed_stale_s
        now["t"] = et(9, 31) + timedelta(minutes=minutes)
        out = await lp.tick(force=True)
        assert "feed_fault" not in out
        assert lp.feed_fault(now["t"], "regular") is None
    assert lp.auto_off is None
    st = lp.status()
    assert st["feed"] == "off" and st["auto_off"] is None
    assert await lp.gate(now["t"]) is None                  # webhook events still evaluate
    await lp.stop()


def test_reflex_relay_is_a_stub_and_runs_as_feed_off():
    src = wiring.ReflexRelaySource(url="https://relay.test", key="k" * 20, may_act=lambda: True)
    with pytest.raises(NotImplementedError):
        src.set_symbols(["XYZ"])
    with pytest.raises(NotImplementedError):
        src.health()
    with pytest.raises(NotImplementedError):
        asyncio.run(src.start())
    assert wiring.feed_mode(app_settings(path_a_stream_source="reflex_relay")) == "off"
    assert wiring.build_stream(SimpleNamespace(path_a_stream_source="reflex_relay"),
                               lambda: True, tape=None) is None


def test_tradier_feed_builds_a_stream_without_connecting():
    from app.path_a.live_tape import LiveTape
    from app.path_a.stream import TradierStream
    s = wiring.build_stream(app_settings(path_a_stream_source="tradier"), lambda: True,
                            LiveTape())
    assert isinstance(s, TradierStream) and not s.running


# ============================================================ market data

class FakeTradier:
    def __init__(self):
        self.calls: list[tuple] = []

    async def stock_quotes(self, symbols):
        self.calls.append(("stock_quotes", tuple(symbols)))
        return {s: {"symbol": s, "last": 100.0 if s == "XYZ" else None, "bid": 99.9,
                    "ask": 100.1, "prevclose": 98.5} for s in symbols}

    async def option_expirations(self, symbol):
        self.calls.append(("expirations", symbol))
        return ["2026-12-21", "2026-12-23", "2026-12-24", "2026-12-31", "2027-03-19"]

    async def options_chain(self, symbol, expiration):
        self.calls.append(("chain", expiration))
        return [{"symbol": f"{symbol}{expiration}C", "option_type": "call", "strike": 100.0,
                 "expiration_date": expiration, "bid": 1.0, "ask": 1.1}]

    async def quotes(self, symbols, greeks=False):
        self.calls.append(("quotes", tuple(symbols)))
        return [{"symbol": s, "bid": 1.0, "ask": 1.2} for s in symbols if s != "BAD"] + \
               [{"symbol": "BAD", "bid": None, "ask": 1.0}]


async def test_market_data_chain_quotes_prev_closes():
    c = FakeTradier()
    md = wiring.TradierMarketData(c, today=lambda: DAY)
    spot, rows = await md.chain("xyz")
    assert spot == 100.0
    assert sorted({r["expiration_date"] for r in rows}) == ["2026-12-21", "2026-12-23",
                                                           "2026-12-24"]
    assert await md.option_quotes(["A1", "BAD", "A1"]) == {"A1": (1.0, 1.2)}
    assert await md.prev_closes(["xyz", "abc"]) == {"XYZ": 98.5, "ABC": 98.5}
    abc_spot, _ = await md.chain("ABC")                     # no last → mid
    assert abc_spot == pytest.approx(100.0)


async def test_market_data_is_silent_in_the_quiet_window():
    c = FakeTradier()
    md = wiring.TradierMarketData(c, is_quiet=lambda: True, today=lambda: DAY)
    assert await md.chain("XYZ") is None
    assert await md.option_quotes(["A1"]) == {}
    with pytest.raises(wiring.QuietWindow):
        await md.prev_closes(["XYZ"])
    assert c.calls == []


async def test_built_market_data_follows_the_loops_quiet_window():
    now = {"t": et(8, 0)}
    pa = feed_off_loop(lambda: now["t"])
    await pa.loop.start(None, background=False)
    assert pa.market._is_quiet() is True
    now["t"] = et(10, 0)
    assert pa.market._is_quiet() is False
    await pa.loop.stop()


# ============================================================ regime + users

async def test_regime_reader_maps_simmer_direction():
    readings = {"rq_breadth": None, "matrix": "mild_bearish"}
    read = wiring.regime_reader(lambda src, now=None: readings[src])
    assert await read(et(10)) == "down"
    readings["rq_breadth"] = "bullish"
    assert await read(et(10)) == "up"
    readings["rq_breadth"] = "neutral"
    assert await read(et(10)) == "none"

    def boom(src, now=None):
        raise RuntimeError
    assert await wiring.regime_reader(boom)(et(10)) is None
    assert await wiring.regime_reader(None)(et(10)) is None


async def test_watchlist_users_reads_active_rows_and_caches():
    sb = FakeSupabase(watch_rows=[{"user_id": "u2", "symbol": "XYZ", "active": True},
                                  {"user_id": "u1", "symbol": "XYZ", "active": True},
                                  {"user_id": "u1", "symbol": "XYZ", "active": True}])
    t = {"now": 0.0}
    users_for = wiring.watchlist_users(sb.select_many, ttl_s=60, monotonic=lambda: t["now"])
    assert await users_for("xyz") == ["u1", "u2"]
    assert sb.reads == [("simmer_watchlist", "user_id,symbol,active",
                         {"symbol": "eq.XYZ", "active": "eq.true"})]
    await users_for("XYZ")
    assert len(sb.reads) == 1                               # cached
    t["now"] = 61.0
    sb.watch_rows = None                                    # read fails → [] and not cached
    assert await users_for("XYZ") == []
    assert await wiring.watchlist_users(None)("XYZ") == []


async def test_paper_restore_failures_warn_at_most_once_a_minute(caplog):
    class FailingPaper:
        loads = 0

        async def load(self):
            FailingPaper.loads += 1
            raise RuntimeError("db down")
    pa = wiring.PathA(loop=FakeLoop(), intake=None, store=None, paper=FailingPaper(),
                      tape=None, market=None, feed="off")
    t = {"now": 0.0}

    async def sleep(s):
        t["now"] += s
        if t["now"] > 125:                                   # ~25 tries over 2 min
            raise asyncio.CancelledError
    caplog.set_level("WARNING", logger="edgelane.path_a.wiring")
    with pytest.raises(asyncio.CancelledError):
        await wiring.run_under_lease(pa, SimpleNamespace(), lambda: True, sleep=sleep,
                                     monotonic=lambda: t["now"])
    warns = [r.getMessage() for r in caplog.records if "paper restore failed" in r.getMessage()]
    assert FailingPaper.loads > 20 and len(warns) == 3       # t=0, 60, 120
    assert "x1" in warns[0] and "x12" in warns[1]           # the count since the last warning
    assert pa.loop.starts == 0                               # still fails closed
