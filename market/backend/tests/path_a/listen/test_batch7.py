"""Batch 7 — owner, 2026-12-22: the listening window (07:00–16:00 ET, hard stop), the
day's closeout, per-ticker exclude, and no overnight holds."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

from app.path_a.listen import llm as L
from app.path_a.listen import service as svc_mod
from app.path_a.listen.hours import MarketHours
from app.path_a.listen.service import MAX_TICKERS, SESSION_ENDED, ListenService, Parts
from app.path_a.listen.settings import DEFAULTS, parse
from tests.path_a.listen.fakes_analyst import (Clock, FakeLLM, FakeOptions, FakeStore, FakeTape,
                                               et, news, verdict)
from tests.path_a.listen.test_batch4 import Cal
from tests.path_a.listen.test_service import FakeAnalyst, FakeListener, FakeRouter

ON = replace(DEFAULTS, enabled=True)


async def tick(n: int = 5) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


# ---------------------------------------------------------- settings --

def test_window_and_exclude_settings_parse_and_validate():
    s, warn = parse({"enabled": True, "listen_start": "7:05", "listen_end": "15:30",
                     "exclude": ["xom", "NVDA", "xom", "bad ticker", 3]})
    assert (s.listen_start, s.listen_end) == ("07:05", "15:30")
    assert s.exclude == ("NVDA", "XOM") and len([w for w in warn if "exclude" in w]) == 2
    assert (DEFAULTS.listen_start, DEFAULTS.listen_end, DEFAULTS.exclude) == ("07:00", "16:00", ())
    s, warn = parse({"listen_start": "03:00", "listen_end": "21:00"})   # bars don't exist
    assert (s.listen_start, s.listen_end) == ("07:00", "16:00") and len(warn) == 2
    s, warn = parse({"listen_start": "12:00", "listen_end": "10:00"})   # end before start
    assert (s.listen_start, s.listen_end) == ("07:00", "16:00") and "not after" in warn[-1]
    s, _ = parse({"exclude": "XOM"})
    assert s.exclude == ()


# ------------------------------------------------------------- hours --

async def test_listen_window_trading_days_half_day_and_next_start():
    h = MarketHours(Cal())
    await h.prefetch(et(2026, 12, 22, 6))
    assert not h.in_listen_window(et(2026, 12, 22, 6, 59))
    assert h.in_listen_window(et(2026, 12, 22, 7, 0)) and h.in_listen_window(et(2026, 12, 22, 15, 59))
    assert not h.in_listen_window(et(2026, 12, 22, 16, 0))
    assert h.listen_window(et(2026, 12, 24, 9))[1] == et(2026, 12, 24, 13)   # half day
    assert not h.in_listen_window(et(2026, 12, 24, 13, 0))
    assert h.listen_window(et(2026, 12, 25, 9)) is None                      # holiday
    assert h.next_listen_start(et(2026, 12, 22, 6)) == et(2026, 12, 22, 7)
    assert h.next_listen_start(et(2026, 12, 22, 16)) == et(2026, 12, 23, 7)
    assert h.next_listen_start(et(2026, 12, 24, 13)) == et(2026, 12, 28, 7)  # over Christmas
    assert h.next_listen_start(et(2026, 12, 22, 16), "08:15", "15:00") == et(2026, 12, 23, 8, 15)


# ----------------------------------------------------- the service --

class GradeStub:
    def __init__(self):
        self.stops: list[str] = []
        self.open_count = 2

    async def stop(self, status="cut_off"):
        self.stops.append(status)
        self.open_count = 0


class Desk:
    def __init__(self):
        self.calls: list[str] = []

    def start(self):
        self.calls.append("start")

    async def stop(self):
        self.calls.append("stop")

    def tick(self):
        pass

    def reset_day(self):
        self.calls.append("reset")

    def snapshot(self):
        return {"counts": {}}

    def submit(self, item, already=frozenset()):
        self.calls.append("submit")


class DayAnalyst(FakeAnalyst):
    def __init__(self, t, c):
        super().__init__(t, c)
        self.resets = 0

    def reset_day(self):
        self.resets += 1
        self.items.clear()


class Store:
    """The service's store surface used by the window, the closeout and exclude."""

    def __init__(self, pending=None, items=None, closeout=None, prior_done=True,
                 excl_row=None):
        self.pending = list(pending or [])
        self.rows = list(items or [])
        self.closeout_rows = closeout
        self.prior_done = prior_done           # days before 2026-12-22 already closed out
        self.excl_row = excl_row
        self.closeout_days: list = []
        self.closed: list[tuple] = []
        self.saved_closeouts: list[dict] = []
        self.excl: list[str] = []
        self.calls: list[str] = []

    async def sources(self, *, enabled_only=False, ticker=None):
        return []

    async def pending_items(self, since_day, limit=200):
        self.calls.append(f"pending:{since_day.isoformat()}")
        return [r for r in self.pending if r.get("outcome") == "pending"]

    async def close_pending(self, row, reason, at, *, cut_by_close=False):
        self.closed.append((row["id"], reason))
        row["outcome"] = "unconfirmed"
        return True

    async def items(self, **kw):
        return self.rows

    async def closeout_for(self, day):
        self.calls.append("closeout_for")
        if self.closeout_rows is not None:
            return self.closeout_rows
        if self.prior_done and day.isoformat() < "2026-12-22":
            return [{"output": {"prior": True}}]
        if day in self.closeout_days:
            return [{"output": self.saved_closeouts[self.closeout_days.index(day)]}]
        return []

    async def save_closeout(self, day, summary, started, finished):
        self.saved_closeouts.append(summary)
        self.closeout_days.append(day)
        return True

    async def exclude_list(self):
        return None if self.excl_row == "fail" else list(self.excl_row or self.excl)

    async def stage_spend_since(self, ts, like):
        return {"listen\\_%": 1.25, "listen\\_verdict": 0.5}.get(like, 0.0)

    async def x_usage(self, day):
        return {"posts": 6, "lookups": 44}

    async def closeouts(self, since_day, limit=90):
        return [{"detail": {"day": "2026-12-22"}, "output": {"items": 3}}]

    async def set_excluded(self, ticker, excluded):
        self.excl = sorted(set(self.excl) - {ticker} | ({ticker} if excluded else set()))
        return self.excl


def make_svc(clock, *, store=None, watch=("NVDA", "TSLA"), settings=ON, grader=None,
             desk=None, held=True):
    state = SimpleNamespace(held=held, settings=settings, mono=0.0,
                            watch=[{"symbol": t, "active": True} for t in watch])
    analysts: dict = {}

    def make_analyst(t, c):
        a = DayAnalyst(t, c)
        analysts[t] = a
        return a

    async def select_many(table, select="*", filters=None, **kw):
        return state.watch

    async def load_settings():
        return state.settings, [], "db"

    lst = {"x": FakeListener("x"), "benzinga": FakeListener("benzinga")}

    def summarize(rows):
        return {"items": len(rows), "outcomes": {"would_trade": 1, "unconfirmed": 2}}

    parts = Parts(router=FakeRouter(), listeners=lst, make_analyst=make_analyst,
                  hours=MarketHours(Cal()), grader=grader, desk=desk, summarize=summarize,
                  llm=SimpleNamespace(health=lambda: {"state": "up", "detail": "ok"}))
    svc = ListenService(parts=parts, store=store or Store(), may_act=lambda: state.held,
                        select_many=select_many, load_settings=load_settings, clock=clock,
                        sleep=lambda s: asyncio.sleep(0), monotonic=lambda: state.mono,
                        refresh_s=0.0)
    return svc, state, analysts, lst


async def test_window_closes_every_listener_and_keeps_grading_until_closeout():
    clock = Clock(et(2026, 12, 22, 15, 59))
    grader, desk = GradeStub(), Desk()
    svc, state, analysts, lst = make_svc(clock, grader=grader, desk=desk)
    svc.parts.stoppers.append(lambda: grader.stop())
    await svc.step()
    await tick()
    assert svc.active and svc.window_open and lst["x"].runs == 1
    assert svc.snapshot()["window"]["open"] is True
    clock.t = et(2026, 12, 22, 16, 0)
    await svc.step()
    await tick()
    assert not svc.active and lst["x"].cancelled == 1 and lst["benzinga"].cancelled == 1
    assert all(a.stopped == 1 for a in analysts.values()) and desk.calls[-1] == "stop"
    assert grader.stops == []                         # follow-ups finish (price reads)
    snap = svc.snapshot()
    assert snap["listeners"]["x"] == {"state": "closed",
                                      "detail": "closed until Wed Dec 23 07:00 ET"}
    assert snap["llm"]["state"] == "closed" and "no LLM calls" in snap["llm"]["detail"]
    assert snap["window"]["label"] == "closed until Wed Dec 23 07:00 ET"
    assert svc.listener_states() == {"x": "closed", "benzinga": "closed"}
    a, why = await svc.ensure_analyst("XOM")          # no on-demand analyst either
    assert a is None and "closed until" in why
    state.held = False                                # lease lost after the close
    await svc.step()
    assert grader.stops == ["cut_off"]


async def test_window_opens_at_listen_start_fresh_for_the_day():
    clock = Clock(et(2026, 12, 22, 6, 59))
    desk = Desk()
    svc, _, analysts, lst = make_svc(clock, desk=desk)
    await svc.step()
    await tick()
    assert not svc.active and lst["x"].runs == 0
    clock.t = et(2026, 12, 22, 7, 0)
    await svc.step()
    await tick()
    assert svc.active and lst["x"].runs == 1
    assert desk.calls[:2] == ["reset", "start"] and analysts["NVDA"].resets == 1
    svc.active = False                                # a second start the same day
    await svc._apply()
    assert analysts["NVDA"].resets == 1               # … is not a new day


async def test_closeout_runs_once_closes_pending_writes_summary_and_clears_the_day():
    pending = [{"id": "p1", "day": "2026-12-22", "outcome": "pending", "steps": []},
               {"id": "p2", "day": "2026-12-22", "outcome": "pending", "steps": []}]
    rows = [{"id": "p1", "platform": "x", "outcome": "unconfirmed"},
            {"id": "w1", "platform": "benzinga", "outcome": "would_trade"},
            {"id": "d1", "platform": "x", "outcome": "dropped"}]
    store, grader, desk = Store(pending, rows), GradeStub(), Desk()
    clock = Clock(et(2026, 12, 22, 15, 0))
    svc, state, analysts, _ = make_svc(clock, store=store, grader=grader, desk=desk)
    await svc.step()
    await tick()
    a, why = await svc.ensure_analyst("XOM")
    assert a is not None and svc.on_demand == {"XOM": et(2026, 12, 22, 15).date()}
    clock.t = et(2026, 12, 22, 16, 24)
    await svc.step()
    await tick()
    assert store.saved_closeouts == []                # not before end + 25 min
    clock.t = et(2026, 12, 22, 16, 25)
    await svc.step()
    await tick(10)
    assert grader.stops == ["session_ended"]
    assert store.closed == [("p1", SESSION_ENDED), ("p2", SESSION_ENDED)]
    (summary,) = store.saved_closeouts
    assert summary["day"] == "2026-12-22" and summary["items"] == 3
    assert summary["platform_outcomes"] == {"x": {"unconfirmed": 1, "dropped": 1},
                                            "benzinga": {"would_trade": 1}}
    assert summary["llm_usd"]["total"] == 1.25 and summary["llm_usd"]["verdict"] == 0.5
    assert summary["x"] == {"posts": 6, "lookups": 44}
    assert summary["closed_pending"] == 2 and summary["grading_stopped"] == 2
    assert svc.closed_out == et(2026, 12, 22, 16).date()
    assert svc.on_demand == {} and "XOM" not in svc.analysts
    assert analysts["NVDA"].resets >= 1 and desk.calls[-1] == "reset"
    assert svc.snapshot()["last_closeout"]["items"] == 3
    await svc.step()                                  # once per day
    await tick(10)
    assert len(store.saved_closeouts) == 1 and len(grader.stops) == 1
    rep = await svc.report(5)
    assert rep["closeouts"] == [{"day": "2026-12-22", "items": 3}]


async def test_closeout_after_a_restart_is_not_written_twice():
    store = Store(closeout=[{"output": {"items": 9}}])
    grader = GradeStub()
    svc, _, _, _ = make_svc(Clock(et(2026, 12, 22, 18, 0)), store=store, grader=grader)
    await svc.step()
    await tick(10)
    assert store.saved_closeouts == [] and grader.stops == []
    assert svc.closed_out == et(2026, 12, 22, 18).date() and svc.last_closeout == {"items": 9}


async def test_no_closeout_on_a_holiday_or_when_listening_is_off():
    store = Store()
    svc, _, _, _ = make_svc(Clock(et(2026, 12, 25, 18, 0)), store=store)
    await svc.step()
    await tick(10)
    # Christmas has no window: only the last trading day (the Dec 24 half day) is due
    assert [x["day"] for x in store.saved_closeouts] == ["2026-12-24"]
    store2 = Store()
    svc2, _, _, _ = make_svc(Clock(et(2026, 12, 22, 18, 0)), store=store2,
                             settings=replace(ON, enabled=False))
    await svc2.step()
    await tick(10)
    assert "closeout_for" not in store2.calls


async def test_start_closes_stale_pending_and_old_holds_only():
    rows = [{"id": "old", "day": "2026-12-21", "outcome": "pending", "steps": []},
            {"id": "hold", "day": "2026-12-22", "outcome": "pending",
             "steps": [{"name": "stock", "ok": None, "reason": "pending_open",
                        "data": {"pending_open": "2026-12-22T09:00:00+00:00"}}]},
            {"id": "live", "day": "2026-12-22", "outcome": "pending", "steps": []}]
    store = Store(rows)
    svc, _, _, _ = make_svc(Clock(et(2026, 12, 22, 7, 1)), store=store)
    await svc.step()
    await tick(10)
    assert [c[0] for c in store.closed] == ["old", "hold"]
    assert all(reason == SESSION_ENDED for _, reason in store.closed)


# ------------------------------------------------------- the analyst --

async def test_analyst_outside_the_window_hears_nothing():
    from app.path_a.listen.analyst import AnalystDeps, TickerAnalyst
    clock = Clock(et(2026, 12, 22, 16, 1))
    llm, store = FakeLLM(verdict(), verdict()), FakeStore()
    deps = AnalystDeps(settings=lambda: DEFAULTS, llm=llm, tape=FakeTape(),
                       options=FakeOptions(), store=store, clock=clock, sleep=clock.sleep,
                       in_window=lambda now: False)
    a = TickerAnalyst("NVDA", "Nvidia", deps)
    f = await a.process(news("Nvidia downgraded", clock.t, published=clock.t))
    assert f.outcome == "dropped" and llm.calls == [] and store.saved == []
    assert a.counters["outside_window"] == 1 and not a.items


async def test_analyst_reset_day_forgets_everything():
    from app.path_a.listen.analyst import AnalystDeps, TickerAnalyst
    clock = Clock(et(2026, 12, 22, 12, 0))
    deps = AnalystDeps(settings=lambda: DEFAULTS, llm=FakeLLM(verdict(materiality=0.1)),
                       tape=FakeTape(), options=FakeOptions(), store=FakeStore(), clock=clock,
                       sleep=clock.sleep)
    a = TickerAnalyst("NVDA", "Nvidia", deps)
    await a.process(news("Nvidia news", clock.t, published=clock.t))
    a.submit(news("queued", clock.t, published=clock.t, key="q"))
    assert a.items and a.counters and a.queue.qsize() == 1
    assert a.reset_day() == 1
    assert not a.items and a.counters == {} and a.queue.qsize() == 0 and not a.story.lines


# ------------------------------------------------------------ the LLM --

async def test_llm_sends_nothing_outside_the_window():
    from tests.path_a.listen.test_llm import GOOD, FakePost, NOW, _gem, item, ok, settings
    post = FakePost([ok(GOOD)] * 5)
    open_ = [False]
    llm = L.TieredLLM(settings=settings, openrouter_key="k", gemini=_gem(GOOD), post=post,
                      fetch_time=None, clock=lambda: NOW, monotonic=lambda: 0.0,
                      window_open=lambda: open_[0])
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and L.CLOSED in step.reason
    v, step = await llm.verdict("RKLB", "Rocket Lab", item(), [], [], NOW)
    assert v is None and L.CLOSED in step.reason
    data, err, *_ = await llm.desk_json("*", "s", "u", {}, stage="listen_desk")
    assert data is None and err == L.CLOSED
    data, err, cost, _ = await llm.grounded_json("RKLB", "p", lambda t, g: t, {},
                                                 stage="listen_source_map_grounded")
    assert data is None and err == L.CLOSED and cost == 0.0
    assert post.bodies == [] and llm.calls_today == 0 and llm.refused_closed >= 4
    open_[0] = True
    v, _ = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is not None and len(post.bodies) == 1


# ---------------------------------------------- grading after the close --

async def test_grading_follow_ups_read_prices_after_the_close():
    from app.path_a.listen.grading import Grader
    from app.path_a.listen.service import build_grader
    from tests.path_a.listen.fakes_analyst import bar
    clock = Clock(et(2026, 12, 22, 15, 59))
    reads: list[str] = []

    class Tape(FakeTape):
        async def refresh_bars(self, t):
            reads.append(t)
            return True
    tape = Tape({"NVDA": [bar(et(2026, 12, 22, 15, 58), 100.0, 1000)]})
    open_ = [True]
    g = build_grader(tape, FakeStore(), lambda: DEFAULTS, lambda: open_[0])
    assert isinstance(g, Grader)
    await g._refresh("NVDA")
    assert reads == []                                # the poller is still running
    open_[0] = False
    await g._refresh("NVDA")
    assert reads == ["NVDA"]
    g2 = Grader(tape, FakeStore(), settings=lambda: DEFAULTS, clock=clock, sleep=clock.sleep,
                follow_ups=(1, 3), fresh_bars=tape.refresh_bars)
    from app.path_a.listen.models import FlowItem
    f = FlowItem(id="i", ticker="NVDA", day=clock.t.date(),
                 item=news("Nvidia news", clock.t, published=clock.t))
    await g2.follow(f)
    assert reads == ["NVDA", "NVDA", "NVDA"] and set(f.grading["px"]) == {"1", "3"}
    await g2.stop("session_ended")


async def test_tape_refresh_bars_reads_without_emitting():
    from app.path_a.listen.listeners.tape import TapePoller
    from tests.path_a.listen.fakes_analyst import bar
    now = et(2026, 12, 22, 16, 10)

    async def fetch(sym, day):
        return [bar(now - timedelta(minutes=2), 101.0, 50_000)]
    tp = TapePoller(fetch, settings=lambda: DEFAULTS, clock=lambda: now)
    assert await tp.refresh_bars("nvda") is True
    assert tp.last_price("NVDA") == 101.0 and tp._emitted == set()


# ------------------------------------------------------------- exclude --

async def test_excluded_tickers_are_never_watched_and_the_cap_counts_after():
    watch = [f"T{i:02d}" for i in range(MAX_TICKERS)] + ["XOM"]
    svc, _, analysts, _ = make_svc(Clock(et(2026, 12, 22, 12)), watch=watch,
                                   settings=replace(ON, exclude=("T00",)))
    await svc.step()
    await tick()
    assert "T00" not in svc.tickers and "XOM" in svc.tickers
    assert len(svc.tickers) == MAX_TICKERS and svc.dropped_tickers == []
    assert svc.excluded_watched == ["T00"] and "T00" not in svc.targets.symbols
    a, why = await svc.ensure_analyst("T00")
    assert a is None and why.startswith("excluded")
    snap = svc.snapshot()
    assert snap["excluded"] == ["T00"] and snap["excluded_watched"] == ["T00"]


async def test_excluding_an_on_demand_ticker_drops_it():
    svc, state, _, _ = make_svc(Clock(et(2026, 12, 22, 12)))
    await svc.step()
    await tick()
    a, _ = await svc.ensure_analyst("XOM")
    assert a is not None and "XOM" in svc.on_demand
    assert await svc.set_excluded("XOM", True) == ["XOM"]
    state.settings = replace(ON, exclude=("XOM",))
    await svc.step()
    await tick()
    assert "XOM" not in svc.on_demand and "XOM" not in svc.analysts


async def test_store_close_pending_only_touches_pending_rows():
    from app.path_a.listen.store import ListenStore
    writes: list[tuple] = []

    class Client:
        async def update_rows(self, table, filters, values):
            writes.append((table, filters, values))
            return True
    row = {"id": "abc", "steps": [{"name": "filter", "ok": True}]}
    assert await ListenStore(Client()).close_pending(row, SESSION_ENDED, et(2026, 12, 22, 16, 25))
    table, filters, values = writes[0]
    assert table == "pa_listen_items" and filters == {"id": "eq.abc", "outcome": "eq.pending"}
    assert values["outcome"] == "unconfirmed" and values["steps"][-1]["reason"] == SESSION_ENDED
    assert values["steps"][0] == {"name": "filter", "ok": True}


def test_exclude_route(monkeypatch):
    from tests.path_a.listen.test_api import ADMIN_TOKEN, FakeService, client

    class Svc(FakeService):
        def __init__(self):
            super().__init__()
            self.calls: list[tuple] = []
            self.result = ["XOM"]

        async def set_excluded(self, t, excluded):
            self.calls.append((t, excluded))
            return self.result
    import app.config as config
    from app.config import Settings
    monkeypatch.setattr(config, "_cached",
                        Settings(auth_enabled=True, admin_api_token=ADMIN_TOKEN,
                                 simmer_admin_user_ids="owner-1"))
    svc = Svc()
    c, _ = client({"id": "owner-1", "auth": "supabase"}, svc=svc)
    r = c.post("/simmer/path-a/listen/exclude", json={"ticker": "xom", "excluded": True})
    assert r.status_code == 200 and r.json()["exclude"] == ["XOM"]
    assert svc.calls == [("XOM", True)]
    assert c.post("/simmer/path-a/listen/exclude",
                  json={"ticker": "bad one", "excluded": True}).status_code == 422
    assert c.post("/simmer/path-a/listen/exclude",
                  json={"ticker": "*", "excluded": True}).status_code == 422
    svc.result = None
    assert c.post("/simmer/path-a/listen/exclude",
                  json={"ticker": "XOM", "excluded": False}).status_code == 503
    c2, _ = client({"id": "u-9", "auth": "supabase"}, svc=svc)
    assert c2.post("/simmer/path-a/listen/exclude",
                   json={"ticker": "XOM", "excluded": True}).status_code == 403


def test_healthz_shows_the_window_label():
    from app.simmer_boot import _listen_health
    svc = SimpleNamespace(settings=ON, listener_states=lambda: {"x": "closed"},
                          window_info=lambda: {"label": "closed until Wed Dec 23 07:00 ET"})
    out = _listen_health(svc)
    assert out["window"] == "closed until Wed Dec 23 07:00 ET"
    assert out["listeners"] == {"x": "closed"}


# ------------------------------------------------ review of batches 6 + 7 --

class SettingsDB:
    """simmer_engine_settings as PostgREST would keep it: one row per section, an
    upsert on section merges; ``hook`` runs between the exclude read and its write."""

    def __init__(self):
        self.rows = {"path_a_listen": {"section": "path_a_listen",
                                       "settings": {"enabled": True, "exclude": ["AAPL"]}}}
        self.hook = None
        self.fail_read = False

    async def select_many(self, table, select="*", filters=None, **kw):
        assert table == "simmer_engine_settings"
        await asyncio.sleep(0)                         # a real round trip yields
        if self.fail_read:
            return None
        sec = filters["section"].removeprefix("eq.")
        row = self.rows.get(sec)
        out = [dict(row)] if row else []
        if self.hook is not None:
            hook, self.hook = self.hook, None
            await hook()
        return out

    async def upsert_row(self, table, row, on_conflict):
        assert table == "simmer_engine_settings" and on_conflict == "section"
        await asyncio.sleep(0)
        self.rows[row["section"]] = {**self.rows.get(row["section"], {}), **row}
        return True

    async def update_rows(self, table, filters, values):
        raise AssertionError("the exclude write must never PATCH a settings row")


async def test_med1_exclude_write_never_undoes_a_concurrent_kill_switch():
    from app.path_a.listen.store import ListenStore
    db = SettingsDB()

    async def owner_flips_the_kill_switch():
        db.rows["path_a_listen"]["settings"] = {"enabled": False, "exclude": ["AAPL"]}
    db.hook = owner_flips_the_kill_switch              # lands mid read-modify-write
    st = ListenStore(db)
    assert await st.set_excluded("xom", True) == ["XOM"]
    assert db.rows["path_a_listen"]["settings"]["enabled"] is False      # survived
    assert db.rows["path_a_listen_exclude"]["settings"] == {"tickers": ["XOM"]}
    assert await st.set_excluded("NVDA", True) == ["NVDA", "XOM"]
    assert await st.set_excluded("XOM", False) == ["NVDA"]


async def test_med1_concurrent_excludes_in_process_are_not_lost():
    from app.path_a.listen.store import ListenStore
    db = SettingsDB()
    st = ListenStore(db)
    got = await asyncio.gather(*(st.set_excluded(t, True) for t in ("A", "B", "C", "D")))
    assert db.rows["path_a_listen_exclude"]["settings"]["tickers"] == ["A", "B", "C", "D"]
    assert got[-1] == ["A", "B", "C", "D"]


async def test_med1_a_failed_or_malformed_exclude_row_is_never_overwritten():
    from app.path_a.listen.store import ListenStore
    db = SettingsDB()
    st = ListenStore(db)
    assert await st.exclude_list() == []                 # no row yet → empty
    db.rows["path_a_listen_exclude"] = {"section": "path_a_listen_exclude",
                                        "settings": {"tickers": "XOM"}}
    assert await st.exclude_list() is None               # malformed
    assert await st.set_excluded("NVDA", True) is None
    assert db.rows["path_a_listen_exclude"]["settings"] == {"tickers": "XOM"}
    db.fail_read = True
    assert await st.exclude_list() is None


async def test_med1_service_unions_both_lists_and_keeps_the_last_good_row():
    store = Store(excl_row=["XOM"])
    svc, state, _, _ = make_svc(Clock(et(2026, 12, 22, 12)), store=store,
                                watch=("NVDA", "XOM", "AAPL"),
                                settings=replace(ON, exclude=("AAPL",)))
    await svc.step()
    await tick()
    assert svc.excluded == {"XOM", "AAPL"} and set(svc.tickers) == {"NVDA"}
    store.excl_row = "fail"                              # a failed read keeps the last list
    state.mono += 1
    await svc.step()
    await tick()
    assert svc.exclude_row == ("XOM",) and set(svc.tickers) == {"NVDA"}
    assert svc.snapshot()["excluded"] == ["AAPL", "XOM"]


async def test_low2_bulk_reads_page_past_supabase_1000_row_cap():
    from app.path_a.listen.store import ListenStore
    calls: list[tuple] = []

    class Client:
        async def select_many(self, table, select="*", filters=None, order=None, limit=None,
                              offset=None):
            calls.append((limit, offset))
            n = max(0, min(limit, 2345 - offset))
            return [{"id": f"r{offset + i}", "outcome": "pending"} for i in range(n)]
    st = ListenStore(Client())
    rows = await st.pending_items(et(2026, 12, 22, 12).date())
    assert len(rows) == 2345 and calls == [(1000, 0), (1000, 1000), (1000, 2000)]
    calls.clear()
    rows = await st.items(day=et(2026, 12, 22, 12).date(), limit=50_000)
    assert len(rows) == 2345 and len(calls) == 3

    class Failing(Client):
        async def select_many(self, *a, **k):
            if k.get("offset"):
                return None
            return await super().select_many(*a, **k)
    assert await ListenStore(Failing()).pending_items(et(2026, 12, 22, 12).date()) is None


async def test_low3_start_closes_out_a_missed_earlier_day_without_touching_today():
    rows = [{"id": "y1", "day": "2026-12-21", "outcome": "pending", "steps": [],
             "heard_at": et(2026, 12, 21, 11).isoformat()},
            {"id": "t1", "day": "2026-12-22", "outcome": "pending", "steps": [],
             "heard_at": et(2026, 12, 22, 9).isoformat()}]
    store, grader = Store(rows, [{"id": "y1", "platform": "x", "outcome": "unconfirmed"}],
                          prior_done=False), GradeStub()
    svc, _, _, _ = make_svc(Clock(et(2026, 12, 22, 9, 30)), store=store, grader=grader)
    await svc.step()                                   # a start inside today's window
    await tick(20)
    assert svc.active and grader.stops == []           # today's grading untouched
    (summary,) = store.saved_closeouts
    assert summary["day"] == "2026-12-21" and summary["backfilled"] is True
    assert ("t1", SESSION_ENDED) not in store.closed   # today's pending stays live
    assert [c[0] for c in store.closed].count("y1") == 1
    await svc.step()
    await tick(10)
    assert len(store.saved_closeouts) == 1             # only once


async def test_low3_start_outside_the_window_closes_out_the_last_trading_day():
    store = Store(prior_done=False)
    # Saturday morning: the last trading day is Friday Dec 18 (Cal: weekdays trade)
    svc, _, _, _ = make_svc(Clock(et(2026, 12, 19, 10)), store=store)
    await svc.step()
    await tick(20)
    assert [s["day"] for s in store.saved_closeouts] == ["2026-12-18"]


async def test_low4_closeout_rechecks_right_before_the_insert():
    store = Store()
    real_items = store.items

    async def items(**kw):                             # the other holder writes meanwhile
        store.closeout_rows = [{"output": {"by": "other holder"}}]
        return await real_items(**kw)
    store.items = items
    svc, _, _, _ = make_svc(Clock(et(2026, 12, 22, 16, 30)), store=store)
    assert await svc.closeout(et(2026, 12, 22, 12).date()) == {"by": "other holder"}
    assert store.saved_closeouts == [] and svc.closed_out == et(2026, 12, 22, 12).date()


async def test_low5_items_cut_off_by_the_close_are_counted_apart():
    from app.path_a.listen.grading import summarize
    late = {"id": "late", "day": "2026-12-22", "outcome": "pending", "steps": [],
            "heard_at": et(2026, 12, 22, 15, 57).isoformat()}      # within 300 s of 16:00
    early = {"id": "early", "day": "2026-12-22", "outcome": "pending", "steps": [],
             "heard_at": et(2026, 12, 22, 15, 0).isoformat()}
    store = Store([late, early])
    svc, _, _, _ = make_svc(Clock(et(2026, 12, 22, 16, 30)), store=store)
    assert svc._close_args(late) == (svc_mod.SESSION_CUT, True)
    assert svc._close_args(early) == (SESSION_ENDED, False)
    await svc.closeout(et(2026, 12, 22, 12).date())
    assert store.closed == [("late", svc_mod.SESSION_CUT), ("early", SESSION_ENDED)]
    assert store.saved_closeouts[-1]["closed_cut_by_close"] == 1
    rows = [{"outcome": "unconfirmed", "platform": "x",
             "steps": [{"name": "decision", "data": {"cut_by_close": True}}]},
            {"outcome": "unconfirmed", "platform": "x",
             "steps": [{"name": "decision", "data": {"cut_by_close": False}}]}]
    out = summarize(rows)
    assert out["outcomes"]["unconfirmed"] == 1 and out["cut_off_by_close"] == 1
    summary = await svc._day_summary(et(2026, 12, 22, 12).date(), rows)
    assert summary["platform_outcomes"] == {"x": {"cut_off_by_close": 1, "unconfirmed": 1}}


async def test_low5_store_marks_cut_by_close_on_the_closing_step():
    from app.path_a.listen.store import ListenStore
    writes: list = []

    class Client:
        async def update_rows(self, table, filters, values):
            writes.append(values)
            return True
    await ListenStore(Client()).close_pending({"id": "x", "steps": []}, "r",
                                              et(2026, 12, 22, 16, 25), cut_by_close=True)
    assert writes[0]["steps"][-1]["data"]["cut_by_close"] is True


async def test_a_missed_days_spend_excludes_later_days():
    calls: list = []

    class SpendStore(Store):
        async def stage_spend_since(self, ts, like):
            calls.append(ts)
            return 3.0 if ts.date().isoformat() == "2026-12-21" else 1.0
    store = SpendStore()
    svc, _, _, _ = make_svc(Clock(et(2026, 12, 22, 10)), store=store)
    out = await svc._day_summary(et(2026, 12, 21, 12).date(), [])
    assert out["llm_usd"]["total"] == 2.0               # 3.0 since Mon − 1.0 since Tue
