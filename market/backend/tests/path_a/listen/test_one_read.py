"""One read per headline (owner, 2026-12-24): the cheapest Gemini model reads every
item that passes the filter; the bigger model is its fallback. The market desk's triage
goes the same way. Prices are dated."""
from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta

from app.path_a import research
from app.path_a.listen import llm as L
from app.path_a.listen import settings as LS
from app.path_a.listen.settings import LLMSettings, ListenSettings
from tests.path_a.listen.test_llm import GOOD, NOW, FakePost, item, ok

FAST = "gemini-3.5-flash-lite"
MAIN = "gemini-3.8-flash"


class Gem:
    """A scripted Gemini backend: ``answer`` (data), an exception, or a delay."""

    def __init__(self, model, answer=None, *, fail=None, delay=0.0, tokens=None):
        self.model = model
        self.answer, self.fail, self.delay = answer, fail, delay
        self.tokens = tokens or {"in": 1000, "out": 100}
        self.calls = 0
        self.prompts: list[str] = []

    async def extract(self, prompt, schema):
        self.calls += 1
        self.prompts.append(prompt)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise research.BackendError(self.fail, "scripted failure")
        return research.Extract(data=self.answer, tokens=dict(self.tokens))


def make(fast, main, *, script=(), key="k", read_model=FAST, **llm_kw):
    post = FakePost(list(script))
    s = ListenSettings(llm=LLMSettings(read_model=read_model, **llm_kw))
    built: list[str] = []

    def gemini_for(model):
        built.append(model)
        if fast is None:
            raise RuntimeError("no fast model")
        fast.model = model
        return fast
    llm = L.TieredLLM(settings=lambda: s, openrouter_key=key, gemini=main,
                      gemini_for=gemini_for, post=post, fetch_time=None, clock=lambda: NOW)
    return llm, post, built


async def read(llm):
    return await llm.verdict("RKLB", "Rocket Lab", item(), [], [], NOW)


# ------------------------------------------------------------- the read ----

async def test_the_cheap_model_is_the_one_read():
    fast, main = Gem(FAST, json.dumps(GOOD)), Gem(MAIN, json.dumps(GOOD))
    llm, post, built = make(fast, main)
    assert llm.one_read is True
    v, st = await read(llm)
    assert v is not None and v.tier == "gemini" and v.model == FAST
    assert st.name == "verdict" and st.ok is True and st.data["model"] == FAST
    assert (fast.calls, main.calls) == (1, 0) and not post.bodies       # nobody else asked
    assert "Item to judge" in fast.prompts[0]             # the full prompt, with context
    # billed at the cheap model's price
    assert st.cost_usd == research.call_cost_usd(FAST, {"in": 1000, "out": 100})
    assert st.cost_usd < research.call_cost_usd(MAIN, {"in": 1000, "out": 100})
    await read(llm)
    assert built == [FAST]                                # the backend is built once


async def test_a_failed_or_unreadable_cheap_read_goes_to_the_bigger_model():
    for fast in (Gem(FAST, fail="timeout"), Gem(FAST, "not json at all"),
                 Gem(FAST, json.dumps({**GOOD, "direction": "sideways"}))):
        main = Gem(MAIN, json.dumps(GOOD))
        llm, post, _ = make(fast, main)
        v, st = await read(llm)
        assert v is not None and v.model == MAIN and st.ok is True
        assert st.data["fallback_from"] == FAST and (fast.calls, main.calls) == (1, 1)
        assert not post.bodies


async def test_a_slow_cheap_read_is_cut_off_at_read_timeout():
    fast, main = Gem(FAST, json.dumps(GOOD), delay=5.0), Gem(MAIN, json.dumps(GOOD))
    llm, _, _ = make(fast, main, read_timeout_s=0.05)
    v, st = await asyncio.wait_for(read(llm), 2.0)
    assert v is not None and v.model == MAIN and st.data["fallback_from"] == FAST


async def test_both_gemini_models_failing_ends_on_the_paid_tier_as_before():
    fast, main = Gem(FAST, fail="timeout"), Gem(MAIN, fail="timeout")
    llm, post, _ = make(fast, main, script=[ok(GOOD, model="openai/gpt-6-luna", cost=0.001)])
    v, st = await read(llm)
    assert v is not None and v.tier == "paid" and st.data["fallback_from"] == FAST
    assert len(post.bodies) == 1


async def test_the_closed_window_and_the_cap_are_not_retried_on_the_bigger_model():
    fast, main = Gem(FAST, json.dumps(GOOD)), Gem(MAIN, json.dumps(GOOD))
    llm, _, _ = make(fast, main)
    llm._window_open = lambda: False
    v, st = await read(llm)
    assert v is None and st.reason == "listening window closed"
    assert (fast.calls, main.calls) == (0, 0)
    llm2, _, _ = make(Gem(FAST, json.dumps(GOOD)), main, daily_cap_usd=0.0)
    v, st = await read(llm2)
    assert v is None and st.reason == "cost cap" and main.calls == 0


async def test_switched_off_or_unbuildable_falls_back_to_the_one_gemini_model():
    for kw in ({"read_model": ""}, {"read_model": MAIN}):
        fast, main = Gem(FAST, json.dumps(GOOD)), Gem(MAIN, json.dumps(GOOD))
        llm, _, built = make(fast, main, **kw)
        v, st = await read(llm)
        assert v.model == MAIN and (fast.calls, main.calls) == (0, 1) and not built
        assert "fallback_from" not in st.data
    main = Gem(MAIN, json.dumps(GOOD))
    llm, _, _ = make(None, main)                          # the factory raises
    v, _ = await read(llm)
    assert v.model == MAIN
    # no Gemini at all: not one read (the analyst keeps the screen + paid re-read)
    llm, _, _ = make(None, None)
    assert llm.one_read is False and llm._fast() is None


async def test_the_desk_triage_uses_the_cheap_model_and_never_the_free_tier():
    fast, main = Gem(FAST, json.dumps({"tickers": ["SPY"]})), Gem(MAIN, json.dumps({"x": 1}))
    llm, post, _ = make(fast, main)
    data, err, model, tier, cost = await llm.desk_json("*", "sys", "user", {"type": "object"},
                                                       stage="listen_desk")
    assert data == {"tickers": ["SPY"]} and err is None and (model, tier) == (FAST, "gemini")
    assert cost > 0 and not post.bodies and main.calls == 0
    # a failed cheap triage → the bigger model, both calls billed
    fast2, main2 = Gem(FAST, fail="timeout"), Gem(MAIN, json.dumps({"tickers": ["QQQ"]}))
    llm, post, _ = make(fast2, main2)
    data, err, model, tier, _ = await llm.desk_json("*", "sys", "user", {"type": "object"},
                                                    stage="listen_desk")
    assert data == {"tickers": ["QQQ"]} and model == MAIN and not post.bodies
    # both fail → an error, still no free-tier or paid call
    llm, post, _ = make(Gem(FAST, fail="timeout"), Gem(MAIN, fail="timeout"))
    data, err, *_ = await llm.desk_json("*", "sys", "user", {"type": "object"},
                                        stage="listen_desk")
    assert data is None and err.startswith("gemini error") and not post.bodies
    # the closed window ends it at once
    llm, post, _ = make(Gem(FAST, json.dumps({})), main)
    llm._window_open = lambda: False
    data, err, *_ = await llm.desk_json("*", "sys", "user", {}, stage="listen_desk")
    assert data is None and err == "listening window closed"


async def test_the_pill_says_fallback_only_when_the_cheap_read_did_not_answer():
    fast, main = Gem(FAST, json.dumps(GOOD)), Gem(MAIN, json.dumps(GOOD))
    llm, _, _ = make(fast, main, key="")                  # no OpenRouter key at all
    await read(llm)
    await llm.desk_json("*", "sys", "user", {"type": "object"}, stage="listen_desk")
    assert llm.state()[0] == "up"                         # the cheap model is the design
    fast.fail = "timeout"
    await read(llm)
    state, detail = llm.state()
    assert state == "fallback" and "bigger model" in detail
    fast.fail = None
    await read(llm)
    assert llm.state()[0] == "up"
    # a busy free tier (source maps still use it) does not turn the pill amber
    llm2, _, _ = make(Gem(FAST, json.dumps(GOOD)), main)
    llm2._free_busy_until = llm2._mono() + 600
    await read(llm2)
    assert llm2.state()[0] == "up"


async def test_a_failing_gemini_model_is_paused_and_costs_nothing_meanwhile():
    fast, main = Gem(FAST, fail="timeout"), Gem(MAIN, fail="timeout")
    llm, _, _ = make(fast, main, key="")
    t = [0.0]
    llm._mono = lambda: t[0]
    for _ in range(L.GEMINI_FAILS_TO_PAUSE):
        v, st = await read(llm)
        assert v is None and st.reason.startswith("gemini error")
    assert (fast.calls, main.calls) == (3, 3)
    spent = llm.ledger.spent(NOW)
    for _ in range(50):                                   # the outage goes on
        v, st = await read(llm)
        assert v is None and st.reason == L.GEMINI_PAUSED and not st.cost_usd
    assert (fast.calls, main.calls) == (3, 3) and llm.ledger.spent(NOW) == spent
    assert llm.health()["gemini_paused"] == 100
    # after the pause one try each; still failing → twice as long
    t[0] = L.GEMINI_PAUSE_S + 1
    await read(llm)
    assert (fast.calls, main.calls) == (4, 4)
    t[0] += L.GEMINI_PAUSE_S + 1                          # 60 s on: still paused (120 s)
    await read(llm)
    assert (fast.calls, main.calls) == (4, 4)
    # it answers again → read at once, and the count starts over
    t[0] += L.GEMINI_PAUSE_S + 1
    fast.fail = None
    fast.answer = json.dumps(GOOD)
    v, st = await read(llm)
    assert v is not None and v.model == FAST and "fallback_from" not in st.data
    assert FAST not in llm._gem_fails and FAST not in llm._gem_pause_s
    # the pause never grows past the maximum (each try sent after the pause before)
    for _ in range(12):
        t[0] = llm._gem_paused_until[MAIN] + 1
        llm._gemini_failed(MAIN, t[0])
    assert llm._gem_pause_s[MAIN] == L.GEMINI_PAUSE_MAX_S
    assert llm._gem_paused_until[MAIN] == t[0] + L.GEMINI_PAUSE_MAX_S


async def test_a_burst_of_headlines_in_one_blip_pauses_for_one_minute_only():
    # 8 headlines at once, both models time out once (review 2026-12-24, MEDIUM): the
    # calls already out when the pause began are not new tries
    fast = Gem(FAST, fail="timeout", delay=0.01)
    main = Gem(MAIN, fail="timeout", delay=0.01)
    llm, _, _ = make(fast, main, key="")
    t = [0.0]
    llm._mono = lambda: t[0]
    out = await asyncio.gather(*[read(llm) for _ in range(8)])
    assert all(v is None for v, _ in out)
    for m in (FAST, MAIN):
        assert llm._gem_paused_until[m] == L.GEMINI_PAUSE_S       # 60 s, not 600
        assert llm._gem_pause_s[m] == 2 * L.GEMINI_PAUSE_S        # doubled once
    assert fast.calls == L.MAX_CONCURRENT                 # the ones waiting were not sent
    spent = llm.ledger.spent(NOW)
    t[0] = L.GEMINI_PAUSE_S - 1
    await read(llm)
    assert fast.calls == L.MAX_CONCURRENT and llm.ledger.spent(NOW) == spent
    # Gemini is healthy again: the next headline after 60 s is read by the cheap model
    t[0] = L.GEMINI_PAUSE_S + 1
    fast.fail, fast.answer = None, json.dumps(GOOD)
    v, st = await read(llm)
    assert v is not None and v.model == FAST
    assert FAST not in llm._gem_paused_until and FAST not in llm._gem_pause_s


async def test_an_answer_ends_the_pause_at_once():
    # three failures, then a fourth call that was already out answers: not paused
    class Mixed(Gem):
        async def extract(self, prompt, schema):
            self.calls += 1
            n = self.calls
            await asyncio.sleep(0.01 if n <= 3 else 0.05)     # all four are out together
            if n <= 3:
                raise research.BackendError("timeout", "scripted failure")
            return research.Extract(data=json.dumps(GOOD), tokens=dict(self.tokens))
    fast = Mixed(FAST)
    llm, _, _ = make(fast, Gem(MAIN, json.dumps(GOOD)))
    out = await asyncio.gather(*[
        llm._gemini_extract("p", {}, ticker="T", stage="listen_verdict", priority="normal",
                            backend=llm._fast()) for _ in range(4)])
    assert [e for _, e, _, _ in out].count(None) == 1
    assert FAST not in llm._gem_paused_until and FAST not in llm._gem_fails
    data, err, _, _ = await llm._gemini_extract("p", {}, ticker="T", stage="listen_verdict",
                                                priority="normal", backend=llm._fast())
    assert err is None and fast.calls == 5                # sent, not held


async def test_only_the_cheap_model_paused_the_bigger_one_reads():
    fast, main = Gem(FAST, fail="timeout"), Gem(MAIN, json.dumps(GOOD))
    llm, _, _ = make(fast, main)
    for _ in range(6):
        v, st = await read(llm)
        assert v is not None and v.model == MAIN and st.data["fallback_from"] == FAST
    assert (fast.calls, main.calls) == (3, 6)             # the cheap one is left alone


async def test_the_read_leaves_the_last_share_of_the_cap_to_the_reason_search():
    fast, main = Gem(FAST, json.dumps(GOOD)), Gem(MAIN, json.dumps(GOOD))
    llm, _, _ = make(fast, main, daily_cap_usd=1.0)
    await read(llm)
    assert fast.calls == 1
    tok = llm.ledger.reserve("breaking", NOW, 0.93)       # 93% of the day's cap is gone
    assert tok is not None
    v, st = await read(llm)
    assert v is None and st.reason == "cost cap" and (fast.calls, main.calls) == (1, 0)
    assert llm.ledger.reserve("breaking", NOW, 0.02) is not None   # the search still can


# ---------------------------------------------------------- the settings ----

def test_read_model_setting():
    assert LS.DEFAULTS.llm.read_model == FAST and LS.DEFAULTS.llm.read_timeout_s == 8.0
    s, w = LS.parse({"enabled": True, "llm": {"read_model": "gemini-3.1-flash-lite",
                                              "read_timeout_s": 5}})
    assert (s.llm.read_model, s.llm.read_timeout_s) == ("gemini-3.1-flash-lite", 5) and not w
    s, w = LS.parse({"enabled": True, "llm": {"read_model": ""}})
    assert s.llm.read_model == "" and not w               # off
    for bad in ("gpt-6-luna", "gemini 3.5", 7, "gemini-" + "x" * 60):
        s, w = LS.parse({"enabled": True, "llm": {"read_model": bad}})
        assert s.llm.read_model == FAST and any("read_model" in x for x in w)
    s, w = LS.parse({"enabled": True, "llm": {"read_timeout_s": 500}})
    assert s.llm.read_timeout_s == 30.0


# ------------------------------------------------------------ the prices ----

def test_prices_are_dated(monkeypatch):
    assert research.token_price(FAST) == (0.30, 2.50)
    assert research.token_price(MAIN, date(2026, 12, 31)) == (0.75, 3.75)
    assert research.token_price(MAIN, date(2027, 1, 1)) == (1.50, 7.50)
    assert research.token_price("gemini-3.6-flash", date(2027, 3, 1)) == (1.50, 7.50)
    assert research.token_price(FAST, date(2027, 6, 1)) == (0.30, 2.50)
    assert research.token_price("unknown-model") == research.DEFAULT_TOKEN_PRICE
    tokens = {"in": 1_000_000, "out": 1_000_000}
    before = research.call_cost_usd(MAIN, tokens)
    monkeypatch.setattr(research, "_today", lambda: date(2027, 1, 2))
    assert research.call_cost_usd(MAIN, tokens) == 2 * before == 9.0
    b = research.CallBounds(in_tokens=1_000_000, out_tokens=1_000_000, think_tokens=0,
                            searches=0)
    assert research.upper_bound_usd(MAIN, b, 0.0) == 9.0


# ------------------------------------------------------- the public path ----

def _row(steps, outcome, verdict=None, platform="benzinga"):
    return {"id": "i1", "ticker": "TSLA", "platform": platform, "author": "x",
            "headline": "h", "outcome": outcome, "direction": (verdict or {}).get("direction"),
            "heard_at": (NOW - timedelta(minutes=5)).isoformat(),
            "published_at": (NOW - timedelta(minutes=6)).isoformat(),
            "verdict": verdict, "steps": steps, "grading": {}}


def _nodes(row):
    from app.path_a.listen import public_api as P
    out = P.rich_item(row, "TSLA", {}, None, NOW, paper_on=True)
    return {n["key"]: n for n in out["path"]}, out


def test_a_single_read_fills_both_news_nodes():
    v = {"direction": "up", "sentiment": 0.8, "materiality": 0.7, "gist": "Tesla wins a deal",
         "relevant": True, "is_new": True}
    filt = {"name": "filter", "ok": True, "reason": "fresh: 1.0 min old"}
    passed = _row([filt, {"name": "verdict", "ok": True,
                          "reason": "up, sentiment +0.80, materiality 0.70"},
                   {"name": "stock", "ok": False, "reason": "move +0.10% not ≥ 0.4% up"},
                   {"name": "decision", "ok": False,
                    "reason": "not confirmed: stock did not confirm"}], "unconfirmed", v)
    n, _ = _nodes(passed)
    assert n["relevant"]["state"] == "passed" and n["material"]["state"] == "passed"
    weak = _row([filt, {"name": "verdict", "ok": False, "reason": "materiality 0.50 < 0.6"}],
                "weak", {**v, "materiality": 0.5})
    n, _ = _nodes(weak)
    assert n["relevant"]["state"] == "passed" and n["material"]["state"] == "stopped"
    off = _row([filt, {"name": "verdict", "ok": False, "reason": "not relevant"}], "weak",
               {**v, "relevant": False})
    n, _ = _nodes(off)
    assert n["relevant"]["state"] == "stopped"
    err = _row([filt, {"name": "verdict", "ok": False, "reason": "gemini error: timeout"}],
               "error")
    n, out = _nodes(err)
    assert n["relevant"]["state"] == "stopped" and n["relevant"]["value"] == "error"
    assert "gemini" not in json.dumps(out).lower()        # never a model name to a user


def test_a_reason_that_points_neither_way_is_worded_as_one():
    row = _row([{"name": "filter", "ok": True, "reason": "fresh: 3.9 min old"},
                {"name": "verdict", "ok": False,
                 "reason": "the reason found points neither way: Tesla and a supplier",
                 "data": {"why": True, "searched": True, "move_first": True,
                          "fail": "no_direction", "sources": []}},
                {"name": "stock", "ok": True, "reason": "volume 3.6×, move +3.26%"},
                {"name": "options", "ok": True, "reason": "calls mid +60.7%"},
                {"name": "decision", "ok": False,
                 "reason": "not confirmed: the reason found points neither way",
                 "data": {"tier": None, "unexplained": True}}], "unconfirmed",
               platform="tape")
    n, out = _nodes(row)
    assert n["relevant"]["state"] == "passed"
    assert n["material"]["state"] == "stopped"
    assert n["material"]["why"] == "The reason found points neither up nor down."
    assert "no public reason" not in json.dumps(out).lower()
