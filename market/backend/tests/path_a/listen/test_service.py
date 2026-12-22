"""ListenService (spec §18): lease, settings, tickers, registry, flow, read API — all fakes."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from app.path_a.listen import service as svc_mod
from app.path_a.listen.models import RawItem, SourceRow, Targets
from app.path_a.listen.service import ListenService, Parts, build_targets, company_for
from app.path_a.listen.settings import DEFAULTS

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
ON = replace(DEFAULTS, enabled=True)


async def tick(n: int = 3) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


async def fast_sleep(_s: float) -> None:
    await asyncio.sleep(0)


def item(symbols=("NVDA",), key="k1", platform="benzinga") -> RawItem:
    return RawItem(platform=platform, item_key=key, headline="Nvidia wins a deal",
                   heard_at=NOW, published_at=NOW, symbols=tuple(symbols))


class FakeListener:
    def __init__(self, name: str):
        self.name = name
        self.targets: Targets | None = None
        self.runs = 0
        self.cancelled = 0
        self.queue: asyncio.Queue = asyncio.Queue()

    def set_targets(self, targets: Targets) -> None:
        self.targets = targets

    async def run(self, emit) -> None:
        self.runs += 1
        try:
            while True:
                it = await self.queue.get()
                await emit(it)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise

    def health(self) -> dict:
        return {"state": "up", "items_today": 0}


class CrashingListener(FakeListener):
    async def run(self, emit) -> None:
        self.runs += 1
        raise RuntimeError("boom")


class FakeRouter:
    def __init__(self):
        self.targets = Targets()

    def set_targets(self, targets: Targets) -> None:
        self.targets = targets

    def route(self, it: RawItem) -> list[str]:
        if "UNKNOWN" in it.symbols:
            return ["UNKNOWN"]
        return sorted(set(it.symbols) & self.targets.symbols)


class FakeAnalyst:
    def __init__(self, ticker: str, company: str):
        self.ticker, self.company = ticker, company
        self.items: list[RawItem] = []
        self.started = 0
        self.stopped = 0

    async def submit(self, it: RawItem) -> None:
        self.items.append(it)

    def start(self) -> None:
        self.started += 1

    async def stop(self) -> None:
        self.stopped += 1

    def snapshot(self) -> dict:
        return {"story": [{"gist": "deal"}], "counts": {"heard": len(self.items)}, "items": []}


class FakeStore:
    def __init__(self, sources=None):
        self._sources = sources if sources is not None else []
        self.upserted: list[dict] = []
        self.item_rows: list[dict] | None = [{"id": "a", "ticker": "NVDA"}]
        self.item_calls: list[dict] = []

    async def sources(self, *, enabled_only=False, ticker=None):
        return self._sources

    async def upsert_auto_sources(self, rows):
        self.upserted.extend(rows)
        return len(rows)

    async def items(self, **kw):
        self.item_calls.append(kw)
        return self.item_rows


class Movers:
    def __init__(self, aliases):
        self.a = aliases

    def aliases_for(self, t):
        return list(self.a.get(t, []))


WATCH = [{"symbol": "NVDA", "active": True}, {"symbol": "nvda", "active": True},
         {"symbol": "TSLA", "active": True}, {"symbol": "SPY", "active": True},
         {"symbol": "bad ticker", "active": True}, "junk"]


def make(*, held=True, settings=ON, watch=WATCH, store=None, listeners=None, **parts_kw):
    state = SimpleNamespace(held=held, settings=settings, watch=watch)
    analysts: dict[str, FakeAnalyst] = {}

    def make_analyst(t, c):
        a = FakeAnalyst(t, c)
        analysts[t] = a
        return a

    async def select_many(table, select="*", filters=None, **kw):
        assert table == "simmer_watchlist" and filters == {"active": "eq.true"}
        return state.watch

    async def load_settings():
        return state.settings, [], "db"

    parts = Parts(router=FakeRouter(),
                  listeners=listeners if listeners is not None else
                  {"benzinga": FakeListener("benzinga"), "x": FakeListener("x")},
                  make_analyst=make_analyst, **parts_kw)
    s = ListenService(parts=parts, store=store or FakeStore(), may_act=lambda: state.held,
                      select_many=select_many,
                      movers=lambda: Movers({"NVDA": ["Nvidia", "NVIDIA Corp"]}),
                      load_settings=load_settings, clock=lambda: NOW, sleep=fast_sleep,
                      monotonic=lambda: state.__dict__.setdefault("t", 0.0))
    return s, state, analysts


# ---------------------------------------------------------------- targets ---

def test_build_targets_x_edgar_aliases():
    rows = [SourceRow("NVDA", "x", "@NVIDIA"), SourceRow("NVDA", "x", "jensenh"),
            SourceRow("TSLA", "x", "nvidia"), SourceRow("NVDA", "x", "off", enabled=False),
            SourceRow("AAPL", "x", "tim_cook"),               # not watched
            SourceRow("NVDA", "edgar", "1045810"), SourceRow("TSLA", "edgar", "not-a-cik"),
            SourceRow("NVDA", "wire", "globenewswire")]
    t = build_targets(["NVDA", "TSLA"], rows, Movers({"NVDA": ["Nvidia"]}))
    assert t.symbols == frozenset({"NVDA", "TSLA"})
    assert t.x_handles == {"nvidia": frozenset({"NVDA", "TSLA"}), "jensenh": frozenset({"NVDA"})}
    assert t.ciks == {"NVDA": "0001045810"}
    assert t.aliases == {"NVDA": ("Nvidia",)}


def test_company_for():
    assert company_for("NVDA", Movers({"NVDA": ["Nvidia"]})) == "Nvidia"
    assert company_for("TSLA", Movers({})) == "TSLA"
    assert company_for("TSLA", None) == "TSLA"


# ------------------------------------------------------------ lifecycle ---

async def test_not_held_starts_nothing():
    s, _, analysts = make(held=False)
    await s.step()
    assert not s.active and not s._tasks and not analysts


async def test_held_and_enabled_starts_and_routes():
    s, _, analysts = make()
    await s.step()
    await tick()
    assert s.active
    assert sorted(s.tickers) == ["NVDA", "TSLA"]                 # deduped, SPY/junk dropped
    assert s.tickers["NVDA"] == "Nvidia"
    assert sorted(analysts) == ["NVDA", "TSLA"] and analysts["NVDA"].started == 1
    bz = s.parts.listeners["benzinga"]
    assert bz.runs == 1 and bz.targets.symbols == frozenset({"NVDA", "TSLA"})
    assert s.parts.router.targets.symbols == frozenset({"NVDA", "TSLA"})
    await bz.queue.put(item())
    await bz.queue.put(item(symbols=("AAPL",), key="k2"))       # unrouted
    await bz.queue.put(item(symbols=("UNKNOWN",), key="k3"))    # routed, no analyst
    await tick(6)
    assert [i.item_key for i in analysts["NVDA"].items] == ["k1"]
    assert s.dropped_unrouted == 1 and s.dropped_unknown == 1 and s.emitted == 3
    await s.shutdown()
    assert bz.cancelled == 1 and analysts["NVDA"].stopped == 1


async def test_disabled_stops_but_keeps_state():
    s, state, analysts = make()
    await s.step()
    await tick()
    state.settings = replace(ON, enabled=False)
    state.t = 100.0                                              # past refresh_s
    await s.step()
    await tick()
    assert not s.active and not s._tasks
    assert analysts["NVDA"].stopped == 1
    snap = s.snapshot()
    assert snap["enabled"] is False and sorted(snap["tickers"]) == ["NVDA", "TSLA"]
    assert snap["listeners"]["x"]["state"] == "off"


async def test_lease_lost_stops():
    s, state, analysts = make()
    await s.step()
    await tick()
    state.held = False
    await s.step()
    await tick()
    assert not s.active and not s._tasks and analysts["TSLA"].stopped == 1


async def test_listener_toggle_off_cancels_only_that_one():
    s, state, _ = make()
    await s.step()
    await tick()
    state.settings = replace(ON, listeners={**ON.listeners, "x": False})
    state.t = 100.0
    await s.step()
    await tick()
    assert "listener:x" not in s._tasks and "listener:benzinga" in s._tasks
    assert s.parts.listeners["x"].cancelled == 1
    assert s.listener_states() == {"benzinga": "up", "x": "off"}
    await s.shutdown()


async def test_crashing_listener_restarts_and_others_keep_running():
    crash = CrashingListener("x")
    s, _, analysts = make(listeners={"benzinga": FakeListener("benzinga"), "x": crash})
    await s.step()
    await tick(10)
    assert crash.runs >= 2 and s.errors.get("listener:x", 0) >= 2
    bz = s.parts.listeners["benzinga"]
    await bz.queue.put(item())
    await tick(6)
    assert analysts["NVDA"].items
    await s.shutdown()


async def test_registry_keeps_last_good_and_removed_ticker_stops():
    store = FakeStore(sources=[SourceRow("NVDA", "x", "nvidia")])
    s, state, analysts = make(store=store)
    await s.step()
    assert s.targets.x_handles == {"nvidia": frozenset({"NVDA"})}
    store._sources = None                                         # read failed
    state.watch = [{"symbol": "NVDA", "active": True}]            # TSLA removed
    state.t = 100.0
    await s.step()
    assert s.targets.x_handles == {"nvidia": frozenset({"NVDA"})}
    assert sorted(s.analysts) == ["NVDA"] and analysts["TSLA"].stopped == 1
    await s.shutdown()


async def test_watchlist_read_failure_keeps_tickers():
    s, state, _ = make()
    await s.step()
    state.watch = None
    state.t = 100.0
    await s.step()
    assert sorted(s.tickers) == ["NVDA", "TSLA"]
    await s.shutdown()


async def test_settings_read_error_fails_closed():
    s, _, _ = make()

    async def bad():
        raise RuntimeError("down")
    s._load_settings = bad
    await s.step()
    assert not s.active and s.settings.enabled is False and s.settings_source == "error"


async def test_source_map_tick_upserts_rows_and_survives_errors():
    calls = []

    async def tick_fn(companies, sources):
        calls.append(companies)
        return [{"ticker": "NVDA", "platform": "x", "handle": "nvidia"}]
    store = FakeStore()
    s, state, _ = make(store=store, source_map_tick=tick_fn)
    await s.step()
    await tick()                                   # runs in its own task (review MED 2)
    assert calls == [{"NVDA": "Nvidia", "TSLA": "TSLA"}]
    assert store.upserted == [{"ticker": "NVDA", "platform": "x", "handle": "nvidia"}]

    async def bad(companies, sources):
        raise RuntimeError("llm down")
    s.parts.source_map_tick = bad
    state.t = 1000.0
    await s.step()
    await tick()
    assert s.errors["source_map"] == 1 and s.active
    await s.shutdown()


async def test_background_parts_run_under_lease():
    ran = []

    async def bg():
        ran.append(1)
        await asyncio.Event().wait()
    s, state, _ = make(background={"options": bg})
    await s.step()
    await tick()
    assert ran == [1] and "bg:options" in s._tasks
    state.held = False
    await s.step()
    assert "bg:options" not in s._tasks


async def test_run_never_raises_on_step_error(monkeypatch):
    s, _, _ = make()
    n = {"steps": 0}

    async def bad_step():
        n["steps"] += 1
        if n["steps"] >= 3:
            raise asyncio.CancelledError
        raise RuntimeError("x")
    s.step = bad_step
    with pytest.raises(asyncio.CancelledError):
        await s.run()
    assert s.errors["step"] == 2


# ------------------------------------------------------------- read API ---

async def test_snapshot_and_detail_fallback_to_store():
    s, _, _ = make(llm=SimpleNamespace(health=lambda: {"state": "up", "tier": "gemini"}))
    await s.step()
    snap = s.snapshot()
    assert snap["llm"] == {"state": "up", "tier": "gemini"}
    assert snap["tickers"]["NVDA"]["story"] == [{"gist": "deal"}]
    d = await s.ticker_detail("nvda")
    assert d["items"] == [{"id": "a", "ticker": "NVDA"}] and d["watched"]
    assert s.store.item_calls[-1] == {"ticker": "NVDA", "day": date(2026, 12, 22)}
    assert await s.ticker_detail("ZZZZ") is None
    await s.shutdown()


async def test_report_uses_summarize():
    s, _, _ = make(summarize=lambda rows: {"n": len(rows)})
    out = await s.report(5)
    assert out == {"ok": True, "days": 5, "n": 1}
    assert s.store.item_calls[-1]["since_day"] == date(2026, 12, 18)
    s.store.item_rows = None
    assert (await s.report(5))["ok"] is False


async def test_report_summarize_error_is_contained():
    def boom(rows):
        raise ValueError("x")
    s, _, _ = make(summarize=boom)
    assert (await s.report(3)) == {"ok": False, "error": "report failed", "days": 3}


# ------------------------------------------------------------- assembly ---

class FakeSupabase:
    def __init__(self):
        self.calls = []

    async def select_many(self, table, select="*", filters=None, order=None, limit=None,
                          offset=None):
        self.calls.append((table, filters))
        if table == "simmer_engine_settings":
            return [{"section": "path_a_listen", "settings": {"enabled": False}}]
        return []


async def test_build_listen_never_raises_and_reads_settings_via_supabase():
    sb = FakeSupabase()
    s = svc_mod.build_listen(SimpleNamespace(), object(), may_act=lambda: True, supabase=sb)
    assert isinstance(s, ListenService) and s.parts.router is not None
    await s.step()
    assert ("simmer_engine_settings", {"section": "eq.path_a_listen"}) in sb.calls
    assert s.settings_source == "db" and not s.active
    await s.shutdown()


async def test_build_listen_assembles_every_real_part():
    s = svc_mod.build_listen(SimpleNamespace(gemini_api_key="", openai_api_key="",
                                             openrouter_api_key="", alpaca_key_id="",
                                             alpaca_secret_key="", x_api_key="", x_api_secret="",
                                             x_bearer_token=""),
                             object(), may_act=lambda: False, supabase=FakeSupabase())
    p = s.parts
    assert sorted(p.listeners) == ["benzinga", "edgar", "options_flow", "tape", "wires", "x"]
    assert type(p.router).__name__ == "Router"
    assert p.llm is not None and p.make_analyst is not None
    assert "options" in p.background and len(p.stoppers) == 1 and len(p.target_sinks) == 1
    assert p.source_map_tick is not None and p.summarize is not None
    a = p.make_analyst("NVDA", "Nvidia")
    assert type(a).__name__ == "TickerAnalyst" and a.company == "Nvidia"
    assert isinstance(p.summarize([]), dict)
