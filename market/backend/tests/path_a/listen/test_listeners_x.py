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


async def test_rejected_keys_are_no_key():
    fake = FakeX(token_status=403)
    lst, sl = make(fake)
    await run_until_cancelled(lst, Collector())
    assert sl.states[0][0] == "no_key"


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
