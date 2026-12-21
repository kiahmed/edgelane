"""Path A research guards (review 2026-12-20): SSRF-safe date fetch, hard cost cap
under concurrency, wall-clock ``now``, OpenAI blackout on every retry.

Resolver and transport are mocked — no DNS, no network.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.path_a.prompts import ET
from app.path_a.research import (
    BackendError, CallBounds, CostLedger, CostPolicy, FakeBackend, GeminiBackend,
    OpenAIBackend, Researcher, UnsafeURL, check_url_shape, exceeds,
    fetch_published_time, openai_window_blocked, post_json, resolve_public,
    upper_bound_usd)

NOW = datetime(2026, 12, 21, 7, 45, tzinfo=ET)
WS = NOW - timedelta(minutes=60)
PUBLIC_IP = "93.184.216.34"
HTML = '<meta property="article:published_time" content="2026-12-21T12:30:00Z">'


def _resolver(table: dict, calls: list | None = None):
    async def resolve(host, port):
        if calls is not None:
            calls.append(host)
        if host not in table:
            raise OSError("NXDOMAIN")
        return table[host]
    return resolve


def _transport(seen: list, handler=None):
    def h(req: httpx.Request):
        seen.append(req)
        if handler:
            return handler(req)
        return httpx.Response(200, headers={"content-type": "text/html"}, content=HTML.encode())
    return httpx.MockTransport(h)


# ---------------------------------------------------------------- URL shape (static)

@pytest.mark.parametrize("url", [
    "http://edgelane-backend:8789/status",          # Docker service names
    "http://facades-levels-engine:8791/",
    "http://postiz-postgres:5432/",
    "http://edgelane-backend/status",               # single label, default port
    "http://2130706433/",                           # numeric loopback forms
    "http://0x7f000001/",
    "http://127.1/",
    "http://0/",
    "http://0.0.0.0/",
    "http://127.0.0.1/",
    "http://[::1]/",
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.5/", "http://192.168.1.1/", "http://100.64.0.1/",
    "http://localhost/", "http://svc.internal/", "http://printer.local/",
    "https://www.reuters.com:8443/x",               # any port but 80/443
    "https://www.reuters.com:22/x",
    "ftp://www.reuters.com/x", "file:///etc/passwd",
    "https://user:pw@www.reuters.com/x",
])
def test_url_shape_refuses(url):
    with pytest.raises(UnsafeURL):
        check_url_shape(url)


@pytest.mark.parametrize("url,port", [
    ("https://www.reuters.com/markets/x", 443),
    ("http://www.reuters.com:80/x", 80),
    ("https://www.reuters.com:443/x", 443),
    (f"https://{PUBLIC_IP}/x", 443),
])
def test_url_shape_allows_public(url, port):
    assert check_url_shape(url)[2] == port


# ---------------------------------------------------------------- DNS answers

@pytest.mark.parametrize("answers", [
    ["127.0.0.1"],                                   # localtest.me
    ["127.0.0.1"],                                   # 127.0.0.1.nip.io
    [PUBLIC_IP, "127.0.0.1"],                        # rebinding / mixed answers
    ["10.1.2.3"], ["::1"], ["fe80::1%eth0"], ["172.18.0.4"],   # docker bridge
    [],
])
async def test_resolve_public_requires_every_address_global(answers):
    with pytest.raises(UnsafeURL):
        await resolve_public("evil.test", 443, _resolver({"evil.test": answers}))


async def test_resolve_public_errors_become_unsafe():
    with pytest.raises(UnsafeURL):
        await resolve_public("gone.test", 443, _resolver({}))


@pytest.mark.parametrize("host", ["localtest.me", "127.0.0.1.nip.io"])
async def test_fetch_refuses_public_names_resolving_to_loopback(host):
    seen: list = []
    pt = await fetch_published_time(f"https://{host}/x", resolver=_resolver({host: ["127.0.0.1"]}),
                                    transport=_transport(seen))
    assert pt is None and seen == []                 # never connected


@pytest.mark.parametrize("url", [
    "http://edgelane-backend:8789/status", "http://facades-levels-engine:8791/",
    "http://postiz-postgres:5432/", "http://2130706433/", "http://0x7f000001/",
    "http://127.1/", "http://0/", "https://www.reuters.com:8789/x",
])
async def test_fetch_refuses_bypasses_without_resolving_or_connecting(url):
    seen: list = []
    calls: list = []
    pt = await fetch_published_time(url, resolver=_resolver({}, calls), transport=_transport(seen))
    assert pt is None and seen == [] and calls == []


# ---------------------------------------------------------------- pinning

async def test_fetch_connects_to_pinned_ip_with_host_header_and_sni():
    seen: list = []
    calls: list = []
    pt = await fetch_published_time(
        "https://news.test/a", resolver=_resolver({"news.test": [PUBLIC_IP]}, calls),
        transport=_transport(seen))
    assert pt.precise and pt.dt == datetime(2026, 12, 21, 12, 30, tzinfo=timezone.utc)
    req = seen[0]
    assert req.url.host == PUBLIC_IP                 # connection goes to the checked IP
    assert req.headers["host"] == "news.test"
    assert req.extensions.get("sni_hostname") == "news.test"
    assert req.method == "GET" and calls == ["news.test"]


async def test_rebinding_cannot_switch_the_connection_target():
    """The answer is read once per hop; the request goes to that IP, so a second
    (rebound) lookup by the HTTP stack never happens."""
    answers = iter([[PUBLIC_IP], ["127.0.0.1"]])

    async def flip(host, port):
        return next(answers)
    seen: list = []
    await fetch_published_time("https://news.test/a", resolver=flip, transport=_transport(seen))
    assert [r.url.host for r in seen] == [PUBLIC_IP]


# ---------------------------------------------------------------- redirects

async def test_redirect_to_internal_is_checked_on_every_hop():
    for loc in ("http://127.0.0.1/admin", "http://edgelane-backend:8789/status",
                "http://2130706433/", "https://rebind.test/x", "https://news.test:8443/x"):
        seen: list = []

        def handler(req, loc=loc):
            return httpx.Response(302, headers={"location": loc})
        pt = await fetch_published_time(
            "https://news.test/a",
            resolver=_resolver({"news.test": [PUBLIC_IP], "rebind.test": ["127.0.0.1"]}),
            transport=_transport(seen, handler))
        assert pt is None and len(seen) == 1, loc   # second hop never sent


async def test_public_redirect_is_followed_and_pinned():
    seen: list = []

    def handler(req):
        if req.headers["host"] == "a.test":
            return httpx.Response(301, headers={"location": "https://b.test/story"})
        return httpx.Response(200, headers={"content-type": "text/html"}, content=HTML.encode())
    pt = await fetch_published_time(
        "https://a.test/x", resolver=_resolver({"a.test": [PUBLIC_IP], "b.test": ["8.8.8.8"]}),
        transport=_transport(seen, handler))
    assert pt.final_url == "https://b.test/story" and pt.precise
    assert [r.url.host for r in seen] == [PUBLIC_IP, "8.8.8.8"]


async def test_redirect_loop_gives_up():
    seen: list = []

    def handler(req):
        return httpx.Response(302, headers={"location": "https://a.test/again"})
    pt = await fetch_published_time("https://a.test/x", resolver=_resolver({"a.test": [PUBLIC_IP]}),
                                    transport=_transport(seen, handler))
    assert pt is None and len(seen) == 6


async def test_fetch_reads_page_with_size_cap_dead_and_non_html():
    def handler(req):
        p = req.url.path
        if p == "/big":
            return httpx.Response(200, headers={"content-type": "text/html"},
                                  content=b"x" * 5000 + HTML.encode())
        if p == "/pdf":
            return httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF")
        if p == "/404":
            return httpx.Response(404)
        if p == "/403":
            return httpx.Response(403)
        return httpx.Response(200, headers={"content-type": "text/html"}, content=HTML.encode())
    kw = {"resolver": _resolver({"n.test": [PUBLIC_IP]}), "transport": _transport([], handler)}
    assert (await fetch_published_time("https://n.test/big", max_bytes=1000, **kw)).dt is None
    assert (await fetch_published_time("https://n.test/pdf", **kw)).dt is None
    dead = await fetch_published_time("https://n.test/404", **kw)
    assert dead.status == 404 and dead.dt is None
    assert await fetch_published_time("https://n.test/403", **kw) is None


# ---------------------------------------------------------------- hard cap under concurrency

def test_reserve_is_check_and_book_then_settle_to_actual():
    led = CostLedger(CostPolicy(daily_cap_usd=1.0))
    a = led.reserve("breaking", NOW, 0.4)
    b = led.reserve("breaking", NOW, 0.4)
    assert a and b and led.spent(NOW) == pytest.approx(0.8)
    assert led.reserve("breaking", NOW, 0.4) is None              # would pass 100 %
    led.settle(a, 0.1, NOW)
    assert led.spent(NOW) == pytest.approx(0.5)
    led.settle(a, 0.1, NOW)                                        # idempotent
    assert led.spent(NOW) == pytest.approx(0.5)
    assert led.reserve("low", NOW, 0.3) is None                    # 0.8 > 70 %
    assert led.reserve("normal", NOW, 0.3) is not None             # 0.8 ≤ 90 %


def test_settle_after_0400_reset_does_not_charge_new_day():
    led = CostLedger(CostPolicy(daily_cap_usd=1.0))
    t0 = datetime(2026, 12, 21, 3, 59, 50, tzinfo=ET)
    tok = led.reserve("breaking", t0, 0.5)
    t1 = datetime(2026, 12, 21, 4, 0, 10, tzinfo=ET)
    led.settle(tok, 0.4, t1)
    assert led.spent(t1) == 0.0


def _bounded_fake(**kw):
    be = FakeBackend(payload={"nothing_found": True, "cause": "", "sources": []},
                     model="gemini-3.8-flash", tokens={"in": 1000, "out": 200, "think": 0},
                     searches=2, **kw)
    be.search_usd = 0.014
    return be


async def test_cap_holds_under_concurrent_calls():
    class Slow(FakeBackend):
        async def grounded(self, prompt):
            await asyncio.sleep(0.01)
            return await super().grounded(prompt)
    be = Slow(payload={"nothing_found": True, "cause": "", "sources": []},
              model="gemini-3.8-flash", tokens={"in": 1000, "out": 200, "think": 0}, searches=2)
    be.search_usd = 0.014
    est = upper_bound_usd(be.model, be.bounds, be.search_usd)
    r = Researcher({"fake": be}, fetch=None, clock=lambda: NOW, max_concurrent=10,
                   ledger=CostLedger(CostPolicy(daily_cap_usd=2.5 * est)))
    out = await asyncio.gather(*(r.explain("XYZ", "m", WS, "fake", now=NOW) for _ in range(10)))
    ok = [e for e in out if e.error is None]
    assert len(ok) == 2 and be.calls == 2                          # only 2 explains ran
    assert sum(e.error == "cost_cap" for e in out) == 8
    assert r.ledger.spent(NOW) <= 2.5 * est


async def test_failed_call_releases_reservation():
    be = _bounded_fake(fail="http")
    r = Researcher({"fake": be}, fetch=None, clock=lambda: NOW)
    e = await r.explain("XYZ", "m", WS, "fake", now=NOW)
    assert e.error and r.ledger.spent(NOW) == 0.0


def test_upper_bound_covers_actual_usage():
    from app.path_a.research import call_cost_usd
    b = GeminiBackend.BOUNDS
    ub = upper_bound_usd("gemini-3.8-flash", b, 0.014)
    worst = call_cost_usd("gemini-3.8-flash", {"in": b.in_tokens, "out": b.out_tokens,
                                               "think": b.think_tokens},
                          searches=b.searches, search_usd=0.014)
    assert ub == pytest.approx(worst) and ub < 0.25
    assert not exceeds(b, {"in": 3000, "out": 500, "think": 2000}, 3)
    assert exceeds(b, {"in": 3000, "out": 500, "think": 2000}, b.searches + 1)


async def test_cost_overrun_is_flagged():
    be = _bounded_fake()
    be.bounds = CallBounds(in_tokens=10, out_tokens=10, think_tokens=0, searches=0)
    r = Researcher({"fake": be}, fetch=None, clock=lambda: NOW)
    e = await r.explain("XYZ", "m", WS, "fake", now=NOW)
    assert "cost_overrun" in e.flags and e.cost_usd > 0


async def test_backend_requests_carry_output_and_tool_caps():
    bodies = []

    async def post(url, h, b, t):
        bodies.append(b)
        req = httpx.Request("POST", url)
        if "openai" in url:
            return httpx.Response(200, json={"output": [], "usage": {}}, request=req)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "x"}]}}]},
                              request=req)
    g = GeminiBackend("KEY", post=post)
    await g.grounded("p")
    await g.extract("p", {"type": "object", "properties": {}})
    assert bodies[0]["generationConfig"]["maxOutputTokens"] == GeminiBackend.MAX_OUT_GROUNDED
    assert bodies[1]["generationConfig"]["maxOutputTokens"] == GeminiBackend.MAX_OUT_EXTRACT
    o = OpenAIBackend("KEY", post=post, clock=lambda: NOW)
    await o.grounded("p")
    await o.extract("p", {"type": "object", "properties": {}})
    assert bodies[2]["max_tool_calls"] == OpenAIBackend.MAX_TOOL_CALLS
    assert bodies[2]["max_output_tokens"] == OpenAIBackend.MAX_OUT_GROUNDED
    assert bodies[3]["max_output_tokens"] == OpenAIBackend.MAX_OUT_EXTRACT


# ---------------------------------------------------------------- LOW 1: wall clock

async def test_live_backend_refuses_backdated_now():
    be = _bounded_fake()
    be.name = "gemini"
    r = Researcher({"gemini": be}, fetch=None, clock=lambda: NOW)
    for skew in (timedelta(minutes=-5), timedelta(seconds=61), timedelta(days=-3)):
        e = await r.explain("XYZ", "m", WS, "gemini", now=NOW + skew)
        assert e.error == "now_not_wall_clock"
    assert be.calls == 0
    e = await r.explain("XYZ", "m", WS, "gemini", now=NOW + timedelta(seconds=30))
    assert e.error is None and be.calls == 1


async def test_fake_backend_may_replay_any_now():
    r = Researcher({"fake": _bounded_fake()}, fetch=None, clock=lambda: NOW)
    e = await r.explain("XYZ", "m", WS - timedelta(days=30), "fake", now=NOW - timedelta(days=30))
    assert e.error is None


# ---------------------------------------------------------------- LOW 2: OpenAI window

def test_openai_window_blocked_by_call_span():
    d = lambda h, m, s=0: datetime(2026, 12, 21, h, m, s, tzinfo=ET)  # noqa: E731
    assert not openai_window_blocked(d(9, 18), 80)
    assert openai_window_blocked(d(9, 19, 30), 40)                 # ends 09:20:10
    assert openai_window_blocked(d(9, 30), 1)
    assert not openai_window_blocked(d(9, 45), 80)
    assert not openai_window_blocked(d(9, 19, 0), 59)


async def test_post_json_rechecks_guard_before_each_retry():
    state = {"n": 0, "posts": 0}

    def guard():
        state["n"] += 1
        return None if state["n"] == 1 else "openai_blackout_0920_0945"

    async def post(url, h, b, t):
        state["posts"] += 1
        return httpx.Response(503, request=httpx.Request("POST", url))

    async def nosleep(s):
        return None
    with pytest.raises(BackendError) as ei:
        await post_json("https://api.test", {}, {}, timeout=1, post=post, sleep=nosleep,
                        guard=guard)
    assert ei.value.kind == "blocked" and state["posts"] == 1


async def test_openai_backend_retry_stops_at_blackout():
    clk = {"t": datetime(2026, 12, 21, 9, 18, 0, tzinfo=ET)}
    posts = []

    async def post(url, h, b, t):
        posts.append(clk["t"])
        clk["t"] = clk["t"] + timedelta(seconds=60)                # the attempt took 60 s
        return httpx.Response(503, request=httpx.Request("POST", url))

    async def nosleep(s):
        return None
    o = OpenAIBackend("KEY", post=post, sleep=nosleep, timeout=20, clock=lambda: clk["t"])
    with pytest.raises(BackendError) as ei:
        await o.grounded("p")
    assert ei.value.kind == "blocked"
    assert all(t < datetime(2026, 12, 21, 9, 20, tzinfo=ET) for t in posts) and len(posts) == 2


# ---------------------------------------------------------------- IPv6 wrapping IPv4 (re-check 2026-12-20)

WRAPPED_LOOPBACK = [
    "64:ff9b::7f00:1",              # NAT64 well-known prefix → 127.0.0.1 (Python: is_global)
    "64:ff9b::a00:5",               # → 10.0.0.5
    "64:ff9b::a9fe:a9fe",           # → 169.254.169.254
    "::127.0.0.1",                  # IPv4-compatible (Python: is_global)
    "::ffff:127.0.0.1",             # IPv4-mapped
    "::ffff:192.168.1.1",
    "2002:7f00:1::1",               # 6to4 → 127.0.0.1
    "64:ff9b:1::7f00:1",            # RFC 8215 local-use NAT64: refused outright
    "ff0e::1",                      # global-scope multicast
]


@pytest.mark.parametrize("addr", WRAPPED_LOOPBACK)
def test_url_shape_refuses_ipv6_wrapping_internal_ipv4(addr):
    with pytest.raises(UnsafeURL):
        check_url_shape(f"http://[{addr}]/x")


@pytest.mark.parametrize("addr", WRAPPED_LOOPBACK)
async def test_resolved_ipv6_wrapping_internal_ipv4_is_refused(addr):
    seen: list = []
    pt = await fetch_published_time("https://news.test/a",
                                    resolver=_resolver({"news.test": [addr]}),
                                    transport=_transport(seen))
    assert pt is None and seen == []


@pytest.mark.parametrize("addr", ["64:ff9b::808:808", "::ffff:8.8.8.8", "2606:4700::1111"])
def test_ipv6_wrapping_public_ipv4_or_plain_public_is_allowed(addr):
    from ipaddress import ip_address
    from app.path_a.research import is_public_ip
    assert is_public_ip(ip_address(addr))
    assert check_url_shape(f"https://[{addr}]/x")[2] == 443


# ---------------------------------------------------------------- billing on failure (re-check 2026-12-20)

@pytest.mark.parametrize("kind,billed", [
    ("timeout", True), ("network", True), ("parse", True),          # may have been billed
    ("http", False), ("rate_limited", False), ("blocked", False), ("config", False),
])
async def test_failure_books_reservation_only_when_maybe_billed(kind, billed):
    be = _bounded_fake(fail=kind)
    est = upper_bound_usd(be.model, be.bounds, be.search_usd)
    r = Researcher({"fake": be}, fetch=None, clock=lambda: NOW)
    e = await r.explain("XYZ", "m", WS, "fake", now=NOW)
    assert e.error == kind
    assert r.ledger.spent(NOW) == pytest.approx(est if billed else 0.0)
    assert ("cost_booked_at_estimate" in e.flags) is billed


async def test_crash_mid_call_books_reservation():
    class Crashy(FakeBackend):
        async def extract(self, prompt, schema):
            raise ZeroDivisionError
    be = Crashy(payload={"nothing_found": True, "cause": "", "sources": []},
                model="gemini-3.8-flash", tokens={"in": 1000, "out": 200, "think": 0}, searches=2)
    be.search_usd = 0.014
    est = upper_bound_usd(be.model, be.bounds, be.search_usd)
    r = Researcher({"fake": be}, fetch=None, clock=lambda: NOW)
    e = await r.explain("XYZ", "m", WS, "fake", now=NOW)
    assert e.error.startswith("backend_crash") and r.ledger.spent(NOW) == pytest.approx(est)


async def test_cancel_mid_call_books_reservation():
    class Hang(FakeBackend):
        async def grounded(self, prompt):
            await asyncio.sleep(10)
    be = Hang(payload={}, model="gemini-3.8-flash", tokens={"in": 1000, "out": 200}, searches=2)
    be.search_usd = 0.014
    est = upper_bound_usd(be.model, be.bounds, be.search_usd)
    r = Researcher({"fake": be}, fetch=None, clock=lambda: NOW)
    t = asyncio.create_task(r.explain("XYZ", "m", WS, "fake", now=NOW))
    await asyncio.sleep(0.01)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert r.ledger.spent(NOW) == pytest.approx(est)


async def test_connect_failure_is_not_sent_so_not_billed():
    async def post(url, h, b, t):
        raise httpx.ConnectError("refused")

    async def nosleep(s):
        return None
    with pytest.raises(BackendError) as ei:
        await post_json("https://api.test", {}, {}, timeout=1, post=post, sleep=nosleep)
    assert ei.value.kind == "network" and not ei.value.sent and not ei.value.maybe_billed

    async def read_fail(url, h, b, t):
        raise httpx.ReadError("reset")
    with pytest.raises(BackendError) as ei:
        await post_json("https://api.test", {}, {}, timeout=1, post=read_fail, sleep=nosleep)
    assert ei.value.kind == "network" and ei.value.maybe_billed


async def test_wait_for_timeout_after_send_keeps_estimate():
    """The loop wraps explain in asyncio.wait_for (P1 review): a timeout after the
    request went out must keep the reservation, flag it, and re-raise."""
    class SentThenSlow(FakeBackend):
        async def grounded(self, prompt):
            self.sent = True                              # "sent", now waiting on it
            await asyncio.sleep(10)
    be = SentThenSlow(payload={}, model="gemini-3.8-flash",
                      tokens={"in": 1000, "out": 200}, searches=2)
    be.search_usd = 0.014
    est = upper_bound_usd(be.model, be.bounds, be.search_usd)
    r = Researcher({"fake": be}, fetch=None, clock=lambda: NOW)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(r.explain("XYZ", "m", WS, "fake", now=NOW), 0.01)
    assert be.sent and r.ledger.spent(NOW) == pytest.approx(est)
    last = r.calls[-1]
    assert last["error"] == "cancelled" and "cost_booked_at_estimate" in last["flags"]
    assert last["cost_usd"] == pytest.approx(est)


async def test_cancel_while_queued_on_semaphore_releases_reservation():
    class Slow(FakeBackend):
        async def grounded(self, prompt):
            await asyncio.sleep(0.05)
            return await super().grounded(prompt)
    be = Slow(payload={"nothing_found": True, "cause": "", "sources": []},
              model="gemini-3.8-flash", tokens={"in": 1000, "out": 200}, searches=2)
    be.search_usd = 0.014
    est = upper_bound_usd(be.model, be.bounds, be.search_usd)
    r = Researcher({"fake": be}, fetch=None, clock=lambda: NOW, max_concurrent=1)
    first = asyncio.create_task(r.explain("XYZ", "m", WS, "fake", now=NOW))
    await asyncio.sleep(0)
    with pytest.raises(asyncio.TimeoutError):                     # never got the slot
        await asyncio.wait_for(r.explain("XYZ", "m", WS, "fake", now=NOW), 0.01)
    e = await first
    assert e.error is None
    assert r.ledger.spent(NOW) == pytest.approx(e.cost_usd) and e.cost_usd <= est
