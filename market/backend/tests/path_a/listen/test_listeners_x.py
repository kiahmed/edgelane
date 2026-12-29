"""X filtered-stream listener: rules, auth, stream parsing, credit / backoff states."""
from __future__ import annotations

import json

import httpx

from app.path_a.listen.listeners import x_stream as xs
from app.path_a.listen.listeners.x_stream import (XStreamListener, diff_rules, is_credit_problem,
                                                  pack_rules, parse_post)
from app.path_a.listen.models import Targets

from tests.path_a.listen._fakes import T0, Clock, Collector, Mono, Sleeps, run_until_cancelled, settings

TOKEN = "TOKEN-abc"          # fake bearer; must never surface in health


def targets(*handles):
    return Targets(symbols=frozenset({"TSLA"}),
                   x_handles={h: frozenset({"TSLA"}) for h in handles})


def post(i, text="Optimus factory ramp", user="elonmusk", refs=None, note=None):
    d = {"id": str(i), "text": text, "created_at": "2026-12-22T14:59:58.000Z", "author_id": "44"}
    if refs:
        d["referenced_tweets"] = [{"type": r, "id": "9"} for r in refs]
    if note:
        d["note_tweet"] = {"text": note}
    d["entities"] = {"cashtags": [{"tag": "tsla"}]}
    return {"data": d, "includes": {"users": [{"id": "44", "username": user}]},
            "matching_rules": [{"id": "1", "tag": "pa:abc"}]}


# ------------------------------------------------------------------ pure parts

def test_pack_rules_limits_and_is_deterministic():
    handles = ["ElonMusk", "@Tesla", "bad handle!", "x" * 16] + [f"user{i:04d}" for i in range(150)]
    r1 = pack_rules(handles)
    r2 = pack_rules(list(reversed(handles)))
    assert r1 == r2
    assert all(len(r["value"]) <= 1024 for r in r1)
    assert all(r["tag"].startswith("pa:") and r["value"].endswith(" -is:retweet") for r in r1)
    joined = " ".join(r["value"] for r in r1)
    assert "from:elonmusk" in joined and "from:tesla" in joined
    assert "bad" not in joined and "x" * 16 not in joined
    assert joined.count("from:") == 152
    assert pack_rules(["tesla"]) == [{"value": "from:tesla -is:retweet",
                                      "tag": xs.rule_tag("from:tesla -is:retweet")}]
    assert pack_rules([]) == []


def test_diff_rules_only_touches_our_tagged_rules():
    desired = pack_rules(["tesla", "elonmusk"])
    existing = [{"id": "1", "value": desired[0]["value"], "tag": desired[0]["tag"]},
                {"id": "2", "value": "from:old -is:retweet", "tag": "pa:old"},
                {"id": "3", "value": "from:postiz_brand", "tag": "postiz"},
                {"id": "4", "value": "from:untagged"}]
    delete, add = diff_rules(existing, desired)
    assert delete == ["2"]
    assert add == []
    delete, add = diff_rules(existing, pack_rules(["newone"]))
    assert sorted(delete) == ["1", "2"] and add[0]["value"] == "from:newone -is:retweet"


def test_parse_post_variants():
    it = parse_post(post(1), T0)
    assert it.item_key == "x-1" and it.author == "elonmusk"
    assert it.url == "https://x.com/elonmusk/status/1"
    assert it.published_at.isoformat().startswith("2026-12-22T14:59:58")
    assert it.meta["is_reply"] is False and it.meta["cashtags"] == ["TSLA"]
    assert parse_post(post(2, refs=["retweeted"]), T0) is None
    assert parse_post(post(3, refs=["replied_to"]), T0).meta["is_reply"] is True
    long = parse_post(post(4, note="full long text " * 10), T0)
    assert long.text.startswith("full long text") and long.headline == "Optimus factory ramp"
    anon = post(5)
    anon["includes"] = {}
    assert parse_post(anon, T0).url == "https://x.com/i/web/status/5"
    assert parse_post({"errors": [{"title": "x"}]}, T0) is None


def test_credit_problem_detection():
    assert is_credit_problem({"type": "https://api.x.com/2/problems/credits-depleted"})
    assert is_credit_problem({"errors": [{"type": "https://api.x.com/2/problems/usage-capped"}]})
    assert is_credit_problem("spend-cap-reached")
    assert not is_credit_problem({"title": "Unauthorized"})


# ------------------------------------------------------------------- fake X API

class FakeX:
    def __init__(self, *, rules=None, stream=None, token_status=200):
        self.rules = list(rules or [])
        self.stream = stream or (lambda req: httpx.Response(200, content=b""))
        self.token_status = token_status
        self.log: list[tuple[str, str, object]] = []
        self.token_calls = 0
        self.next_id = 100

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/oauth2/token":
            self.token_calls += 1
            assert req.headers["authorization"].startswith("Basic ")
            self.log.append(("POST", path, None))
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"title": "Unauthorized"})
            return httpx.Response(200, json={"token_type": "bearer", "access_token": TOKEN})
        assert req.headers["authorization"] == f"Bearer {TOKEN}"
        if path == "/2/tweets/search/stream/rules":
            if req.method == "GET":
                self.log.append(("GET", path, None))
                return httpx.Response(200, json={"data": self.rules} if self.rules else
                                      {"meta": {"result_count": 0}})
            body = json.loads(req.content)
            self.log.append(("POST", path, body))
            if "delete" in body:
                self.rules = [r for r in self.rules if r["id"] not in body["delete"]["ids"]]
            for r in body.get("add", []):
                self.next_id += 1
                self.rules.append({"id": str(self.next_id), **r})
            return httpx.Response(200, json={"meta": {}})
        if path == "/2/tweets/search/stream":
            self.log.append(("STREAM", path, dict(req.url.params)))
            return self.stream(req)
        return httpx.Response(404)


def make(fake, *, stop_after=1, creds=None, handles=("elonmusk", "tesla"), mono=None):
    s = settings(**(creds if creds is not None else {"x_api_key": "k", "x_api_secret": "s"}))
    sl = Sleeps(stop_after=stop_after)
    lst = XStreamListener(s, transport=httpx.MockTransport(fake), sleep=sl, clock=Clock(),
                          monotonic=mono or Mono())
    sl.listener = lst
    if handles:
        lst.set_targets(targets(*handles))
    return lst, sl


def lines(*objs) -> bytes:
    out = []
    for o in objs:
        out.append("" if o is None else json.dumps(o))
    return ("\r\n".join(out) + "\r\n").encode()


# ------------------------------------------------------------------- behaviour

async def test_sync_rules_adds_ours_keeps_foreign_and_debounces():
    fake = FakeX(rules=[{"id": "7", "value": "from:postiz", "tag": "postiz"},
                        {"id": "8", "value": "from:stale -is:retweet", "tag": "pa:stale"}])
    mono = Mono()
    lst, _ = make(fake, mono=mono)
    assert await lst.sync_rules(force=True) is True
    posts = [b for m, p, b in fake.log if m == "POST" and p.endswith("/rules")]
    assert posts[0] == {"delete": {"ids": ["8"]}}
    assert [r["value"] for r in posts[1]["add"]] == ["(from:elonmusk OR from:tesla) -is:retweet"]
    assert any(r["id"] == "7" for r in fake.rules)              # postiz rule untouched
    n = len(fake.log)
    assert await lst.sync_rules() is False                      # unchanged → no calls
    assert len(fake.log) == n
    lst.set_targets(targets("elonmusk"))
    mono.t += 10
    assert await lst.sync_rules() is False                      # debounced (< 60 s)
    mono.t += 60
    assert await lst.sync_rules() is True
    assert [r["value"] for r in fake.rules if r["tag"].startswith("pa:")] == \
        ["from:elonmusk -is:retweet"]
    assert fake.token_calls == 1                                # bearer minted once, cached


async def test_bearer_from_settings_skips_minting():
    fake = FakeX()
    lst, _ = make(fake, creds={"x_bearer_token": TOKEN})
    await lst.sync_rules(force=True)
    assert fake.token_calls == 0


async def test_stream_emits_posts_skips_keepalives_retweets_dupes():
    body = lines(None, post(1), None, post(1), post(2, refs=["retweeted"]),
                 post(3, refs=["replied_to"]), "junk")
    body = body.replace(b'"junk"', b"{not json")
    fake = FakeX(stream=lambda req: httpx.Response(200, content=body))
    lst, sl = make(fake)
    out = Collector()
    await run_until_cancelled(lst, out)
    assert [i.item_key for i in out.items] == ["x-1", "x-3"]
    stream_calls = [b for m, _, b in fake.log if m == "STREAM"]
    assert stream_calls and "note_tweet" in stream_calls[0]["tweet.fields"]
    assert sl.calls == [xs.NET_STEP_S]                          # ended → quick reconnect
    assert TOKEN not in json.dumps(lst.health())


async def test_no_credit_state_retries_every_15_minutes():
    fake = FakeX(stream=lambda req: httpx.Response(
        402, json={"title": "CreditsDepleted",
                   "type": "https://api.x.com/2/problems/credits-depleted"}))
    lst, sl = make(fake, stop_after=2)
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [900.0, 900.0]
    assert sl.states[0][0] == "no_credit"


async def test_credit_error_line_mid_stream_is_no_credit():
    body = lines(post(1), {"errors": [{"type": "https://api.x.com/2/problems/credits-depleted"}]})
    fake = FakeX(stream=lambda req: httpx.Response(200, content=body))
    lst, sl = make(fake)
    out = Collector()
    await run_until_cancelled(lst, out)
    assert len(out.items) == 1 and sl.states[0][0] == "no_credit"


async def test_no_keys_is_no_key_and_never_calls_x():
    fake = FakeX()
    lst, sl = make(fake, creds={})
    await run_until_cancelled(lst, Collector())
    assert fake.log == [] and sl.states[0][0] == "no_key" and sl.calls == [300.0]


async def test_a_minted_token_that_gets_a_401_is_renewed_once_before_any_verdict():
    """Review 2026-12-29: a 401 on the stream can be an expired or revoked token we
    minted — it showed "X rejected the credentials" in red for five minutes."""
    fake = FakeX(stream=lambda req: httpx.Response(401, json={"title": "Unauthorized"}))
    mono = Mono()
    lst, sl = make(fake, stop_after=3, mono=mono)

    def on(n):                                                      # the clock moves with each wait
        mono.t += sl.calls[-1]
    sl.on_sleep = on
    await run_until_cancelled(lst, Collector())
    assert sl.states[0][0] == "down" and "X refused the access token" in sl.states[0][1]
    assert sl.calls[0] == xs.HTTP_START_S and fake.token_calls >= 2   # a new token was asked for
    # the fresh token is refused too, seconds later: now it is the credentials
    assert sl.states[1][0] == "key_rejected" and sl.calls[1] == 300.0
    assert "rejected the credentials" in sl.states[1][1]
    # five minutes on, the next 401 is a first one again (a new token is tried)
    assert sl.states[2][0] == "down"
    assert TOKEN not in json.dumps(sl.states)


def test_a_401_about_a_token_already_replaced_teaches_nothing_about_the_new_one():
    """Review 2026-12-29 (LOW): two calls in flight on the same old token — the second
    401 counted as "again", gave key_rejected and dropped the fresh token."""
    lst, _ = make(FakeX())

    def resp(token):
        return httpx.Response(401, request=httpx.Request(
            "GET", "https://api.x.com/2/x", headers={"Authorization": f"Bearer {token}"}))
    lst._bearer, lst._bearer_minted = "OLD", True
    first = lst._unauthorized("lookup", xs._bearer_of(resp("OLD")))
    assert isinstance(first, xs.TokenStale) and lst._bearer is None
    stamp = lst._unauth_at
    # the other call on OLD answers before a new token exists …
    late = lst._unauthorized("stream", xs._bearer_of(resp("OLD")))
    assert isinstance(late, xs.TokenStale) and not isinstance(late, xs.KeyRejected)
    # … or after one was minted: it is kept, and the clock is not moved
    lst._bearer, lst._bearer_minted = "NEW", True
    late = lst._unauthorized("stream", xs._bearer_of(resp("OLD")))
    assert isinstance(late, xs.TokenStale) and lst._bearer == "NEW" and lst._unauth_at == stamp
    assert "OLD" not in str(late) and "NEW" not in str(late)
    # the NEW token refused, seconds after the first 401: that is the credentials
    assert isinstance(lst._unauthorized("stream", xs._bearer_of(resp("NEW"))), xs.KeyRejected)
    assert xs._bearer_of(httpx.Response(401)) is None                # no request: not told


async def test_a_configured_bearer_that_gets_a_401_is_refused_at_once():
    fake = FakeX(stream=lambda req: httpx.Response(401, json={"title": "Unauthorized"}))
    lst, sl = make(fake, creds={"x_bearer_token": TOKEN})
    await run_until_cancelled(lst, Collector())
    assert sl.states[0][0] == "key_rejected" and sl.calls == [300.0] and fake.token_calls == 0


async def test_rejected_keys_are_key_rejected_never_no_key():
    fake = FakeX(token_status=403)
    lst, sl = make(fake)
    await run_until_cancelled(lst, Collector())
    assert sl.states[0][0] == "key_rejected" and "rejected" in sl.states[0][1]
    assert sl.calls and sl.calls[0] == 300.0                        # the same long wait


async def test_no_handles_means_no_connection():
    fake = FakeX()
    lst, sl = make(fake, handles=())
    await run_until_cancelled(lst, Collector())
    assert fake.log == [] and sl.states[0][0] == "off" and sl.calls == [60.0]


async def test_http_and_rate_limit_backoffs():
    fake = FakeX(stream=lambda req: httpx.Response(503, json={"title": "busy"}))
    lst, sl = make(fake, stop_after=4)
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [5.0, 10.0, 20.0, 40.0]
    fake = FakeX(stream=lambda req: httpx.Response(429, json={"title": "Too Many Requests"}))
    lst, sl = make(fake, stop_after=3)
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [60.0, 120.0, 240.0]
    assert sl.states[0][0] == "down"


async def test_network_errors_back_off_linearly_capped():
    def boom(req):
        raise httpx.ConnectError("refused", request=req)
    fake = FakeX(stream=boom)
    lst, sl = make(fake, stop_after=70)
    await run_until_cancelled(lst, Collector())
    assert sl.calls[:3] == [0.25, 0.5, 0.75]
    assert max(sl.calls) == 16.0


async def test_down_then_up():
    state = {"n": 0}

    def stream(req):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=lines(post(9)))
    fake = FakeX(stream=stream)
    lst, sl = make(fake, stop_after=2)
    out = Collector()
    await run_until_cancelled(lst, out)
    assert sl.states[0][0] == "down" and [i.item_key for i in out.items] == ["x-9"]
    assert lst.health()["connected_at"] is not None


async def test_second_run_call_is_ignored():
    import asyncio
    fake = FakeX()
    gate = asyncio.Event()

    async def slow_sleep(s):
        await gate.wait()
        raise asyncio.CancelledError()
    lst = XStreamListener(settings(), transport=httpx.MockTransport(fake), sleep=slow_sleep)
    t = asyncio.create_task(lst.run(Collector()))
    await asyncio.sleep(0)
    await asyncio.wait_for(lst.run(Collector()), 1)      # returns at once
    gate.set()
    try:
        await t
    except asyncio.CancelledError:
        pass


# ------------------------------------------------- a refused connection (429), 2026-12-29
CONN_LIMIT = {"title": "ConnectionException",
              "detail": "This stream is currently at the maximum allowed connection limit.",
              "connection_issue": "TooManyConnections",
              "type": "https://api.twitter.com/2/problems/streaming-connection"}


def test_problem_brief_keeps_xs_own_short_words_only():
    assert xs.problem_brief(CONN_LIMIT) == ("ConnectionException — This stream is currently at the "
                                            "maximum allowed connection limit. — TooManyConnections")
    assert xs.problem_brief({"errors": [{"title": "Rate limit", "detail": "slow\n down"}]}) \
        == "Rate limit — slow down"
    assert xs.problem_brief({"title": "x" * 500}) == "x" * xs.MAX_PROBLEM_CHARS
    assert xs.problem_brief({"unknown": "field", "status": 429}) == ""
    assert xs.problem_brief(None) == "" and xs.problem_brief([1, 2]) == ""
    assert xs.is_conn_limit(CONN_LIMIT) and not xs.is_conn_limit({"title": "Too Many Requests"})


def test_rate_wait_follows_what_x_said():
    now = T0.timestamp()
    # nothing said: X's guidance, 60 s doubling to the cap
    assert [xs.rate_wait(n, conn_limit=False, reset_at=None, remaining=None, now=now)
            for n in (0, 1, 2, 3, 4, 5)] == [60.0, 120.0, 240.0, 480.0, 960.0, 960.0]
    # X still holds our old connection: one try a minute, then doubling
    flat = [xs.rate_wait(n, conn_limit=True, reset_at=None, remaining=None, now=now)
            for n in range(xs.CONN_LIMIT_FLAT_TRIES + 3)]
    assert flat[:xs.CONN_LIMIT_FLAT_TRIES] == [60.0] * xs.CONN_LIMIT_FLAT_TRIES
    assert flat[xs.CONN_LIMIT_FLAT_TRIES:] == [120.0, 240.0, 480.0]
    # a rate limit that names its reset: until then (+ slack), whatever the count
    assert xs.rate_wait(3, conn_limit=False, reset_at=now + 100, remaining=0, now=now) == 102.0
    assert xs.rate_wait(0, conn_limit=False, reset_at=now + 1, remaining=0, now=now) == xs.RATE_RESET_MIN_S
    # a reset in the past, absurdly far, or with calls still left is not believed
    assert xs.rate_wait(1, conn_limit=False, reset_at=now - 50, remaining=0, now=now) == 120.0
    assert xs.rate_wait(1, conn_limit=False, reset_at=now + 86400, remaining=0, now=now) == 120.0
    assert xs.rate_wait(1, conn_limit=False, reset_at=now + 100, remaining=7, now=now) == 120.0


async def test_connection_limit_is_retried_once_a_minute_and_says_why():
    fake = FakeX(stream=lambda req: httpx.Response(429, json=CONN_LIMIT))
    lst, sl = make(fake, stop_after=4)
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [60.0, 60.0, 60.0, 60.0]                 # it used to be 60 120 240 480
    state, detail = sl.states[0]
    assert state == "down" and "X still holds our previous connection (429)" in detail
    assert "maximum allowed connection limit" in detail and "retry in 60s" in detail
    assert TOKEN not in detail


async def test_rate_limit_waits_until_the_reset_x_named():
    reset = int(T0.timestamp()) + 300
    fake = FakeX(stream=lambda req: httpx.Response(
        429, json={"title": "Too Many Requests"},
        headers={"x-rate-limit-reset": str(reset), "x-rate-limit-remaining": "0"}))
    lst, sl = make(fake, stop_after=2)
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [302.0, 302.0]
    assert "X rate limit (429): Too Many Requests — retry in 302s" in sl.states[0][1]


async def test_a_restarted_task_finishes_the_wait_and_keeps_counting():
    """The service restarts the task when the engine lease is lost and retaken: that must
    not start again from zero (four restarts hammered X from 60 s each on 2026-12-29)."""
    fake = FakeX(stream=lambda req: httpx.Response(429, json={"title": "Too Many Requests"}))
    mono = Mono()
    lst, sl = make(fake, stop_after=2, mono=mono)
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [60.0, 120.0]                  # stopped while waiting 120 s
    streams = sum(1 for m, _p, _b in fake.log if m == "STREAM")
    mono.t += 45                                      # restarted 45 s into that wait
    sl.calls.clear(); sl.states.clear(); sl.stop_after = 2
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [75.0, 240.0]                  # the rest of the wait, then the next step
    assert sl.states[0] == ("down", "X rate limit (429): Too Many Requests — retry in 75s")
    assert sum(1 for m, _p, _b in fake.log if m == "STREAM") == streams + 1   # one try, not two
    mono.t += 5000                                    # restarted long after: no wait left
    sl.calls.clear(); sl.stop_after = 1
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [480.0]


async def test_a_connection_that_is_accepted_starts_the_waits_over(caplog):
    state = {"n": 0}

    def stream(req):
        state["n"] += 1
        if state["n"] in (1, 2, 4):
            return httpx.Response(429, json=CONN_LIMIT if state["n"] == 4 else {"title": "Too Many Requests"})
        return httpx.Response(200, content=lines(post(9)))
    import logging
    caplog.set_level(logging.INFO, logger=xs.log.name)
    lst, sl = make(FakeX(stream=stream), stop_after=4)
    await run_until_cancelled(lst, Collector())
    # 429, 429, connected (stream ends → quick reconnect), 429 counted from zero again
    assert sl.calls == [60.0, 120.0, xs.NET_STEP_S, 60.0]
    assert lst._hold_until is not None and lst._rate_n == 1
    text = caplog.text
    assert text.count("x stream: X rate limit (429)") == 1          # logged once, not per try
    assert "x stream: connected again (was: X rate limit (429): Too Many Requests)" in text
    assert TOKEN not in text


def test_waits_never_overflow_after_days_of_refusals():
    now = T0.timestamp()
    for n in (1_000, 5_000, 10 ** 6):
        assert xs.rate_wait(n, conn_limit=False, reset_at=None, remaining=None, now=now) == xs.RATE_MAX_S
        assert xs.rate_wait(n, conn_limit=True, reset_at=None, remaining=None, now=now) == xs.RATE_MAX_S


async def test_http_backoff_survives_a_huge_failure_count():
    fake = FakeX(stream=lambda req: httpx.Response(503, json={"title": "busy"}))
    lst, sl = make(fake, stop_after=1)
    lst._http_n = 5_000                              # the count outlives a task restart
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [xs.HTTP_MAX_S]
