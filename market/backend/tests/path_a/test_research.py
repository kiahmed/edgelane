"""Path A research (spec §5A step 2, §7.3, §7.5, §11, §14 contract tests).

Fake backends return stale, undated, empty, malformed and contradictory answers;
the engine must degrade as specified. No network.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.path_a.contracts import EventType
from app.path_a.prompts import ET
from app.path_a.research import (
    BackendError, CostLedger, CostPolicy, FakeBackend, GeminiBackend,
    OpenAIBackend, PageTime, RawSource, Researcher, call_cost_usd,
    clean_cause, in_openai_blackout, map_direction,
    map_event_type, parse_dt, post_json, published_time_from_html, to_unit,
    validate_extract, verify_sources, x_post_time, _X_EPOCH_MS)

NOW = datetime(2026, 12, 21, 7, 45, tzinfo=ET)
WS = NOW - timedelta(minutes=60)                   # 06:45 ET
FRESH = NOW - timedelta(minutes=10)
STALE = NOW - timedelta(hours=5)


def _fetch_map(m: dict):
    async def fetch(url):
        v = m.get(url)
        if v is None:
            return None
        if isinstance(v, PageTime):
            return v
        return PageTime(v, True, url)
    return fetch


def _payload(**kw):
    base = {"nothing_found": False, "cause": "FDA approves label expansion for lead drug",
            "event_type": "regulatory", "direction": "up", "novelty": 0.9,
            "credibility": 0.8, "sources": [
                {"url": "https://news.test/a", "publisher": "Wire",
                 "published_at": FRESH.isoformat(), "quote": "The FDA approved ..."}]}
    base.update(kw)
    return base


def _r(payload=None, fetch=None, **kw) -> Researcher:
    be = kw.pop("backend", None) or FakeBackend(payload=payload)
    return Researcher({"fake": be}, fetch=fetch, clock=lambda: NOW, **kw)


async def _explain(r, backend="fake", now=NOW, **kw):
    return await r.explain("XYZ", "XYZ moved +4.0 % in 6 minutes at 07:39 ET.", WS,
                           backend, now=now, **kw)


# ---------------------------------------------------------------- validator units

@pytest.mark.parametrize("v,exp,resc", [
    (0.7, 0.7, False), (1, 1.0, False), (7, 0.7, True), (10, 1.0, True),
    (85, 0.85, True), (250, 1.0, True), (-3, 0.0, False), ("x", 0.0, True),
    (None, 0.0, True), (float("nan"), 0.0, True)])
def test_to_unit_rescales_and_clamps(v, exp, resc):
    got, r = to_unit(v)
    assert got == pytest.approx(exp) and r is resc


@pytest.mark.parametrize("raw,exp", [
    ("regulatory", EventType.REGULATORY), ("M&A", EventType.MNA),
    ("merger agreement", EventType.MNA), ("Analyst upgrade", EventType.ANALYST),
    ("FDA approval", EventType.REGULATORY), ("macro_sector", EventType.MACRO),
    ("tweet by CEO", EventType.KEY_PERSON), ("CEO steps down", EventType.EXEC_CHANGE), ("none", EventType.NONE),
    ("", EventType.OTHER), ("weird thing", EventType.OTHER),
    ("share repurchase", EventType.BUYBACK), ("secondary offering", EventType.OFFERING)])
def test_map_event_type(raw, exp):
    assert map_event_type(raw) is exp


def test_map_direction():
    assert map_direction("Bullish") == "up"
    assert map_direction("down") == "down"
    assert map_direction("sideways") == "none"
    assert map_direction(None) == "none"


def test_clean_cause_never_empty_and_capped():
    assert clean_cause("", fallback="no new catalyst in window") == "no new catalyst in window"
    assert clean_cause("CAUSE: a b c", fallback="x") == "a b c"
    long = " ".join(f"w{i}" for i in range(30))
    assert len(clean_cause(long, fallback="x").split()) == 12


def test_validate_extract_malformed_variants():
    assert validate_extract("not json at all") is None
    assert validate_extract(42) is None
    assert validate_extract([1, 2]) is None
    v = validate_extract('```json\n{"cause": "", "sources": "nope"}\n```')
    assert v is not None and v.cause == "unexplained move, cause unclear"
    assert "bad_sources_field" in v.flags
    v = validate_extract([{"nothing_found": "yes"}])
    assert v.nothing_found and v.cause == "no new catalyst in window"
    v = validate_extract({"sources": [{"url": "javascript:alert(1)"}, 7, "https://ok.test/x"]})
    assert [s.url for s in v.sources] == ["https://ok.test/x"]
    assert v.sources[0].publisher == "ok.test"
    assert {"bad_source_url", "bad_source"} <= set(v.flags)


# ---------------------------------------------------------------- date parsing

def test_parse_dt_forms():
    dt, p = parse_dt("2026-12-21T12:30:00Z")
    assert p and dt == datetime(2026, 12, 21, 12, 30, tzinfo=timezone.utc)
    dt, p = parse_dt("2026-12-21T07:30:00-0500")
    assert p and dt.astimezone(timezone.utc).hour == 12
    dt, p = parse_dt("2026-12-21")
    assert not p and dt.tzinfo is ET
    dt, p = parse_dt("2026-12-21 07:30")
    assert not p
    dt, p = parse_dt("Mon, 21 Dec 2026 12:30:00 GMT")
    assert p and dt.hour == 12
    assert parse_dt("unknown") is None and parse_dt("") is None and parse_dt("soon") is None


def test_published_time_from_html_priority():
    html = ('<html><head><meta property="article:published_time" content="2026-12-21T12:00:00Z">'
            '<script type="application/ld+json">{"datePublished":"2020-01-01T00:00:00Z"}</script>'
            '</head><body><time datetime="2019-01-01">x</time></body></html>')
    assert published_time_from_html(html)[0].year == 2026
    ld = ('<script type="application/ld+json">{"@graph":[{"@type":"WebPage"},'
          '{"@type":"NewsArticle","datePublished":"2026-12-21T11:00:00+00:00"}]}</script>')
    assert published_time_from_html(ld)[0].hour == 11
    assert published_time_from_html('<time datetime="2026-12-20T10:00:00Z">')[0].day == 20
    assert published_time_from_html("<p>no dates</p>") is None
    assert published_time_from_html('<script type="application/ld+json">{bad</script>') is None


def test_x_post_time_from_snowflake():
    t = datetime(2026, 12, 21, 12, 40, tzinfo=timezone.utc)
    sid = (int(t.timestamp() * 1000) - _X_EPOCH_MS) << 22
    assert x_post_time(f"https://x.com/someone/status/{sid}") == t
    assert x_post_time(f"https://twitter.com/a/status/{sid}?s=20") == t
    assert x_post_time("https://news.test/status/123456789012345678") is None
    assert x_post_time(f"https://box.com/a/status/{sid}") is None      # not x.com


# ---------------------------------------------------------------- verify_sources rules

def _raw(url, claimed=None, precise=True):
    return RawSource(url, "Pub", claimed, precise, "q")


async def test_verify_sources_rules():
    raw = [
        _raw("https://a.test/fresh"),                          # page says fresh → verified
        _raw("https://a.test/stale"),                          # page says stale → dropped
        _raw("https://a.test/undated", FRESH),                 # no page time → unverified
        _raw("https://a.test/claimed-stale", STALE),           # own claim stale → dropped
        _raw("https://a.test/yesterday"),                      # page date-only, day before
        _raw("https://a.test/today-date"),                     # page date-only, same day
        _raw("https://a.test/future"),                         # page in the future
        _raw("https://a.test/fresh"),                          # duplicate
    ]
    fetch = _fetch_map({
        "https://a.test/fresh": FRESH, "https://a.test/stale": STALE,
        "https://a.test/yesterday": PageTime(datetime(2026, 12, 20, tzinfo=ET), False, ""),
        "https://a.test/today-date": PageTime(datetime(2026, 12, 21, tzinfo=ET), False, ""),
        "https://a.test/future": NOW + timedelta(hours=3)})
    kept, dropped, flags = await verify_sources(raw, WS, NOW, fetch)
    by = {s.url: s for s in kept}
    assert dropped == 4
    assert set(by) == {"https://a.test/fresh", "https://a.test/undated",
                       "https://a.test/today-date"}
    assert by["https://a.test/fresh"].verified and by["https://a.test/fresh"].published_at == FRESH
    assert not by["https://a.test/undated"].verified
    assert by["https://a.test/undated"].published_at == FRESH
    assert not by["https://a.test/today-date"].verified
    assert "future_publish_time" in flags and "dropped_stale:4" in flags


async def test_verify_sources_drops_claimed_future_and_homepages():
    raw = [_raw("https://a.test/later", NOW + timedelta(hours=2)),
           _raw("https://tradingkey.test", FRESH), _raw("https://b.test/", FRESH)]
    kept, dropped, flags = await verify_sources(raw, WS, NOW, _fetch_map({}))
    assert kept == [] and dropped == 1
    assert "future_publish_time" in flags and flags.count("not_an_article") == 2


async def test_verify_sources_drops_dead_links():
    fetch = _fetch_map({"https://a.test/made-up": PageTime(None, False, "", 404)})
    kept, dropped, flags = await verify_sources(
        [_raw("https://a.test/made-up", FRESH), _raw("https://a.test/blocked", FRESH)],
        WS, NOW, fetch)
    assert [s.url for s in kept] == ["https://a.test/blocked"] and dropped == 0
    assert "dead_link" in flags


def _feed(t, headline="Citi cuts Strategy price target to $105 on quantum computing risk",
          url="https://feed.test/citi", origin="feed"):
    from app.path_a.contracts import NewsItem, Source
    return NewsItem("XYZ", EventType.ANALYST, headline, t, "down", 1, 1, 0.9,
                    [Source(url, "FeedWire", t, "", True)], origin=origin)


def test_cross_check_feed_by_url_and_by_headline():
    from app.path_a.contracts import Source
    from app.path_a.research import cross_check_feed
    kept = [Source("https://www.feed.test/citi/", "FeedWire", None, "q", False)]
    out, d, fl = cross_check_feed(kept, "x", [_feed(FRESH)], WS, NOW)
    assert out[0].verified and out[0].published_at == FRESH and "verified_via_feed" in fl
    assert out[0].origin == "feed"
    out, d, _ = cross_check_feed(kept, "x", [_feed(STALE)], WS, NOW)
    assert out == [] and d == 1                                   # feed says stale
    cause = "Citi slashed price target 56% to $105 citing quantum risks"
    other = [Source("https://blog.test/p", "Blog", None, "", False)]
    kw = {"ticker": "XYZ", "direction": "down"}
    out, d, fl = cross_check_feed(other, cause, [_feed(FRESH, url="https://f.test/2")], WS, NOW, **kw)
    assert len(out) == 2 and out[1].verified and out[1].url == "https://f.test/2"
    assert out[1].origin == "feed_match" and fl == ["feed_match"]
    out, _, fl = cross_check_feed(other, "Moderna vaccine data", [_feed(FRESH)], WS, NOW, **kw)
    assert len(out) == 1 and not fl                               # unrelated headline
    out, _, fl = cross_check_feed(other, cause, [_feed(FRESH, origin="search")], WS, NOW, **kw)
    assert len(out) == 1                                          # LLM-dated items don't verify


# feed_match rejections (review 2026-12-20): a word match alone must not verify.
CITI = "Citi slashed price target 56% to $105 citing quantum risks"


def _fm(item, **kw):
    from app.path_a.contracts import Source
    from app.path_a.research import cross_check_feed
    args = {"ticker": "XYZ", "direction": "down"} | kw
    other = [Source("https://blog.test/p", "Blog", None, "", False)]
    out, _, fl = cross_check_feed(other, CITI, [item], WS, NOW, **args)
    return [s for s in out if s.origin == "feed_match"], fl


def _item(**kw):
    from dataclasses import replace
    return replace(_feed(FRESH, url="https://f.test/2"), **kw)


def test_feed_match_accepted_when_all_rules_hold():
    added, fl = _fm(_item())
    assert len(added) == 1 and added[0].verified and fl == ["feed_match"]


def test_feed_match_rejects_item_not_naming_ticker():
    added, _ = _fm(_item(ticker="ABC"))                          # other symbol, no name
    assert added == []
    added, _ = _fm(_item(relevance=0.5))                         # weakly tagged, not named
    assert added == []


def test_feed_match_accepts_ticker_word_or_alias_in_headline():
    h = "Citi cuts XYZ price target to $105 on quantum computing risk"
    assert len(_fm(_item(ticker="ABC", headline=h))[0]) == 1
    h2 = "Citi cuts Strategy price target to $105 on quantum computing risk"
    assert len(_fm(_item(ticker="ABC", headline=h2), aliases=["Strategy"])[0]) == 1


def test_feed_match_ticker_inside_another_word_does_not_count():
    from app.path_a.research import names_ticker
    h = "Citi cuts AMDOCS price target to $105 on quantum computing risk"
    it = _item(ticker="", relevance=0.0, headline=h)
    assert not names_ticker(it, "AMD")
    assert names_ticker(_item(ticker="", relevance=0.0, headline="AMD falls after Citi cut"), "AMD")
    assert _fm(it, ticker="AMD")[0] == []


def test_feed_match_rejects_direction_mismatch_or_none():
    assert _fm(_item(), direction="up")[0] == []                  # item says down
    assert _fm(_item(), direction="none")[0] == []
    assert _fm(_item(direction="none"))[0] == []                  # item has no direction
    assert _fm(_item(direction="neutral"))[0] == []


def test_feed_match_rejects_provider_time_outside_window():
    assert _fm(_item(published_at=WS - timedelta(minutes=1)))[0] == []
    assert _fm(_item(published_at=NOW + timedelta(minutes=5)))[0] == []
    assert len(_fm(_item(published_at=WS))[0]) == 1


async def test_explain_feed_verifies_when_pages_refuse():
    p = _payload(cause="Citi slashed price target 56% to $105 citing quantum risks",
                 event_type="analyst", direction="down")
    e = await _explain(_r(p, _fetch_map({})), feed=[_feed(FRESH)])
    assert any(s.verified for s in e.sources) and "feed_match" in e.flags
    assert [s.origin for s in e.sources if s.verified] == ["feed_match"]
    e = await _explain(_r(dict(p, direction="up"), _fetch_map({})), feed=[_feed(FRESH)])
    assert not any(s.verified for s in e.sources)                 # direction disagrees


async def test_verify_sources_x_post_needs_no_fetch():
    t = NOW - timedelta(minutes=5)
    sid = (int(t.timestamp() * 1000) - _X_EPOCH_MS) << 22
    kept, dropped, _ = await verify_sources([_raw(f"https://x.com/a/status/{sid}")], WS, NOW, None)
    assert kept[0].verified and dropped == 0


async def test_verify_sources_fetch_exception_is_unknown():
    async def boom(url):
        raise RuntimeError("x")
    kept, dropped, _ = await verify_sources([_raw("https://a.test/z")], WS, NOW, boom)
    assert len(kept) == 1 and not kept[0].verified and dropped == 0


# ---------------------------------------------------------------- explain contract tests

async def test_explain_clean_verified():
    r = _r(_payload(), _fetch_map({"https://news.test/a": FRESH}))
    e = await _explain(r)
    assert e.error is None and not e.nothing_found
    assert e.event_type is EventType.REGULATORY and e.direction == "up"
    assert e.sources[0].verified and e.dropped_sources == 0
    assert e.cause == "FDA approves label expansion for lead drug"
    assert e.backend == "fake" and e.prompt_version == "explain_v1"
    assert e.latency_s >= 0


async def test_explain_stale_answer_degrades_to_nothing_new():
    r = _r(_payload(), _fetch_map({"https://news.test/a": STALE}))
    e = await _explain(r)
    assert e.nothing_found and e.event_type is EventType.NONE and e.direction == "none"
    assert e.dropped_sources == 1 and e.sources == []
    assert "all_sources_stale" in e.flags and e.cause.startswith("stale:")
    assert e.error is None


async def test_explain_undated_kept_unverified():
    p = _payload(sources=[{"url": "https://news.test/a", "publisher": "Wire",
                           "published_at": "unknown", "quote": "q"}])
    e = await _explain(_r(p, _fetch_map({})))
    assert not e.nothing_found and len(e.sources) == 1
    assert not e.sources[0].verified and e.sources[0].published_at is None


async def test_explain_empty_answer_is_nothing_new_not_error():
    p = {"nothing_found": True, "cause": "", "event_type": "none", "direction": "none",
         "novelty": 0, "credibility": 0, "sources": []}
    e = await _explain(_r(p))
    assert e.nothing_found and e.error is None
    assert e.cause == "no new catalyst in window" and e.event_type is EventType.NONE


async def test_explain_malformed_answer_is_error():
    e = await _explain(_r("{{{ not json"))
    assert e.error == "malformed_extract" and not e.nothing_found
    assert e.cause and e.event_type is EventType.NONE and e.credibility == 0


async def test_explain_missing_fields_fill_defaults():
    e = await _explain(_r({"cause": "Guidance raised", "event_type": "outlook"}))
    assert e.error is None and e.event_type is EventType.GUIDANCE
    assert "no_sources_cited" in e.flags and e.credibility <= 0.2


async def test_explain_contradiction_nothing_found_with_verified_source():
    p = _payload(nothing_found=True, credibility=0.9)
    e = await _explain(_r(p, _fetch_map({"https://news.test/a": FRESH})))
    assert not e.nothing_found and e.credibility <= 0.3
    assert "contradiction:nothing_found_with_sources" in e.flags


async def test_explain_contradiction_nothing_found_with_unverified_source():
    p = _payload(nothing_found=True)
    e = await _explain(_r(p, _fetch_map({})))
    assert e.nothing_found and e.event_type is EventType.NONE
    assert "contradiction:nothing_found_with_sources" in e.flags


async def test_explain_contradiction_found_but_type_none():
    e = await _explain(_r(_payload(event_type="none"), _fetch_map({"https://news.test/a": FRESH})))
    assert e.event_type is EventType.OTHER and "contradiction:found_with_type_none" in e.flags


async def test_explain_rescales_scores():
    e = await _explain(_r(_payload(novelty=8, credibility=85),
                          _fetch_map({"https://news.test/a": FRESH})))
    assert e.novelty == pytest.approx(0.8) and e.credibility == pytest.approx(0.85)
    assert "score_rescaled" in e.flags


async def test_explain_falls_back_to_grounding_chunks():
    be = FakeBackend(payload=_payload(sources=[]),
                     grounding=[("https://g.test/1", "g.test")])
    e = await _explain(_r(backend=be, fetch=_fetch_map({"https://g.test/1": FRESH})))
    assert "sources_from_grounding" in e.flags and e.sources[0].verified


async def test_explain_unknown_prompt_version():
    e = await _explain(_r(_payload()), prompt_version="nope")
    assert e.error == "unknown_prompt_version"
    e = await _explain(_r(_payload()), prompt_version="digest_v1")
    assert e.error == "not_an_explain_prompt"


async def test_explain_backend_failure_and_429_backoff():
    be = FakeBackend(fail="rate_limited", retry_after=60)
    r = _r(backend=be)
    e1 = await _explain(r)
    assert e1.error == "rate_limited"
    e2 = await _explain(r)
    assert e2.error == "rate_limited_backoff" and be.calls == 1   # cooled off, not called
    e3 = await _explain(_r(backend=FakeBackend(fail="timeout")))
    assert e3.error == "timeout" and not e3.nothing_found


async def test_explain_backend_crash_never_raises():
    class Crashy(FakeBackend):
        async def grounded(self, prompt):
            raise ZeroDivisionError
    e = await _explain(_r(backend=Crashy()))
    assert e.error.startswith("backend_crash")


async def test_openai_blackout_0920_0945():
    be = FakeBackend(payload=_payload())
    be.name = "openai"
    be.timeout = 20.0                                   # call may run 2 × 20 s
    clk = {"t": NOW}
    r = Researcher({"openai": be}, fetch=None, clock=lambda: clk["t"])
    for hh, mm, blocked in [(9, 18, False), (9, 20, True), (9, 44, True), (9, 45, False)]:
        now = datetime(2026, 12, 21, hh, mm, tzinfo=ET)
        clk["t"] = now
        assert in_openai_blackout(now) is blocked
        e = await r.explain("XYZ", "m", now - timedelta(hours=1), "openai", now=now)
        assert (e.error == "openai_blackout_0920_0945") is blocked
    assert be.calls == 2
    clk["t"] = now = datetime(2026, 12, 21, 9, 19, 30, tzinfo=ET)   # would run into 09:20
    e = await r.explain("XYZ", "m", now - timedelta(hours=1), "openai", now=now)
    assert e.error == "openai_blackout_0920_0945" and be.calls == 2
    assert in_openai_blackout(datetime(2026, 12, 21, 14, 30, tzinfo=timezone.utc))


# ---------------------------------------------------------------- cost cap

def test_ledger_priority_thresholds():
    led = CostLedger(CostPolicy(daily_cap_usd=1.0))
    led.add(0.69, NOW)
    assert led.allows("low", NOW) and led.allows("normal", NOW)
    led.add(0.01, NOW)                                             # 70 %
    assert not led.allows("low", NOW) and led.allows("normal", NOW)
    led.add(0.20, NOW)                                             # 90 %
    assert not led.allows("normal", NOW) and led.allows("breaking", NOW)
    assert not led.allows("breaking", NOW, est_usd=0.2)            # would pass 100 %
    led.add(0.10, NOW)                                             # 100 %
    assert not led.allows("breaking", NOW)
    led.set_cap(5)
    assert led.allows("low", NOW)


def test_ledger_resets_at_0400_et():
    led = CostLedger(CostPolicy(daily_cap_usd=1.0))
    d1 = datetime(2026, 12, 21, 3, 59, tzinfo=ET)
    led.add(1.0, d1)
    assert not led.allows("breaking", d1)
    assert not led.allows("breaking", datetime(2026, 12, 20, 23, 0, tzinfo=ET))
    assert led.allows("breaking", datetime(2026, 12, 21, 4, 0, tzinfo=ET))
    assert led.spent(datetime(2026, 12, 21, 4, 0, tzinfo=ET)) == 0


async def test_explain_respects_cost_cap_and_records_cost():
    be = FakeBackend(payload=_payload(), model="gemini-3.8-flash",
                     tokens={"in": 1000, "out": 200, "think": 0}, searches=2)
    be.search_usd = 0.014
    r = Researcher({"fake": be}, fetch=None, ledger=CostLedger(CostPolicy(daily_cap_usd=0.07)),
                   clock=lambda: NOW)
    e = await _explain(r)
    exp = 2 * call_cost_usd("gemini-3.8-flash", {"in": 1000, "out": 200}) + 2 * 0.014
    assert e.cost_usd == pytest.approx(exp)
    assert r.ledger.spent(NOW) == pytest.approx(exp)
    e2 = await _explain(r)                                         # 2 × 0.031 ≤ 0.07
    assert e2.error is None
    e3 = await _explain(r)                                         # 3 × 0.031 > 0.07
    assert e3.error == "cost_cap" and be.calls == 2
    e4 = await _explain(r, priority="low")
    assert e4.error == "cost_cap"
    assert r.calls[0]["cost_usd"] == pytest.approx(exp)


def test_call_cost_usd():
    c = call_cost_usd("gemini-3.8-flash", {"in": 1_000_000, "out": 0, "think": 1_000_000},
                      searches=10, search_usd=0.014)
    assert c == pytest.approx(0.75 + 3.75 + 0.14)
    assert call_cost_usd("unknown-model", {"in": 1_000_000}) == pytest.approx(1.0)


async def test_concurrency_limit():
    state = {"now": 0, "max": 0}

    class Slow(FakeBackend):
        async def grounded(self, prompt):
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            await asyncio.sleep(0.02)
            state["now"] -= 1
            return await super().grounded(prompt)

    r = Researcher({"fake": Slow(payload=_payload())}, fetch=None, max_concurrent=2)
    out = await asyncio.gather(*(_explain(r) for _ in range(6)))
    assert len(out) == 6 and state["max"] == 2


# ---------------------------------------------------------------- HTTP seam + parsers

def _resp(status, body=None, headers=None, text=None):
    req = httpx.Request("POST", "https://api.test")
    if body is not None:
        return httpx.Response(status, json=body, headers=headers, request=req)
    return httpx.Response(status, text=text or "", headers=headers, request=req)


async def test_post_json_retries_429_then_succeeds():
    seq = [_resp(429, {"e": 1}, {"retry-after": "1"}), _resp(503, {"e": 2}), _resp(200, {"ok": 1})]
    waits = []

    async def post(url, h, b, t):
        return seq.pop(0)

    async def sleep(s):
        waits.append(s)

    assert await post_json("u", {}, {}, timeout=1, post=post, sleep=sleep) == {"ok": 1}
    assert len(waits) == 2 and 1.0 <= waits[0] <= 1.5


async def test_post_json_long_retry_after_gives_up_with_hint():
    async def post(url, h, b, t):
        return _resp(429, {"e": 1}, {"retry-after": "120"})
    with pytest.raises(BackendError) as ei:
        await post_json("u", {}, {}, timeout=1, post=post, sleep=None)
    assert ei.value.kind == "rate_limited" and ei.value.retry_after == 120


async def test_post_json_400_not_retried_and_connect_error_retried():
    calls = {"n": 0}

    async def bad(url, h, b, t):
        calls["n"] += 1
        return _resp(400, text="bad request")
    with pytest.raises(BackendError) as ei:
        await post_json("u", {}, {}, timeout=1, post=bad)
    assert ei.value.kind == "http" and calls["n"] == 1

    async def conn(url, h, b, t):
        calls["n"] += 1
        raise httpx.ConnectError("refused")

    async def nosleep(s):
        pass
    calls["n"] = 0
    with pytest.raises(BackendError) as ei:
        await post_json("u", {}, {}, timeout=1, post=conn, sleep=nosleep)
    assert ei.value.kind == "network" and calls["n"] == 3


async def test_gemini_backend_parses_grounding_and_tokens():
    bodies = []
    ground = {"candidates": [{"content": {"parts": [{"text": "CAUSE: x", "thought": False},
                                                     {"text": "hidden", "thought": True}]},
                              "groundingMetadata": {
                                  "webSearchQueries": ["xyz news", "xyz fda"],
                                  "groundingChunks": [{"web": {"uri": "https://r.test/1", "title": "r.test"}}]}}],
              "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50,
                                "thoughtsTokenCount": 30}}
    ext = {"candidates": [{"content": {"parts": [{"text": '{"cause": "y"}'}]}}],
           "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5}}
    seq = [_resp(200, ground), _resp(200, ext)]

    async def post(url, h, b, t):
        bodies.append((url, h, b))
        return seq.pop(0)

    g = GeminiBackend("KEY", post=post)
    n = await g.grounded("prompt")
    assert n.text == "CAUSE: x" and n.searches == 2
    assert n.grounding == [("https://r.test/1", "r.test")]
    assert n.tokens == {"in": 100, "out": 50, "think": 30}
    x = await g.extract("p2", {"type": "object", "properties": {"cause": {"type": "string"}}})
    assert x.data == '{"cause": "y"}'
    assert bodies[0][2]["tools"] == [{"google_search": {}}]
    assert "tools" not in bodies[1][2]
    assert bodies[1][2]["generationConfig"]["responseSchema"]["propertyOrdering"] == ["cause"]
    assert "gemini-3.8-flash:generateContent" in bodies[0][0]


async def test_openai_backend_parses_output_and_citations():
    body = {"output": [{"type": "web_search_call"},
                       {"type": "message", "content": [{"type": "output_text", "text": "note",
                        "annotations": [{"type": "url_citation", "url": "https://o.test/1", "title": "t"}]}]}],
            "usage": {"input_tokens": 1000, "output_tokens": 300,
                      "output_tokens_details": {"reasoning_tokens": 100}}}

    async def post(url, h, b, t):
        return _resp(200, body)

    o = OpenAIBackend("KEY", post=post, clock=lambda: NOW)
    n = await o.grounded("p")
    assert n.text == "note" and n.grounding == [("https://o.test/1", "t")] and n.searches == 1
    assert n.tokens == {"in": 1000, "out": 200, "think": 100}


def test_call_log_is_bounded():
    from app.path_a import research as _r
    r = _r.Researcher({})
    assert r.calls.maxlen == _r.CALL_LOG_MAX
    for i in range(_r.CALL_LOG_MAX + 50):
        r.calls.append({"i": i})
    assert len(r.calls) == _r.CALL_LOG_MAX and r.calls[0]["i"] == 50
