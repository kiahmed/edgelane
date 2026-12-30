"""ListenService (spec §18): lease, settings, tickers, registry, flow, read API — all fakes."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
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


# ------------------------------------------ the AI budget is used up: one email ---
class BudgetLLM:
    """What the service asks of the AI client: today's first refused read, or None."""
    def __init__(self, refused=True, cap=5.0, priority="normal"):
        self.r = {"day": date(2026, 12, 22), "cap": cap, "priority": priority,
                  "spent": 4.5, "count": 1} if refused else None

    def budget_refusal(self, now=None):
        return dict(self.r) if self.r else None

    def health(self):
        return {"state": "capped" if self.r else "up"}


def mailer(answer=True):
    sent, box = [], [answer]

    async def notify(subject, detail):
        sent.append((subject, detail))
        return box[0]
    return notify, sent, box


async def test_a_refused_read_mails_the_admin_once_a_day():
    notify, sent, _ = mailer()
    llm = BudgetLLM(refused=False)
    s, state, _ = make(llm=llm, notify_admin=notify)
    await s.step(); await tick()
    assert sent == []                                   # nothing refused: nothing
    llm.r = BudgetLLM().r
    for _ in range(3):
        await s.step(); await tick()
    assert len(sent) == 1                               # once, not on every tick
    subject, body = sent[0]
    assert subject == "Simmer news: today's AI budget is used up"
    assert "$4.50 of $5.00" in body and "midnight New York time" in body
    assert "last 10 %" in body                          # reads stop at 90 %: said so
    # the owner raises the limit and it is used up again the same day → told again
    llm.r = {**llm.r, "cap": 8.0, "spent": 7.2}
    state.t = 10_000.0
    await s.step(); await tick()
    assert len(sent) == 2 and "$7.20 of $8.00" in sent[1][1]
    # the next day
    llm.r = {**llm.r, "day": date(2026, 12, 23)}
    state.t = 20_000.0
    await s.step(); await tick()
    assert len(sent) == 3


async def test_the_whole_budget_gone_says_every_read_is_refused():
    notify, sent, _ = mailer()
    s, _, _ = make(llm=BudgetLLM(priority="breaking"), notify_admin=notify)
    await s.step(); await tick()
    assert "Headline reads and news searches are refused" in sent[0][1]
    assert "last 10 %" not in sent[0][1] and "Every" not in sent[0][1]


async def test_a_budget_mail_that_did_not_go_out_waits_then_tries_again():
    notify, sent, box = mailer(answer=False)
    s, state, _ = make(llm=BudgetLLM(), notify_admin=notify)
    for _ in range(4):
        await s.step(); await tick()
    assert len(sent) == 1                               # not every tick: it waits
    state.t = svc_mod.BUDGET_MAIL_RETRY_S + 1
    await s.step(); await tick()
    assert len(sent) == 2
    box[0] = True
    state.t = 2 * svc_mod.BUDGET_MAIL_RETRY_S + 2
    await s.step(); await tick()
    state.t = 4 * svc_mod.BUDGET_MAIL_RETRY_S
    await s.step(); await tick()
    assert len(sent) == 3                               # it went out: no more


# ------------------------------- a listener that hears nothing: one email (owner) ---
class SickListener(FakeListener):
    def __init__(self, name, state="up", detail=""):
        super().__init__(name)
        self.h = {"state": state, "detail": detail}

    def health(self) -> dict:
        return dict(self.h)


async def test_a_rejected_key_mails_the_admin_at_once_and_once_a_day():
    """Owner, 2026-12-29: Alpaca refused the key and nobody knew for 75 minutes."""
    notify, sent, _ = mailer()
    bz = SickListener("benzinga")
    s, state, _ = make(listeners={"benzinga": bz, "x": SickListener("x")}, notify_admin=notify)
    await s.step(); await tick()
    assert sent == [] and s.window_open                 # everything up: nothing
    bz.h = {"state": "key_rejected", "detail": "Alpaca rejected the key (402 auth failed)"}
    for _ in range(3):
        await s.step(); await tick()
    assert len(sent) == 1                               # at once, and not on every tick
    subject, body = sent[0]
    assert subject == "Simmer news: the Benzinga listener had its key rejected"
    assert "Alpaca rejected the key (402 auth failed)" in body and "new key" in body
    assert "nothing from this source is heard" in body
    # it comes back and is refused again the same day: not mailed twice
    bz.h = {"state": "up"}
    await s.step(); await tick()
    bz.h = {"state": "key_rejected", "detail": "again"}
    state.t = 5_000.0
    await s.step(); await tick()
    assert len(sent) == 1


async def test_a_listener_that_is_down_is_mailed_only_after_five_minutes_not_up():
    notify, sent, _ = mailer()
    x = SickListener("x", "down", "stream: 503 — retry in 8s")
    s, state, _ = make(listeners={"x": x}, notify_admin=notify)
    await s.step(); await tick()
    state.t = svc_mod.SOURCE_DOWN_GRACE_S - 1
    x.h = {"state": "starting", "detail": "connecting"}  # a reconnect try is not "up"
    await s.step(); await tick()
    x.h = {"state": "down", "detail": "stream: 503 — retry in 16s"}
    await s.step(); await tick()
    assert sent == []                                   # a reconnect is routine
    state.t = svc_mod.SOURCE_DOWN_GRACE_S + 1
    await s.step(); await tick()
    assert len(sent) == 1 and sent[0][0] == "Simmer news: the X listener is down"
    assert "not up for 5 min" in sent[0][1] and "503" in sent[0][1]
    # up again, then down briefly: the five minutes start over, and today's mail is out
    x.h = {"state": "up"}
    await s.step(); await tick()
    x.h = {"state": "down", "detail": "x"}
    state.t += 10
    await s.step(); await tick()
    assert len(sent) == 1
    # a different fault on the same listener is its own mail
    x.h = {"state": "no_credit", "detail": "X: 402"}
    await s.step(); await tick()
    assert len(sent) == 2 and sent[1][0] == "Simmer news: the X listener is out of credit"


async def test_a_source_mail_waits_and_retries_and_never_fires_for_off_or_closed():
    notify, sent, box = mailer(answer=False)
    x = SickListener("x", "no_key", "no X credentials")
    s, state, _ = make(listeners={"x": x}, notify_admin=notify)
    for _ in range(3):
        await s.step(); await tick()
    assert len(sent) == 1 and sent[0][0] == "Simmer news: the X listener has no key"
    box[0] = True
    state.t = svc_mod.SOURCE_MAIL_RETRY_S + 1
    await s.step(); await tick()
    state.t = 3 * svc_mod.SOURCE_MAIL_RETRY_S
    await s.step(); await tick()
    assert len(sent) == 2                               # it went out: no more today

    # another engine owns the listeners; or listening is switched off: not a fault
    for kw in ({"held": False}, {"settings": replace(ON, enabled=False)}):
        notify2, sent2, _ = mailer()
        s2, _, _ = make(listeners={"x": SickListener("x", "key_rejected")},
                        notify_admin=notify2, **kw)
        await s2.step(); await tick()
        assert sent2 == []

    async def boom(subject, detail):
        raise RuntimeError("smtp")

    s3, _, _ = make(listeners={"x": SickListener("x", "key_rejected")}, notify_admin=boom)
    await s3.step(); await tick()                       # a broken mailer breaks no tick
    assert any("source_mail" in str(e) for e in s3.errors) or s3.last_error


async def test_the_budget_mail_never_holds_or_breaks_a_tick():
    notify, sent, _ = mailer()
    s, _, _ = make(held=False, llm=BudgetLLM(), notify_admin=notify)
    await s.step(); await tick()
    assert sent == []                                   # another engine owns the listeners

    gate = asyncio.Event()

    async def slow(subject, detail):
        await gate.wait()                               # a mail server that hangs
        return True

    s2, _, _ = make(llm=BudgetLLM(), notify_admin=slow)
    await asyncio.wait_for(s2.step(), 1.0)              # the tick does not wait for it
    await asyncio.wait_for(s2.step(), 1.0)
    gate.set(); await tick()

    async def boom(subject, detail):
        raise RuntimeError("smtp down")

    s3, _, _ = make(llm=BudgetLLM(), notify_admin=boom)
    await s3.step(); await tick()                       # contained
    s4, _, _ = make(llm=BudgetLLM())                    # no mail hook wired: nothing
    await s4.step()
    s5, _, _ = make(llm=SimpleNamespace(health=lambda: {}), notify_admin=notify)
    await s5.step()                                     # an AI client without the fact


async def test_the_admin_mail_goes_to_the_support_inbox_and_not_through_the_shared_limit(monkeypatch):
    from app import emailer
    got = []

    async def send_email(to, subject, html, **kw):
        got.append((to, subject, html, kw))
        return True

    async def never(*a, **kw):
        raise AssertionError("the shared hourly admin limiter must not be used")

    monkeypatch.setattr(emailer, "send_email", send_email)
    monkeypatch.setattr(emailer, "notify_admin", never)
    send = svc_mod._admin_notice(SimpleNamespace(support_email="ops@example.com",
                                                     simmer_alert_from_email="alerts@example.com"))
    assert await send("Subject", "a <b> & c") is True
    assert got == [("ops@example.com", "[admin] Subject", "<pre>a &lt;b&gt; &amp; c</pre>",
                    {"from_email": "alerts@example.com"})]
    none = svc_mod._admin_notice(SimpleNamespace(support_email=""))
    assert await none("Subject", "x") is False and len(got) == 1


# ------------------------------------------ pending stories (§18.32, stage 1) ---

class FakePending:
    def __init__(self):
        self.ticks = 0
        self.broken = False

    async def tick(self):
        self.ticks += 1

    def view(self, t):
        if self.broken:
            raise RuntimeError("x")
        return {"stories": [{"id": "a", "text": f"note for {t}"}], "lookup": None,
                "enabled": True, "loaded": True, "checks_from": None}

    def due_soon(self):
        return ["NVDA"]

    def health(self):
        return {"state": "up", "lookups_today": 1}


async def test_the_pending_part_is_ticked_while_the_lease_is_held_and_shown_on_the_admin_views():
    p = FakePending()
    s, state, _ = make(pending=p)
    await s.step(); await tick()
    assert p.ticks == 1                                 # its own task; it paces itself
    assert s.snapshot()["pending"] == {"state": "up", "lookups_today": 1, "due_soon": ["NVDA"]}
    d = await s.ticker_detail("NVDA")
    assert d["pending"]["stories"][0]["text"] == "note for NVDA"
    p.broken = True                                     # a fault here never breaks the panel
    assert (await s.ticker_detail("NVDA"))["pending"] is None
    # not held: this engine does not run it
    q = FakePending()
    s2, _, _ = make(held=False, pending=q)
    await s2.step(); await tick()
    assert q.ticks == 0
    # not built: the views say so with null, nothing else changes
    s3, _, _ = make()
    await s3.step(); await tick()
    assert s3.snapshot()["pending"] is None and (await s3.ticker_detail("NVDA"))["pending"] is None


# ------------------------------------------ the test rule's bar (§18.35, part a) ---

class FakePromotion:
    def __init__(self):
        self.ticks = 0
        self.seen: list[dict] = []

    async def tick(self):
        self.ticks += 1

    def status(self, **kw):
        self.seen.append(kw)
        return {"state": "test", "faults": []}


async def test_the_promotion_count_is_ticked_while_held_and_told_which_series_are_on():
    p = FakePromotion()
    s, state, _ = make(promotion=p)
    await s.step(); await tick()
    assert p.ticks == 1
    assert s.snapshot()["promotion"] == {"state": "test", "faults": []}
    # neither ledger the bar counts is built in this fixture: both are said, with the reason
    # … and so is the book a rule that passed would write to (§18.35 c)
    assert p.seen[-1]["warnings"] == [] and len(p.seen[-1]["series"]) == 3
    assert all("its moves are not counted" in x for x in p.seen[-1]["series"][:2])
    assert p.seen[-1]["series"][2] == "the confirmed-move book is not running: no signal can be booked"
    health = SimpleNamespace(health=lambda: {"open": 0})
    assert s._bar_series("test ledger", health, True) is None
    assert s._bar_series("test ledger", health, False) == \
        "the test ledger is switched off: its moves are not counted"
    assert s._bar_series("test ledger", None, True) == \
        "the test ledger is not running: its moves are not counted"
    assert s._bar_series("weak-reason trial", SimpleNamespace(health=lambda: {"open": None}), True) == \
        "the weak-reason trial's stored trades could not be read"
    bad = SimpleNamespace(health=lambda: {"open": 0, "ledger": "failed", "unsaved": 0})
    assert s._bar_series("test ledger", bad, True) == "the test ledger's stored trades could not be read"
    for ledger in ("ok", "unread"):                       # not read yet is not a fault
        ok = SimpleNamespace(health=lambda: {"open": 0, "ledger": ledger, "unsaved": 0})   # noqa: B023
        assert s._bar_series("test ledger", ok, True) is None
    one = SimpleNamespace(health=lambda: {"open": 0, "ledger": "ok", "unsaved": 1})
    assert s._bar_series("test ledger", one, True) == \
        "the test ledger has 1 trade it could not save: missing from the count"
    # trades a ledger of the bar could not save: counted, and "not known" is not zero
    assert s._bar_unsaved() == 0                          # neither ledger is built here
    s.parts.test_trader = one
    s.parts.trial_traders = {"weak_reason": SimpleNamespace(health=lambda: {"unsaved": 2}),
                             "window": SimpleNamespace(health=lambda: {"unsaved": 9})}
    assert s._bar_unsaved() == 3                          # the other trial labels are not the bar's
    s.parts.test_trader = SimpleNamespace(health=lambda: 1 / 0)
    assert s._bar_unsaved() == 3
    s.parts.test_trader, s.parts.trial_traders = None, {}
    # which settings the count may trust
    s.settings_source, s.warnings = "db", []
    assert s._bar_settings_state() == "ok"
    s.warnings = ["trial.zzz: unknown key ignored", "promotion.auto: not a bool ('x') — held"]
    assert s._bar_settings_state() == "promotion"
    s.warnings = ["path_a_listen: not valid JSON — fail closed"]
    assert s._bar_settings_state() == "error"
    s.settings_source, s.warnings = "error", []
    assert s._bar_settings_state() == "error"
    s.settings_source = "none"                            # not read yet
    assert s._bar_settings_state() == "error"
    # not held: not run here; not built: null
    q = FakePromotion()
    s2, _, _ = make(held=False, promotion=q)
    await s2.step(); await tick()
    assert q.ticks == 0
    s3, _, _ = make()
    assert s3.snapshot()["promotion"] is None


# ------------------------------ a restart does not empty a ticker's day (2026-12-30) --

class SavedState:
    """ticker_state.TickerState as the service uses it for the pages: the day's saved
    story lines, read once."""

    def __init__(self, story=None, fail=False):
        self.story, self.fail, self.loads, self.day = story or {}, fail, 0, None

    async def load_saved(self, day):
        self.loads += 1
        if self.fail:
            return False
        self.day = day
        return True

    def saved_story(self, ticker, day):
        return None if self.day != day else list(self.story.get(ticker, []))


MORNING = {"at": "2026-12-22T14:32:00+00:00", "item_id": "m1", "platform": "benzinga",
           "gist": "price target raised", "direction": "up", "materiality": 0.7, "live": True}


async def test_a_restart_does_not_empty_a_tickers_day():
    """ANT, 2026-12-30: two restarts in the morning; from the first item heard after
    them the panel showed only what came since — the morning's rows and its story line
    were in the database and nowhere on the page."""
    store = FakeStore()
    store.item_rows = [{"id": "m1", "ticker": "NVDA", "heard_at": "2026-12-22T14:33:00+00:00"},
                       {"id": "m0", "ticker": "NVDA", "heard_at": "2026-12-22T12:49:00+00:00"},
                       {"id": "n1", "ticker": "NVDA", "heard_at": "2026-12-22T14:58:00+00:00",
                        "outcome": "pending"}]
    st = SavedState({"NVDA": [MORNING]})
    s, clock, _ = make(store=store, state=st)
    await s.step()
    new_line = {"at": "2026-12-22T14:58:00+00:00", "item_id": "n1", "gist": "new", "live": True}
    snap = {"day": "2026-12-22", "story": [new_line], "counts": {"unconfirmed": 1},
            "items": [{"id": "n1", "ticker": "NVDA", "heard_at": "2026-12-22T14:58:00+00:00",
                       "outcome": "unconfirmed"}]}
    s._analyst_snapshot = lambda t: dict(snap) if t == "NVDA" else None
    # before the saved rows were read: the analyst's lines alone, nothing invented
    heard = {**new_line, "outcome": "unconfirmed", "stopped": None}   # + what became of it
    assert s.snapshot()["tickers"]["NVDA"]["story"] == [heard]
    d = await s.ticker_detail("NVDA")
    assert [r["id"] for r in d["items"]] == ["n1", "m1", "m0"]            # newest first
    assert d["items"][0]["outcome"] == "unconfirmed"                      # memory's row wins
    assert d["story"] == [{**MORNING, "live": False, "carried": True}, heard]
    assert "outcome" not in new_line                  # the analyst's own line is not changed
    # the ticker's chip reads the same story
    assert s.snapshot()["tickers"]["NVDA"]["story"] == d["story"]
    # a panel that is polled does not read the database on every look …
    calls = len(store.item_calls)
    await s.ticker_detail("NVDA")
    await s.ticker_detail("NVDA")
    assert len(store.item_calls) == calls and st.loads >= 1
    # … but nothing it shows is older than a minute: a row stored since is picked up
    store.item_rows = store.item_rows + [{"id": "n2", "ticker": "NVDA",
                                          "heard_at": "2026-12-22T14:59:30+00:00"}]
    clock.t = svc_mod.STORED_ITEMS_HOLD_S + 1
    assert [r["id"] for r in (await s.ticker_detail("NVDA"))["items"]] == ["n2", "n1", "m1", "m0"]
    assert len(store.item_calls) == calls + 1
    # a line this process tracks itself is its own: never marked carried
    snap["story"] = [{**MORNING, "live": True, "gist": "price target raised (ours)"}, new_line]
    assert [(x["item_id"], x.get("carried"), x["live"]) for x in (await s.ticker_detail("NVDA"))["story"]] == [
        ("m1", None, True), ("n1", None, True)]


async def test_stored_rows_that_cannot_be_read_are_tried_again_and_nothing_is_lost():
    store = FakeStore()
    store.item_rows = None                                               # the read failed
    st = SavedState({"NVDA": [MORNING]}, fail=True)
    s, _, _ = make(store=store, state=st)
    await s.step()
    snap = {"day": "2026-12-22", "story": [], "items": [{"id": "n1", "heard_at": "2026-12-22T14:58:00+00:00"}]}
    s._analyst_snapshot = lambda t: dict(snap) if t == "NVDA" else None
    d = await s.ticker_detail("NVDA")
    assert [r["id"] for r in d["items"]] == ["n1"] and d["story"] == []
    store.item_rows = [{"id": "m1", "heard_at": "2026-12-22T14:33:00+00:00"}]
    st.fail = False
    d = await s.ticker_detail("NVDA")
    assert [r["id"] for r in d["items"]] == ["n1", "m1"]
    assert d["story"] == [{**MORNING, "live": False, "carried": True}]
    # yesterday's analyst day is not mixed with today's saved lines
    snap["day"] = "2026-12-21"
    snap["story"] = [{"item_id": "y", "gist": "yesterday"}]
    assert (await s.ticker_detail("NVDA"))["story"] == [{"item_id": "y", "gist": "yesterday"}]


async def test_a_pane_opened_in_the_morning_still_shows_the_whole_day_after_the_close():
    """Review 2026-12-30: the stored rows were read once a day and kept. The evening's
    reset empties every analyst — a pane first opened at 09:00 then showed only what
    was stored by 09:00, and a row the closeout closed kept its old "pending"."""
    store = FakeStore()
    store.item_rows = [{"id": "a", "heard_at": "2026-12-22T13:00:00+00:00", "outcome": "pending"}]
    st = SavedState({"NVDA": [MORNING]})
    s, clock, _ = make(store=store, state=st)
    await s.step()
    snap = {"day": "2026-12-22", "story": [dict(MORNING)],
            "items": [{"id": "a", "heard_at": "2026-12-22T13:00:00+00:00", "outcome": "pending"}]}
    s._analyst_snapshot = lambda t: dict(snap) if t == "NVDA" else None
    assert [r["id"] for r in (await s.ticker_detail("NVDA"))["items"]] == ["a"]
    # the day goes on: b and c are stored, the closeout closes a, the evening empties memory
    store.item_rows = [{"id": "c", "heard_at": "2026-12-22T19:00:00+00:00", "outcome": "unconfirmed"},
                       {"id": "b", "heard_at": "2026-12-22T16:00:00+00:00", "outcome": "unconfirmed"},
                       {"id": "a", "heard_at": "2026-12-22T13:00:00+00:00", "outcome": "unconfirmed"}]
    s._reset_day(drop_on_demand=True)
    snap["items"], snap["story"] = [], []
    d = await s.ticker_detail("NVDA")                                     # no time has passed
    assert [(r["id"], r["outcome"]) for r in d["items"]] == [
        ("c", "unconfirmed"), ("b", "unconfirmed"), ("a", "unconfirmed")]
    # the day's line is still listed — as "from earlier today", nothing was restarted
    assert d["story"] == [{**MORNING, "live": False, "carried": True}]
    # with nothing in memory every look reads the store: nothing can go stale
    calls = len(store.item_calls)
    await s.ticker_detail("NVDA")
    assert len(store.item_calls) == calls + 1


async def test_a_ticker_taken_off_the_list_and_put_back_shows_its_whole_day():
    store = FakeStore()
    store.item_rows = [{"id": "a", "heard_at": "2026-12-22T13:00:00+00:00"}]
    s, state, analysts = make(store=store, state=SavedState())
    await s.step()
    snap = {"day": "2026-12-22", "story": [], "items": [{"id": "a", "heard_at": "2026-12-22T13:00:00+00:00"}]}
    s._analyst_snapshot = lambda t: dict(snap) if t == "NVDA" else None
    assert [r["id"] for r in (await s.ticker_detail("NVDA"))["items"]] == ["a"]
    assert "NVDA" in s._stored_items
    # taken off the watch list: its analyst is dropped, and with it the rows held for it
    state.watch = [{"symbol": "TSLA", "active": True}]
    s.request_refresh()
    await s.step()
    assert "NVDA" not in s.analysts and "NVDA" not in s._stored_items
    # put back: b and c were stored meanwhile; the new analyst holds only d
    state.watch = WATCH
    s.request_refresh()
    await s.step()
    store.item_rows = [{"id": "d", "heard_at": "2026-12-22T14:50:00+00:00"},
                       {"id": "c", "heard_at": "2026-12-22T14:20:00+00:00"},
                       {"id": "b", "heard_at": "2026-12-22T14:10:00+00:00"},
                       {"id": "a", "heard_at": "2026-12-22T13:00:00+00:00"}]
    snap["items"] = [{"id": "d", "heard_at": "2026-12-22T14:50:00+00:00"}]
    assert [r["id"] for r in (await s.ticker_detail("NVDA"))["items"]] == ["d", "c", "b", "a"]


# ------------------------------------- what became of a headline (2026-12-30) ---

def test_what_became_of_an_item_is_its_outcome_and_the_first_check_it_failed():
    from app.path_a.listen.models import result_of
    steps = [{"name": "filter", "ok": True}, {"name": "verdict", "ok": True},
             {"name": "stock", "ok": False}, {"name": "decision", "ok": False}]
    assert result_of("unconfirmed", steps) == {"outcome": "unconfirmed", "stopped": "stock"}
    # the engine's own step objects read the same; a step not judged (ok None) is no failure
    assert result_of("would_trade", [SimpleNamespace(name="stock", ok=True),
                                     SimpleNamespace(name="trial", ok=None)]) == {
        "outcome": "would_trade", "stopped": None}
    assert result_of(None, None) == {"outcome": None, "stopped": None}
    assert result_of("weak", [{"name": "verdict", "ok": False}, "junk"])["stopped"] == "verdict"
    # stored as "unconfirmed", but the stock never had its chance: told apart, as the
    # row's own label does (review 2026-12-30: both read "not confirmed")
    assert result_of("unconfirmed", [{"name": "verdict", "ok": True}, {
        "name": "decision", "ok": False, "data": {"cut_by_close": True}}]) == {
        "outcome": "cut_off", "stopped": "decision"}
    assert result_of("unconfirmed", [SimpleNamespace(
        name="stock", ok=None, reason="session ended: the market is shut", data={})]) == {
        "outcome": "session_ended", "stopped": None}
    # only "unconfirmed" is split
    assert result_of("would_trade", [{"name": "decision", "ok": True,
                                      "data": {"cut_by_close": True}}])["outcome"] == "would_trade"


async def test_a_story_line_says_what_became_of_its_headline_and_claims_nothing_it_cannot_know():
    """Owner, 2026-12-30: a headline read as "up" showed a green arrow though the stock
    had not followed. A story line now carries its item's result; a line whose item is
    not at hand carries none (the page then says only what the headline says)."""
    store = FakeStore()
    store.item_rows = [{"id": "m1", "heard_at": "2026-12-22T14:32:05+00:00", "outcome": "unconfirmed",
                        "steps": [{"name": "verdict", "ok": True}, {"name": "stock", "ok": False}]}]
    st = SavedState({"NVDA": [MORNING, {**MORNING, "item_id": "gone", "gist": "an older line"}]})
    s, _, _ = make(store=store, state=st)
    await s.step()
    mine = {"at": "2026-12-22T14:58:00+00:00", "item_id": "n1", "platform": "x",
            "gist": "new deal", "direction": "up", "materiality": 0.8, "live": True}
    snap = {"day": "2026-12-22", "story": [mine],
            "items": [{"id": "n1", "heard_at": "2026-12-22T14:58:01+00:00", "outcome": "would_trade",
                       "steps": [{"name": "stock", "ok": True}, {"name": "options", "ok": True}]}]}
    s._analyst_snapshot = lambda t: dict(snap) if t == "NVDA" else None
    d = await s.ticker_detail("NVDA")
    by = {x["item_id"]: x for x in d["story"]}
    assert (by["n1"]["outcome"], by["n1"]["stopped"]) == ("would_trade", None)
    # a line from before the restart: its row was stored, so its result is known too
    assert (by["m1"]["outcome"], by["m1"]["stopped"], by["m1"]["carried"]) == ("unconfirmed", "stock", True)
    # no row for it anywhere: no result, not a guessed one
    assert "outcome" not in by["gone"] and "stopped" not in by["gone"]
    # the analyst's own line object is not changed (it is what gets saved)
    assert "outcome" not in mine


class DeskOf:
    def __init__(self, items):
        self.items = items

    def snapshot(self):
        return {"items": self.items, "counts": {"items_today": len(self.items)}}


def test_the_desk_says_what_became_of_a_post_at_each_ticker_it_named():
    from app.path_a.listen.models import flow_id
    recs = [{"ticker": "NVDA", "direction": "up", "routed": True, "reason": "sent to analyst"},
            {"ticker": "SMH", "direction": "up", "routed": True, "reason": "sent to analyst"},
            {"ticker": "AMD", "direction": "up", "routed": False, "reason": "on-demand cap for this post"}]
    item = {"id": "d1", "ticker": "$DESK", "platform": "x", "item_key": "tweet-9", "outcome": "routed",
            "steps": [{"name": "judge", "ok": True, "data": {"tickers": [{"ticker": "NVDA"}]}},
                      {"name": "decision", "ok": True, "data": {"tickers": recs}}]}
    s, _, _ = make(desk=DeskOf([item, "junk"]))
    s.analysts["NVDA"] = SimpleNamespace(items=[
        SimpleNamespace(id="other", outcome="would_trade", steps=[]),
        SimpleNamespace(id=flow_id("NVDA", "x", "tweet-9"), outcome="unconfirmed", direction="down",
                        steps=[SimpleNamespace(name="verdict", ok=True),
                               SimpleNamespace(name="stock", ok=False)])])
    out = s.desk_snapshot()["items"]
    assert len(out) == 1
    got = {r["ticker"]: r for r in out[0]["steps"][1]["data"]["tickers"]}
    # the result goes with the direction the TICKER's analyst read (here "down", the
    # desk's was "up"): the page must not put the desk's arrow beside the ticker's result
    assert got["NVDA"]["result"] == {"outcome": "unconfirmed", "stopped": "stock", "direction": "down"}
    assert got["NVDA"]["direction"] == "up"
    # no analyst for it (dropped since), or never handed on: no result, nothing guessed
    assert "result" not in got["SMH"] and "result" not in got["AMD"]
    # the desk's own records are not changed, and the other steps pass through as they are
    assert all("result" not in r for r in recs)
    assert out[0]["steps"][0] is item["steps"][0]
