"""TieredLLM (listen/llm.py): OpenRouter tiers, Gemini fallback, cap, why. Hermetic."""
from __future__ import annotations

import asyncio

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.path_a import research
from app.path_a.listen import llm as L
from app.path_a.listen.models import RawItem, StoryLine
from app.path_a.listen.settings import LLMSettings, ListenSettings

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)

GOOD = {"relevant": True, "is_new": True, "direction": "up", "sentiment": 0.8,
        "materiality": 0.9, "gist": "Rocket Lab wins a large launch contract",
        "event_type": "contract", "published_guess": None, "confidence": 0.7}


def item(**kw) -> RawItem:
    base = dict(platform="benzinga", item_key="bz-1", headline="Rocket Lab wins contract",
                heard_at=NOW, published_at=NOW - timedelta(minutes=1), symbols=("RKLB",))
    base.update(kw)
    return RawItem(**base)


#: Six free models (two chunks of three) so the chunking / 429 tests have a second
#: chunk; the shipped default list is shorter (test_default_free_list below).
SIX_FREE = ("a/one:free", "b/two:free", "c/three:free", "d/four:free", "e/five:free",
            "openrouter/free")


def settings(**llm_kw) -> ListenSettings:
    llm_kw.setdefault("free_models", SIX_FREE)
    return ListenSettings(llm=LLMSettings(**llm_kw))


class FakePost:
    """Scripted OpenRouter: a list of (status, json-or-text) per call; records bodies."""

    def __init__(self, script):
        self.script = list(script)
        self.bodies: list[dict] = []
        self.headers: list[dict] = []

    async def __call__(self, url, headers, body, timeout):
        self.bodies.append(body)
        self.headers.append(headers)
        status, payload = self.script.pop(0)
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, (dict, list)):
            return httpx.Response(status, json=payload)
        return httpx.Response(status, text=str(payload))


def ok(content, model="nvidia/nemotron-3-ultra-550b-a55b:free", cost=0.0):
    text = content if isinstance(content, str) else json.dumps(content)
    return (200, {"model": model, "choices": [{"message": {"content": text}}],
                  "usage": {"prompt_tokens": 300, "completion_tokens": 60, "cost": cost}})


def make(script, *, key="k", gemini=None, s=None, record=None, mono=None):
    post = FakePost(script)
    clock_t = [0.0]
    llm = L.TieredLLM(settings=lambda: s or settings(), openrouter_key=key, gemini=gemini,
                      post=post, record=record, fetch_time=None, clock=lambda: NOW,
                      monotonic=mono or (lambda: clock_t[0]))
    return llm, post, clock_t


# ------------------------------------------------------------- validation

def test_parse_verdict_good_and_clamped():
    v = L.parse_verdict(json.dumps({**GOOD, "sentiment": 80, "materiality": 9,
                                    "confidence": 70, "event_type": "Contract!"}))
    assert v and v.sentiment == 0.8 and v.materiality == 0.9 and v.confidence == 0.7
    assert v.event_type == "other"


def test_parse_verdict_fenced_and_embedded():
    assert L.parse_verdict("```json\n" + json.dumps(GOOD) + "\n```")
    assert L.parse_verdict("Sure! " + json.dumps(GOOD) + " hope that helps")


@pytest.mark.parametrize("bad", [
    {**GOOD, "relevant": "yes"}, {**GOOD, "direction": "sideways"},
    {**GOOD, "sentiment": "high"}, {k: v for k, v in GOOD.items() if k != "materiality"},
    "not json", [1, 2],
])
def test_parse_verdict_rejects(bad):
    assert L.parse_verdict(bad if isinstance(bad, str) else json.dumps(bad)) is None


def test_parse_verdict_gist_capped_and_synonyms():
    v = L.parse_verdict({**GOOD, "gist": " ".join(["w"] * 40), "direction": "Bearish",
                         "published_guess": "null"})
    assert len(v.gist.split()) == 20 and v.direction == "down" and v.published_guess is None


# ------------------------------------------------------------- free tier

async def test_judge_free_tier_body_and_verdict():
    llm, post, _ = make([ok(GOOD)])
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v and v.tier == "free" and v.model.endswith(":free")
    assert step.name == "judge" and step.ok is True
    b = post.bodies[0]
    assert b["models"] == list(settings().llm.free_models[:3])
    assert b["response_format"] == {"type": "json_object"} and b["temperature"] == 0
    assert "max_price" not in b["provider"] and b["provider"]["sort"] == "price"
    assert post.headers[0]["Authorization"] == "Bearer k"
    assert post.headers[0]["HTTP-Referer"] == "https://facades.trade"
    assert post.headers[0]["X-Title"] == "Facades Simmer"
    assert "usage" not in b                    # deprecated on chat completions


async def test_free_chunk_429_tries_next_chunk():
    llm, post, _ = make([(429, {"error": {"code": 429, "message": "rate-limited upstream"}}),
                         ok(GOOD, model="openrouter/free")])
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v and step.ok
    assert post.bodies[1]["models"] == list(settings().llm.free_models[3:6])
    assert not llm.free_busy()


async def test_all_free_busy_escalates_to_paid_once():
    llm, post, _ = make([(429, "rate"), (429, "rate"), ok(GOOD, model="openai/gpt-6-luna",
                                                         cost=0.0004)])
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v and v.tier == "paid" and step.data["escalated"] is True
    paid = post.bodies[2]
    assert paid["models"] == list(settings().llm.paid_models)
    assert paid["provider"]["max_price"] == {"prompt": 1.0, "completion": 4.0}
    assert llm.free_busy()
    assert llm.ledger.spent(NOW) == pytest.approx(0.0004)
    # next judge: free tier skipped while cooling off → straight to paid
    post.script.append(ok(GOOD, model="openai/gpt-6-luna"))
    await llm.judge("RKLB", "Rocket Lab", item(item_key="bz-2"), [], NOW)
    assert len(post.bodies) == 4 and post.bodies[3]["models"] == list(settings().llm.paid_models)


async def test_daily_free_quota_cools_off_an_hour():
    llm, post, clock = make([(429, {"error": {"code": 429,
                                              "message": "Rate limit exceeded: free-models-per-day"}}),
                             ok(GOOD, model="openai/gpt-6-luna")])
    await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert len(post.bodies) == 2                    # no second free chunk tried
    clock[0] = 1800
    assert llm.free_busy()
    clock[0] = 3700
    assert not llm.free_busy()


async def test_free_busy_and_cap_zero_says_busy():
    llm, post, _ = make([(429, "r"), (429, "r")], s=settings(daily_cap_usd=0.0))
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and step.ok is False and step.reason == "free tier busy"
    assert len(post.bodies) == 2


async def test_bad_output_is_failed_step():
    llm, _, _ = make([ok("I think it's good news")])
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and step.reason == "bad llm output"


async def test_error_in_200_body():
    llm, _, _ = make([(200, {"error": {"code": 502, "message": "provider down"}})])
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and step.ok is False and "free tier error" in step.reason


async def test_free_http_error_does_not_escalate():
    # a 5xx tries the next free chunk (review LOW 10) but never goes to the paid tier
    llm, post, _ = make([(500, "boom"), (500, "boom")])
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and len(post.bodies) == 2
    assert all(m.endswith(":free") or m == "openrouter/free"
               for b in post.bodies for m in b["models"])


async def test_free_5xx_then_next_chunk_answers():
    llm, post, _ = make([(503, "busy"), ok(GOOD)])
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is not None and step.ok is not False and len(post.bodies) == 2
    assert post.bodies[0]["models"] != post.bodies[1]["models"]


async def test_free_auth_error_does_not_try_next_chunk():
    llm, post, _ = make([(401, "bad key")])
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and len(post.bodies) == 1


# ------------------------------------------------------------- paid tier

async def test_verdict_paid_tier_and_cost_settled():
    rec = []

    async def record(row):
        rec.append(row)

    llm, post, _ = make([ok(GOOD, model="google/gemini-3.5-flash-lite", cost=0.0012)],
                        record=record)
    v, step = await llm.verdict("RKLB", "Rocket Lab", item(), [], [item(item_key="x")], NOW)
    assert v and v.tier == "paid" and step.name == "verdict" and step.cost_usd == 0.0012
    assert llm.ledger.spent(NOW) == pytest.approx(0.0012)
    assert rec and rec[0]["stage"] == "listen_verdict" and rec[0]["cost_usd"] == 0.0012
    assert "max_price" in post.bodies[0]["provider"]


async def test_free_busy_and_a_used_up_budget_says_the_budget():
    # owner, 2026-12-28: a used-up budget is never shown as "the free AI was busy"
    llm, post, _ = make([(429, "r"), (429, "r")], s=settings(daily_cap_usd=0.01))
    llm.ledger.add(0.01, NOW)                                       # today's budget is gone
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and step.ok is False and step.reason == "cost cap"


async def test_a_refused_headline_read_is_remembered_before_the_cap_is_spent():
    # review 2026-12-28: headline reads stop at 90 % of the cap, and spend then settles
    # under it — "spent >= cap" never comes, so the refusal itself is the fact
    llm, post, _ = make([(429, "r"), (429, "r")], s=settings(daily_cap_usd=5.0))
    assert llm.budget_refusal(NOW) is None and llm.state()[0] != "capped"
    llm.ledger.add(4.5, NOW)                                        # 90 % of today's budget
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and step.reason == "cost cap"
    r = llm.budget_refusal(NOW)
    assert r and (r["priority"], r["spent"], r["cap"], r["count"]) == ("normal", 4.5, 5.0, 1)
    assert llm.ledger.spent(NOW) < 5.0                              # the cap is NOT spent
    state, detail = llm.state()
    assert state == "capped" and "headline reads" in detail and "$4.50 / $5.00" in detail
    # a second refusal is counted, the first one's figures are kept
    await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert llm.budget_refusal(NOW)["count"] == 2 and llm.budget_refusal(NOW)["spent"] == 4.5
    # the next day it is gone
    assert llm.budget_refusal(NOW + timedelta(days=1)) is None


async def test_a_read_refused_only_by_calls_in_flight_is_not_a_used_up_budget():
    # review 2026-12-28: $4.30 spent, four searches in flight holding $0.06 each → a
    # headline read is refused NOW, but they settle at $0.01 and the next read is
    # allowed. Nothing is "refused until midnight": no record, no capped pill.
    llm, post, _ = make([(429, "r"), (429, "r"), (429, "r"), (429, "r"), (429, "r"), (429, "r")],
                        s=settings(daily_cap_usd=5.0))
    llm.ledger.add(4.30, NOW)
    tokens = [llm.ledger.reserve("breaking", NOW, 0.06) for _ in range(4)]
    assert all(tokens) and llm.ledger.spent(NOW) == pytest.approx(4.54)
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and step.reason == "cost cap"                  # refused right now
    assert llm.budget_refusal(NOW) is None and llm.state()[0] != "capped"
    for t in tokens:
        llm.ledger.settle(t, 0.01, NOW)
    assert llm.ledger.spent(NOW) == pytest.approx(4.34) and llm.ledger.held(NOW) == 0.0
    assert llm.ledger.allows("normal", NOW, 0.01)                   # reads go on
    # the same refusal on settled spend IS the budget
    llm.ledger.add(0.16, NOW)                                       # $4.50 = 90 %
    await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    r = llm.budget_refusal(NOW)
    assert r and r["spent"] == pytest.approx(4.5) and llm.state()[0] == "capped"


async def test_a_refusal_is_forgotten_when_the_limit_is_changed_and_low_work_is_not_noted():
    cap = [5.0]

    class S:
        def __call__(self):
            return settings(daily_cap_usd=cap[0])
    llm = L.TieredLLM(settings=S(), openrouter_key="k", gemini=None, post=FakePost([]),
                      record=None, fetch_time=None, clock=lambda: NOW, monotonic=lambda: 0.0)
    llm.ledger.set_cap(5.0)
    llm.ledger.add(5.0, NOW)                            # the whole budget, settled
    llm._note_refusal("low", NOW)                       # background work: refused at 70 % by design
    assert llm.budget_refusal(NOW) is None
    llm._note_refusal("normal", NOW)
    assert llm.budget_refusal(NOW)["priority"] == "normal"
    llm._note_refusal("breaking", NOW)                  # the whole budget is gone
    assert llm.budget_refusal(NOW)["priority"] == "breaking"
    cap[0] = 8.0                                        # the owner raises the limit
    assert llm.budget_refusal(NOW) is None
    cap[0] = 0.0                                        # paid tier off by setting: never noted
    llm._note_refusal("normal", NOW)
    assert llm.budget_refusal(NOW) is None


async def test_cost_cap_refuses_paid():
    llm, post, _ = make([], s=settings(daily_cap_usd=0.0))
    v, step = await llm.verdict("RKLB", "Rocket Lab", item(), [], [], NOW)
    assert v is None and step.reason == "cost cap" and not post.bodies


async def test_recorder_failure_never_matters():
    async def record(row):
        raise RuntimeError("db down")

    llm, _, _ = make([ok(GOOD)], record=record)
    v, _ = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is not None


async def test_settings_read_live():
    box = {"s": settings(free_models=["a:free"])}
    post = FakePost([ok(GOOD), ok(GOOD)])
    llm = L.TieredLLM(settings=lambda: box["s"], openrouter_key="k", post=post,
                      fetch_time=None, clock=lambda: NOW)
    await llm.judge("RKLB", "R", item(), [], NOW)
    box["s"] = settings(free_models=["b:free"])
    await llm.judge("RKLB", "R", item(), [], NOW)
    assert post.bodies[0]["models"] == ["a:free"] and post.bodies[1]["models"] == ["b:free"]


# ------------------------------------------------------------- Gemini fallback

async def test_no_openrouter_key_uses_gemini():
    gem = research.FakeBackend(payload=None, tokens={"in": 100, "out": 50})

    async def extract(prompt, schema):
        return research.Extract(data=json.dumps(GOOD), tokens={"in": 100, "out": 50})

    gem.extract = extract
    llm, post, _ = make([], key="", gemini=gem)
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v and v.tier == "gemini" and step.ok and not post.bodies
    v2, step2 = await llm.verdict("RKLB", "Rocket Lab", item(), [], [], NOW)
    assert v2 and v2.tier == "gemini"


async def test_no_llm_at_all():
    llm, _, _ = make([], key="", gemini=None)
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and step.reason == "no llm"
    w = await llm.why("RKLB", "Rocket Lab", "up 3% in 5 min", NOW - timedelta(minutes=30), NOW)
    assert w.verdict is None and w.step.ok is False


# ------------------------------------------------------------- why

def _why_backend(payload):
    return research.FakeBackend(payload=payload, note="note", tokens={"in": 1000, "out": 200},
                                searches=1, model="gemini-3.8-flash")


async def test_why_fresh_dated_source_gives_verdict():
    since = NOW - timedelta(minutes=30)
    payload = {"nothing_found": False, "gist": "Contract award announced", "direction": "up",
               "sentiment": 0.7, "materiality": 0.8, "event_type": "contract",
               "confidence": 0.8,
               "sources": [{"url": "https://www.businesswire.com/news/rklb-award",
                            "publisher": "Business Wire",
                            "published_at": (NOW - timedelta(minutes=10)).isoformat(),
                            "quote": "awarded"}]}
    llm, _, _ = make([], key="", gemini=_why_backend(payload))
    w = await llm.why("RKLB", "Rocket Lab", "up 3% in 5 min", since, NOW)
    assert w.verdict and w.verdict.direction == "up" and w.step.ok
    assert w.sources and w.sources[0]["publisher"] == "Business Wire"
    assert llm.ledger.spent(NOW) > 0
    assert w.step.data["rated"] is True
    # a rating the answer did not give is read as 0.0 — and said, so it is never taken
    # for a reason judged weak (spec §18.31)
    for missing in ("sentiment", "materiality"):
        llm, _, _ = make([], key="", gemini=_why_backend({**payload, missing: None}))
        w = await llm.why("RKLB", "Rocket Lab", "up 3% in 5 min", since, NOW)
        assert w.verdict is not None and getattr(w.verdict, missing) == 0.0
        assert w.step.data["rated"] is False


async def test_why_stale_sources_dropped():
    since = NOW - timedelta(minutes=30)
    payload = {"nothing_found": False, "gist": "old news", "direction": "up", "sentiment": 0.5,
               "materiality": 0.5, "sources": [{"url": "https://example.com/a/old",
                                                "publisher": "Ex",
                                                "published_at": "2026-12-01T10:00:00+00:00",
                                                "quote": "q"}]}
    llm, _, _ = make([], key="", gemini=_why_backend(payload))
    w = await llm.why("RKLB", "Rocket Lab", "up", since, NOW)
    assert w.verdict is None and w.step.reason == "no reason found"


async def test_why_nothing_found():
    llm, _, _ = make([], key="", gemini=_why_backend({"nothing_found": True, "sources": []}))
    w = await llm.why("RKLB", "Rocket Lab", "up", NOW - timedelta(minutes=30), NOW)
    assert w.verdict is None and w.step.reason == "no reason found"


async def test_why_backend_failure_never_raises():
    gem = research.FakeBackend(fail="timeout")
    llm, _, _ = make([], key="", gemini=gem)
    w = await llm.why("RKLB", "Rocket Lab", "up", NOW - timedelta(minutes=30), NOW)
    assert w.verdict is None and "gemini error" in w.step.reason


# ------------------------------------------------------------- free_json / health

async def test_free_json_never_escalates():
    llm, post, _ = make([(429, "r"), (429, "r")])
    d, err, _ = await llm.free_json("RKLB", "sys", "user", stage="listen_source_map")
    assert d is None and err == "free tier busy" and len(post.bodies) == 2


async def test_free_json_returns_dict():
    llm, _, _ = make([ok({"sources": [{"platform": "x", "handle": "RocketLab"}]})])
    d, err, model = await llm.free_json("RKLB", "sys", "user", stage="listen_source_map")
    assert err is None and d["sources"][0]["handle"] == "RocketLab" and model


def test_health_and_repr_never_show_key():
    llm, _, _ = make([], key="sk-or-secret-value")
    h = llm.health()
    assert h["openrouter"] is True and h["cap"] == 5.0 and "secret" not in repr(llm)
    assert "secret" not in repr(llm.openrouter) and "secret" not in json.dumps(h)


def test_build_llm_reads_keys(monkeypatch):
    class S:
        openrouter_api_key = "k"
        gemini_api_key = ""

    llm = L.build_llm(S(), lambda: settings())
    assert llm.openrouter.has_key and llm.gemini is None


def test_chunks():
    assert L.chunks(["a", "b", "c", "d"]) == [["a", "b", "c"], ["d"]]
    assert L.chunks([]) == [[]]


async def test_free_body_gives_reasoning_room_and_low_effort():
    llm, post, _ = make([ok(GOOD), ok(GOOD, model="openai/gpt-6-luna")])
    await llm.judge("RKLB", "R", item(), [], NOW)
    await llm.verdict("RKLB", "R", item(), [], [], NOW)
    free, paid = post.bodies
    assert free["max_tokens"] == L.FREE_MAX_TOKENS and free["reasoning"] == L.REASONING
    assert paid["max_tokens"] == L.MAX_TOKENS and paid["reasoning"] == L.REASONING


async def test_reasoning_model_out_of_tokens_is_failed_step():
    out = (200, {"model": "m:free", "choices": [{"message": {"content": ""},
                                                 "finish_reason": "length"}],
                 "usage": {"cost": 0}})
    llm, post, _ = make([out, out])
    v, step = await llm.judge("RKLB", "R", item(), [], NOW)
    assert v is None and step.ok is False and "free tier error: parse" in step.reason
    assert len(post.bodies) == 2                    # each free chunk tried once


# ---------------------- the replay of 2026-12-22: no OpenRouter credits on the account --

NO_CREDITS = (402, {"error": {"code": 402, "message": "Insufficient credits. This account "
                                                      "never purchased credits."}})


def _gem(payload):
    gem = research.FakeBackend(payload=None, tokens={"in": 100, "out": 50})

    async def extract(prompt, schema):
        return research.Extract(data=json.dumps(payload), tokens={"in": 100, "out": 50})
    gem.extract = extract
    return gem


async def test_paid_tier_refused_for_the_account_falls_back_to_gemini():
    llm, post, _ = make([(429, "rate"), (429, "rate"), NO_CREDITS, NO_CREDITS],
                        gemini=_gem(GOOD))
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v and v.tier == "gemini" and step.ok, step.reason
    v2, step2 = await llm.verdict("RKLB", "Rocket Lab", item(), [], [], NOW)
    assert v2 and v2.tier == "gemini" and step2.ok, step2.reason


async def test_paid_tier_refused_without_gemini_stays_a_failed_step():
    llm, post, _ = make([NO_CREDITS])
    v, step = await llm.verdict("RKLB", "Rocket Lab", item(), [], [], NOW)
    assert v is None and not step.ok and "(auth)" in step.reason


async def test_desk_gemini_fallback_decodes_json_text():
    tri = {"relevant": True, "market_wide": False, "market_direction": "none",
           "materiality": 0.8, "gist": "g", "sectors": [], "tickers": []}
    llm, post, _ = make([(429, {"error": {"code": 429,
                                          "message": "Rate limit exceeded: free-models-per-day"}})],
                        gemini=_gem(tri))
    data, err, model, tier, cost = await llm.desk_json("*", "sys", "user", {}, stage="listen_desk")
    assert err is None and tier == "gemini" and data["materiality"] == 0.8


# --------------------------------------- free-vs-paid routing (2026-12-22) --

def test_default_free_list_and_timeout():
    from app.path_a.listen.settings import DEFAULT_FREE_MODELS, RETIRED_FREE_MODELS
    assert DEFAULT_FREE_MODELS == ("z-ai/glm-5.3:free", "nvidia/nemotron-3-ultra-550b-a55b:free",
                                   "openrouter/free")
    assert not RETIRED_FREE_MODELS & set(DEFAULT_FREE_MODELS)
    assert LLMSettings().free_timeout_s == 18.0


def test_old_row_with_retired_models_still_loads():
    from app.path_a.listen import settings as S
    warn: list[str] = []
    got = S._llm({"free_models": ["prime-intellect/intellect-4:free", "z-ai/glm-5.3:free",
                                  "google/gemma-4-31b-it:free"]}, warn)
    assert got.free_models == ("z-ai/glm-5.3:free",)
    assert any("retired" in w for w in warn)
    warn2: list[str] = []
    only_old = S._llm({"free_models": ["google/gemma-4-31b-it:free"]}, warn2)
    assert only_old.free_models == S.DEFAULT_FREE_MODELS


async def test_verdict_goes_to_gemini_first_not_openrouter_paid():
    llm, post, _ = make([ok(GOOD, model="google/gemini-3.5-flash-lite")], gemini=_gem(GOOD))
    v, step = await llm.verdict("RKLB", "Rocket Lab", item(), [], [], NOW)
    assert v and v.tier == "gemini" and step.ok and not post.bodies


async def test_verdict_gemini_bad_output_falls_back_to_openrouter_paid():
    llm, post, _ = make([ok(GOOD, model="google/gemini-3.5-flash-lite", cost=0.001)],
                        gemini=_gem({"nonsense": True}))
    v, step = await llm.verdict("RKLB", "Rocket Lab", item(), [], [], NOW)
    assert v and v.tier == "paid" and step.data["fallback"] is True
    assert post.bodies[0]["models"] == list(settings().llm.paid_models)


async def test_verdict_cost_cap_does_not_fall_back_to_paid():
    llm, post, _ = make([ok(GOOD)], gemini=_gem(GOOD), s=settings(daily_cap_usd=1.0))
    llm.seed_spend(1.0)
    v, step = await llm.verdict("RKLB", "Rocket Lab", item(), [], [], NOW)
    assert v is None and step.reason == "cost cap" and not post.bodies


async def test_judge_free_busy_goes_to_gemini_not_openrouter_paid():
    llm, post, _ = make([(429, "rate"), (429, "rate")], gemini=_gem(GOOD))
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v and v.tier == "gemini" and step.ok
    assert len(post.bodies) == 2                          # the two free chunks only
    assert all(m.endswith(":free") or m == "openrouter/free"
               for b in post.bodies for m in b["models"])


# ------------- 2026-12-23: the free models timed out all morning; 19 items went unjudged --

def _slow(gemini=None, s=None):
    """Every free request hangs past its timeout."""
    return make([(0, httpx.ReadTimeout("slow")) for _ in range(8)], gemini=gemini, s=s)


async def test_free_timeout_is_judged_by_gemini_and_the_free_tier_rests():
    llm, post, _ = _slow(gemini=_gem(GOOD))
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v and v.tier == "gemini" and step.ok
    n = len(post.bodies)
    assert n >= 1 and llm.free_busy() and llm.health()["free_down"] == 1
    assert "timeout" in llm.health()["last_free_error"]
    assert "free models not answering (free tier error: timeout)" in llm.state()[1]
    # the next item does not wait out the timeout first
    v2, step2 = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v2 and v2.tier == "gemini" and len(post.bodies) == n


async def test_free_5xx_and_unreadable_answers_are_judged_by_gemini():
    llm, post, _ = make([(500, "boom"), (500, "boom")], gemini=_gem(GOOD))
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v and v.tier == "gemini" and len(post.bodies) == 2
    llm, post, _ = make([ok("I think it's good news")], gemini=_gem(GOOD))
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v and v.tier == "gemini"
    llm, post, _ = make([(401, "bad key")], gemini=_gem(GOOD))
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v and v.tier == "gemini" and len(post.bodies) == 1


async def test_free_timeout_without_gemini_is_a_failed_step_never_the_paid_tier():
    llm, post, _ = _slow()
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and step.ok is False and step.reason == "free tier error: timeout"
    assert all(m.endswith(":free") or m == "openrouter/free"
               for b in post.bodies for m in b["models"])
    assert not llm.free_busy()                      # nobody else to ask: keep trying


async def test_a_closed_window_is_not_handed_to_gemini():
    gem = _gem(GOOD)
    llm, post, _ = make([ok(GOOD)], gemini=gem)
    llm._window_open = lambda: False
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and step.reason == "listening window closed" and not post.bodies


async def test_desk_triage_goes_to_gemini_when_the_free_tier_is_slow():
    llm, post, _ = _slow(gemini=_gem({"tickers": ["NVDA"]}))
    data, err, model, tier, _ = await llm.desk_json("*", "sys", "user", {"type": "object"},
                                                    stage="listen_desk")
    assert data == {"tickers": ["NVDA"]} and err is None and tier == "gemini"
    # the source map's free call still reports the free tier's own error
    llm2, _, _ = _slow()
    d, err2, _ = await llm2.free_json("RKLB", "sys", "user", stage="listen_source_map")
    assert d is None and err2 == "free tier error: timeout"


async def test_the_free_tier_rests_only_after_gemini_actually_answered():
    """Review 2026-12-23, MED: with Gemini unable to answer (the cap is used up) a
    slow free call must not stop the next items from asking the free models."""
    slow = (0, httpx.ReadTimeout("slow"))
    llm, post, _ = make([slow, slow, ok(GOOD)], gemini=_gem(GOOD),
                        s=settings(daily_cap_usd=1.0))
    llm.seed_spend(1.0)                                       # the cap is reached
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and step.reason == "cost cap" and not llm.free_busy()
    v2, step2 = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v2 is not None and v2.tier == "free" and len(post.bodies) == 3


async def test_a_window_that_closes_between_chunks_is_not_counted_as_an_outage():
    opened = [True]
    llm, post, _ = make([(500, "boom"), ok(GOOD)], gemini=_gem(GOOD))
    real = llm.openrouter.chat

    async def chat(*a, **k):
        try:
            return await real(*a, **k)
        finally:
            opened[0] = False                                 # closes after the first chunk
    llm.openrouter.chat = chat
    llm._window_open = lambda: opened[0]
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v is None and step.reason == "listening window closed"
    assert llm.free_down == 0 and not llm.free_busy() and len(post.bodies) == 1


async def test_a_call_waiting_while_the_rest_starts_does_not_wait_out_more_timeouts():
    slow = (0, httpx.ReadTimeout("slow"))
    llm, post, _ = make([slow, slow, slow], gemini=_gem(GOOD))
    real = llm.openrouter.chat

    async def chat(*a, **k):
        try:
            return await real(*a, **k)
        finally:
            llm._rest_free()                                  # another item's outage, meanwhile
    llm.openrouter.chat = chat
    v, step = await llm.judge("RKLB", "Rocket Lab", item(), [], NOW)
    assert v and v.tier == "gemini" and len(post.bodies) == 1  # the second chunk was skipped
