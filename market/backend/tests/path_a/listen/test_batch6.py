"""Batch 6 — owner review of the live Listeners page (2026-12-22)."""
from __future__ import annotations

from datetime import timedelta

from app.path_a.listen.grading import fill, item_direction
from app.path_a.listen.models import FlowItem, Verdict
from app.path_a.listen.settings import DEFAULTS
from tests.path_a.listen.fakes_analyst import bar, bars_flat, et, news

T0 = et(2026, 12, 22, 12, 0)
HEARD = T0 + timedelta(minutes=5, seconds=35)


def _down_series():
    return bars_flat(T0, 5) + [bar(T0 + timedelta(minutes=5), 99.5, 9000, low=99.4),
                               bar(T0 + timedelta(minutes=6), 99.0, 6000, low=98.9)]


def test_grading_uses_the_verdict_direction_after_an_early_fill():
    """Tracking starts at the filter step (no direction yet); once the verdict says
    down, later fills grade a fall as favourable and drop ``dir_assumed``."""
    f = FlowItem(id="n1", ticker="NVDA", day=T0.date(),
                 item=news("S&P lowers Nvidia rating", HEARD, published=HEARD))
    g: dict = {}
    fill(g, f, _down_series(), HEARD, None, 100.0, DEFAULTS)
    assert g["dir_assumed"] == "up"
    f.verdict = Verdict(relevant=True, is_new=True, direction="down", sentiment=-0.6,
                        materiality=0.6, gist="downgrade")
    assert item_direction(f) == "down"
    fill(g, f, _down_series(), HEARD + timedelta(minutes=3), 3, 99.0, DEFAULTS)
    assert "dir_assumed" not in g
    assert g["fav_pct"]["3"] > 0 and g["fav_pct"]["3"] >= g["adv_pct"]["3"]


def test_item_direction_falls_back_to_flow_meta():
    f = FlowItem(id="o1", ticker="TSLA", day=T0.date(),
                 item=news("TSLA put volume 6x", HEARD, platform="options"))
    f.item.meta["direction"] = "down"
    assert item_direction(f) == "down"
    f.item.meta["direction"] = "sideways"
    assert item_direction(f) is None


# ------------------------------------------------------- 1. the LLM pill --

from app.path_a.listen import llm as L                                    # noqa: E402
from tests.path_a.listen.test_llm import (                               # noqa: E402
    GOOD, NO_CREDITS, NOW, _gem, item as llm_item, make as make_llm, ok, settings as llm_s)


async def test_llm_health_up_after_openrouter_answers():
    llm, _, _ = make_llm([ok(GOOD)])
    await llm.judge("RKLB", "Rocket Lab", llm_item(), [], NOW)
    h = llm.health()
    assert h["state"] == "up" and h["items_today"] == 1 and "$0.00 / $5.00" in h["detail"]


async def test_llm_health_gemini_verdict_is_up_not_fallback():
    """Gemini answering the verdict is the design since the free-vs-paid comparison
    (2026-12-22) — the pill stays "up"; nothing is sent to OpenRouter."""
    llm, post, _ = make_llm([], gemini=_gem(GOOD))
    v, _ = await llm.verdict("RKLB", "Rocket Lab", llm_item(), [], [], NOW)
    assert v is not None and v.tier == "gemini" and not post.bodies
    h = llm.health()
    assert h["state"] == "up" and h["last_ok"] == "gemini"


async def test_llm_health_fallback_when_paid_answers_the_verdict():
    from app.path_a import research

    gem = research.FakeBackend(fail="http")
    llm, post, _ = make_llm([ok(GOOD, model="google/gemini-3.5-flash-lite", cost=0.001)],
                            gemini=gem)
    v, step = await llm.verdict("RKLB", "Rocket Lab", llm_item(), [], [], NOW)
    assert v is not None and v.tier == "paid" and step.data.get("fallback") is True
    assert post.bodies[0]["models"] == list(llm_s().llm.paid_models)
    h = llm.health()
    assert h["state"] == "fallback" and "Gemini failed" in h["detail"]


def test_llm_health_capped_and_down():
    llm, _, _ = make_llm([], s=llm_s(daily_cap_usd=1.0))
    llm.seed_spend(1.0)
    assert llm.health()["state"] == "capped"
    none, _, _ = make_llm([], key="")
    assert none.health()["state"] == "down"


# ------------------------------------- 4. prompt + response on every call --

async def test_llm_calls_saved_with_prompt_response_and_item():
    rows: list = []

    async def record(r):
        rows.append(r)
    llm, _, _ = make_llm([ok(GOOD)], record=record)
    tok = L.CURRENT_ITEM.set("abc123def456")
    try:
        await llm.judge("RKLB", "Rocket Lab", llm_item(), [], NOW)
    finally:
        L.CURRENT_ITEM.reset(tok)
    d = rows[-1]["detail"]
    assert d["item_id"] == "abc123def456"
    assert "Rocket Lab wins contract" in d["prompt"] and '"direction": "up"' in d["response"]
    assert L.io_detail("x" * 9000, None)["prompt"] == "x" * L.IO_MAX_CHARS


async def test_analyst_tags_its_llm_calls_with_the_flow_item():
    from app.path_a.listen.analyst import AnalystDeps, TickerAnalyst
    from tests.path_a.listen.fakes_analyst import (Clock, FakeLLM, FakeOptions, FakeStore,
                                                   FakeTape, verdict)
    seen: list = []

    class Spy(FakeLLM):
        async def verdict(self, *a, **kw):
            seen.append(L.CURRENT_ITEM.get())
            return await super().verdict(*a, **kw)
    heard = et(2026, 12, 22, 12, 5, 35)
    clock = Clock(heard)
    deps = AnalystDeps(settings=lambda: DEFAULTS, llm=Spy(verdict(materiality=0.2)),
                       tape=FakeTape(), options=FakeOptions(), store=FakeStore(), clock=clock,
                       sleep=clock.sleep)
    a = TickerAnalyst("TSLA", "Tesla", deps)
    f = await a.process(news("Tesla something", heard, published=heard))
    assert seen == [f.id] and L.CURRENT_ITEM.get() is None


# -------------------------------------------------- 5. source map order --

from app.path_a.listen import source_map as SM                           # noqa: E402
from app.path_a.listen.models import SourceRow                           # noqa: E402
from tests.path_a.listen.test_source_map import FakeLLM as SMLLM, FakeStore as SMStore  # noqa


def test_source_map_due_keeps_caller_order_and_skips_etfs():
    s = SM.SourceMapScheduler(max_per_hour=10, max_per_day=20, clock=lambda: NOW)
    assert s.due(["NVDA", "SMH", "ALAB", "QQQ", "AMAT"], [], 7) == ["NVDA", "ALAB", "AMAT"]


async def test_grounded_only_when_free_gives_fewer_than_three_rows():
    three = {"sources": [{"platform": "x", "handle": h, "confidence": 0.9}
                         for h in ("nvidia", "nvidiaai", "nvidianewsroom")]}
    llm = SMLLM(free=three, grounded={"sources": []})
    res = await SM.build_source_map("NVDA", "NVIDIA", llm, NOW)
    assert [c[0] for c in llm.calls] == ["free"]
    two = {"sources": three["sources"][:2]}
    llm2 = SMLLM(free=two, grounded={"sources": []})
    await SM.build_source_map("NVDA", "NVIDIA", llm2, NOW)
    assert [c[0] for c in llm2.calls] == ["free", "grounded"]
    assert res.rows


async def test_grounded_source_maps_stop_at_the_daily_budget():
    spent = {"usd": 0.70}

    async def reader(since):
        return spent["usd"]
    s = SM.SourceMapScheduler(clock=lambda: NOW, budget_usd=lambda: 0.75, spend_reader=reader)
    llm = SMLLM(free={"sources": []}, grounded={"sources": [
        {"platform": "x", "handle": "nvidia", "confidence": 0.9}]})
    out = await s.refresh(["NVDA"], SMStore([]), llm, {"NVDA": "NVIDIA"}, 7)
    assert [c[0] for c in llm.calls] == ["free"]
    assert "budget" in out["errors"]["NVDA"]
    s2 = SM.SourceMapScheduler(clock=lambda: NOW, budget_usd=lambda: 0.75)
    llm2 = SMLLM(free={"sources": []}, grounded={"sources": [
        {"platform": "x", "handle": "nvidia", "confidence": 0.9}]})
    await s2.refresh(["NVDA"], SMStore([]), llm2, {"NVDA": "NVIDIA"}, 7)
    assert [c[0] for c in llm2.calls] == ["free", "grounded"] and s2.spent_today == 0.05


def test_source_map_order_watched_rq_then_volume_then_on_demand():
    from types import SimpleNamespace
    from app.path_a.listen.service import ListenService

    class Tape:
        def bars(self, t):
            vol = {"AMAT": 9_000_000, "ALAB": 1_000, "MU": 5_000_000}.get(t, 0)
            return [bar(T0, 100.0, vol)]
    me = SimpleNamespace(parts=SimpleNamespace(listeners={"tape": Tape()}),
                         tickers={"ALAB": "Astera", "AMAT": "Applied", "MU": "Micron",
                                  "KLAC": "KLA"},
                         rq_tickers={"KLAC"}, on_demand={"NVDA": T0.date(), "SMH": T0.date()},
                         tickers_company_od={"NVDA": "NVIDIA", "SMH": "SMH"})
    order = ListenService.source_map_order(me)
    assert list(order) == ["KLAC", "AMAT", "MU", "ALAB", "NVDA"]
    assert order["NVDA"] == "NVIDIA"


def test_manual_x_rows_are_never_rechecked_or_disabled():
    from app.path_a.listen.x_verify import HandleVerifier

    async def lookup(names):
        raise AssertionError("manual rows are never looked up")
    v = HandleVerifier(lookup, store=None)
    manual = SourceRow(ticker="NVDA", platform="x", handle="nvidia", origin="manual")
    usable, pending = v.split([manual])
    assert usable == [manual] and pending == []


# 6. (holds survive a restart) — superseded the same day: nothing is held overnight;
#    stale pending rows are closed at the start (test_batch7).


# --------------------------------- 7. options starved + tape tiers --

def test_budget_reports_options_starved_for_15_minutes():
    import asyncio
    from app.path_a.listen.budget import TradierBudget
    t = [0.0]
    b = TradierBudget(lambda: 10.0, monotonic=lambda: t[0], rate_state=lambda: {})
    b.report_429(0)                                   # backoff: low priorities skip
    assert asyncio.run(b.take("flow")) is False and asyncio.run(b.take("baseline")) is False
    h = b.health()
    assert h["options_starved"] and h["skipped_15m"] == {"flow": 1, "baseline": 1}
    t[0] = 901.0
    assert not b.health()["options_starved"]


async def test_overview_warns_when_options_starved():
    from app.path_a.listen.service import ListenService, Parts

    class Budget:
        def health(self):
            return {"options_starved": True, "skipped_15m": {"baseline": 7, "flow": 3}}

    class Store:
        async def sources(self, **kw):
            return []
    svc = ListenService(parts=Parts(router=None, budget=Budget()), store=Store(),
                        may_act=lambda: False)
    w = svc.snapshot()["warnings"]
    assert any("options starved" in x and "7 option baselines" in x for x in w)


def test_tape_polls_focus_names_every_cycle_and_the_rest_every_other():
    from dataclasses import replace
    from app.path_a.listen.listeners.tape import TapePoller
    from app.path_a.listen.models import Targets

    async def fetch(sym, day):
        return []
    s = replace(DEFAULTS, tape_poll_s=60, tape_slow_poll_s=120)
    p = TapePoller(fetch, settings=lambda: s, focus=lambda: ["NVDA"])
    p.set_targets(Targets(symbols=frozenset({"NVDA", "AMAT", "ALAB", "MU", "KLAC"})))
    seen = []
    for _ in range(4):
        seen.append(p.cycle_symbols(60.0))
        p._cycle += 1
    assert all(c[0] == "NVDA" for c in seen)
    slow = [set(c[1:]) for c in seen]
    assert slow[0] | slow[1] == {"AMAT", "ALAB", "MU", "KLAC"} and not (slow[0] & slow[1])
    assert slow[0] == slow[2]
    q = TapePoller(fetch, settings=lambda: s)                # no focus → everything
    q.set_targets(Targets(symbols=frozenset({"A", "B"})))
    assert set(q.cycle_symbols(60.0)) == {"A", "B"}


# ---------------------------------- 8. X lookup: cap vs API failure --

async def test_x_lookup_reasons_split_cap_from_api_errors():
    from types import SimpleNamespace
    import httpx
    from app.path_a.listen.listeners.x_stream import XStreamListener
    from app.path_a.listen.x_verify import HandleVerifier
    from tests.path_a.listen.test_desk_fixes import Clock as XClock, LookupX, Mono, settings
    lim = SimpleNamespace(x_max_handles=200, x_daily_post_cap=3)
    lst = XStreamListener(settings(x_api_key="k", x_api_secret="s"),
                          transport=httpx.MockTransport(LookupX()), clock=XClock(),
                          monotonic=Mono(), limits=lambda: lim)
    assert await lst.lookup_users(["a", "b"]) is None
    assert lst.last_lookup_error.startswith("X daily cap reached")

    def boom(req):
        if req.url.path == "/2/users/by":
            return httpx.Response(503, json={"title": "Service Unavailable"})
        return LookupX()(req)
    lst2 = XStreamListener(settings(x_api_key="k", x_api_secret="s"),
                           transport=httpx.MockTransport(boom), clock=XClock(),
                           monotonic=Mono(), limits=lambda: SimpleNamespace(
                               x_max_handles=200, x_daily_post_cap=100))
    assert await lst2.lookup_users(["a"]) is None
    assert lst2.last_lookup_error == "X API lookup failed: HTTP 503"
    assert "posts_today" in lst2.health() and lst2.health()["lookups_today"] == 1

    v = HandleVerifier(lst2.lookup_users, store=None,
                       reason=lambda: lst2.last_lookup_error)
    rows = [SourceRow(ticker="NVDA", platform="x", handle="nvidianewsroom", origin="auto")]
    out = await v.verify(rows)
    assert out["stopped"] == "X API lookup failed: HTTP 503"
    assert v.health()["last_error"] == "X API lookup failed: HTTP 503"


# ------------------------------------------------- the LLM calls route --

def test_llm_calls_route_returns_prompt_and_response(monkeypatch):
    from tests.path_a.listen.test_api import ADMIN_TOKEN, FakeService, client
    import app.config as config
    from app.config import Settings
    monkeypatch.setattr(config, "_cached",
                        Settings(auth_enabled=True, admin_api_token=ADMIN_TOKEN,
                                 simmer_admin_user_ids="owner-1"))

    class Svc(FakeService):
        async def llm_calls(self, iid):
            return [{"ts": "t", "stage": "listen_verdict", "backend": "gemini", "model": "m",
                     "cost_usd": 0.001, "error": None,
                     "detail": {"prompt": "P <b>x</b>", "response": "R", "item_id": iid}}]
    c, _ = client({"id": "owner-1", "auth": "supabase"}, svc=Svc())
    r = c.get("/simmer/path-a/listen/llm/" + "ab" * 16)
    assert r.status_code == 200
    call = r.json()["calls"][0]
    assert call["prompt"] == "P <b>x</b>" and call["response"] == "R"
    assert c.get("/simmer/path-a/listen/llm/not-hex!").status_code in (404, 422)
    c2, _ = client({"id": "u-9", "auth": "supabase"}, svc=Svc())
    assert c2.get("/simmer/path-a/listen/llm/" + "ab" * 16).status_code == 403


# ------------------------------------------------ review of batch 6 --

async def test_med2_slow_tier_checks_every_finished_bar_since_the_last_poll():
    from app.path_a.listen.listeners.tape import TapePoller
    start = et(2026, 12, 22, 10, 0)
    base = [bar(start + timedelta(minutes=i), 100.0, 1_000) for i in range(30)]
    # a one-bar surge at 10:30, then a quiet bar at 10:31: a 120 s poll at 10:32
    spike = [bar(start + timedelta(minutes=30), 101.0, 20_000),
             bar(start + timedelta(minutes=31), 101.0, 1_000)]
    now = {"t": start + timedelta(minutes=30)}
    p = TapePoller(lambda s, d: None, settings=lambda: DEFAULTS, clock=lambda: now["t"])
    got = []

    async def emit(it):
        got.append(it)
    p._bars["NVDA"] = base
    await p._check("NVDA", emit)                       # first check: 10:29 only
    p._bars["NVDA"] = base + spike
    now["t"] = start + timedelta(minutes=32)
    await p._check("NVDA", emit)                       # 10:30 AND 10:31 checked
    assert len(got) == 1 and got[0].meta["bar_ts"].startswith("2026-12-22T10:30")


async def test_low5_grounded_maps_wait_until_spend_is_read():
    async def failing(since):
        return None
    s = SM.SourceMapScheduler(clock=lambda: NOW, budget_usd=lambda: 0.75, spend_reader=failing)
    llm = SMLLM(free={"sources": []}, grounded={"sources": [
        {"platform": "x", "handle": "nvidia", "confidence": 0.9}]})
    out = await s.refresh(["NVDA"], SMStore([]), llm, {"NVDA": "NVIDIA"}, 7)
    assert [c[0] for c in llm.calls] == ["free"] and "budget" in out["errors"]["NVDA"]


def test_low6_llm_pill_ignores_gemini_by_design_stages():
    llm, _, _ = make_llm([ok(GOOD)], gemini=_gem(GOOD))
    llm._ok("free", "listen_judge")
    llm._ok("gemini", "listen_why")
    llm._ok("gemini", "listen_source_map_grounded")
    assert llm.last_ok == "free" and llm.health()["state"] == "up"
    llm._ok("gemini", "listen_verdict")          # the verdict's own route: still up
    assert llm.health()["state"] == "up"
    llm._ok("gemini", "listen_judge_escalated")  # free tier missed the judge
    assert llm.health()["state"] == "fallback"
    llm._ok("free", "listen_desk")
    assert llm.health()["state"] == "up"
