"""Path A webhook intake (spec §9; brief rules 3–4) — HMAC, replay, idempotency,
matching, debounce, deferral. No network: store is PathAStore over the in-memory fake."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from app.path_a import webhook as wh
from app.path_a.movers_map import MoversMap
from app.path_a.store import PathAStore
from tests.path_a.test_store import FakePostgrest

SECRET = "s3cret-for-tests-0123456789"
NOW = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.wall = NOW
        self.mono = 1000.0

    def advance(self, s: float):
        self.wall += timedelta(seconds=s)
        self.mono += s


def body(**kw) -> dict:
    b = {"id": "evt-1", "source": "reflex", "published_at": "2026-12-21T14:59:00Z",
         "headline": "Tesla recalls vehicles over brake issue"}
    b.update(kw)
    return b


def signed(b, *, secret=SECRET, ts=None, source="reflex", raw: bytes | None = None):
    data = raw if raw is not None else json.dumps(b).encode()
    ts = str(int(NOW.timestamp())) if ts is None else str(ts)
    return ({"X-PathA-Source": source, "X-PathA-Timestamp": ts,
             "X-PathA-Signature": "sha256=" + wh.sign(secret, ts, data)}, data)


def make(clock=None, secrets=None, movers=None, fake=None):
    clock = clock or Clock()
    fake = fake or FakePostgrest()
    intake = wh.WebhookIntake(secrets={"reflex": SECRET} if secrets is None else secrets,
                              store=PathAStore(fake), movers=movers or MoversMap.builtin(),
                              clock=lambda: clock.wall, monotonic=lambda: clock.mono)
    return intake, fake, clock


class Loop:
    def __init__(self, ok=True):
        self.ok = ok
        self.got = []

    def submit_event(self, ticker, item, key):
        self.got.append((ticker, item, key))
        return self.ok


# ---------------------------------------------------------------- signature --

def test_sign_and_verify():
    sig = wh.sign(SECRET, "123", b"{}")
    assert wh.verify_signature(SECRET, "123", b"{}", sig)
    assert wh.verify_signature(SECRET, "123", b"{}", "sha256=" + sig.upper())
    assert not wh.verify_signature(SECRET, "124", b"{}", sig)      # timestamp is signed
    assert not wh.verify_signature(SECRET, "123", b"{} ", sig)     # raw bytes, not JSON
    assert not wh.verify_signature("other-secret-0123456", "123", b"{}", sig)
    assert not wh.verify_signature(SECRET, "123", b"{}", "nothex")


def test_parse_secret_spec_fails_closed():
    spec = "reflex:%s, Bad Name:%s, short:abc, other:%s" % (SECRET, SECRET, SECRET[::-1])
    assert wh.parse_secret_spec(spec) == {"reflex": SECRET, "other": SECRET[::-1]}
    assert wh.parse_secret_spec("") == {}


# --------------------------------------------------------------- auth flow --

async def test_good_request_dispatches_and_stores():
    intake, fake, _ = make()
    loop = Loop()
    res = await intake.handle(*signed(body()), submit=loop.submit_event)
    assert res.status == 202 and res.body["status"] == "dispatched"
    assert res.body["matched"] == {"TSLA": "dispatched"} and res.body["stored"]
    t, item, key = loop.got[0]
    assert (t, key) == ("TSLA", "reflex:evt-1")
    assert item.origin == "webhook" and item.relevance == wh.RELEVANCE_ALIAS
    assert item.published_at == datetime(2026, 12, 21, 14, 59, tzinfo=timezone.utc)
    assert item.novelty == 1.0 and item.credibility == wh.DEFAULT_CREDIBILITY
    row = fake.tables["pa_events"][0]
    assert row["status"] == "dispatched" and row["matched_tickers"] == ["TSLA"]


@pytest.mark.parametrize("mutate", [
    lambda h, d: ({**h, "X-PathA-Signature": "sha256=" + "0" * 64}, d),      # bad signature
    lambda h, d: (h, d + b" "),                                              # body changed
    lambda h, d: ({**h, "X-PathA-Source": "nobody"}, d),                     # unknown source
    lambda h, d: ({k: v for k, v in h.items() if k != "X-PathA-Signature"}, d),
    lambda h, d: ({**h, "X-PathA-Timestamp": "abc"}, d),
    lambda h, d: ({**h, "X-PathA-Source": "../x"}, d),
])
async def test_auth_failures_are_a_generic_401(mutate):
    intake, fake, _ = make()
    loop = Loop()
    res = await intake.handle(*mutate(*signed(body())), submit=loop.submit_event)
    assert res.status == 401 and res.body == {"ok": False, "error": "unauthorized"}
    assert loop.got == [] and "pa_events" not in fake.tables


@pytest.mark.parametrize("skew", [-301, 301, -3600])
async def test_stale_or_future_timestamp_401(skew):
    intake, _, _ = make()
    ts = int(NOW.timestamp()) + skew
    res = await intake.handle(*signed(body(), ts=ts))
    assert res.status == 401


async def test_source_without_secret_or_short_secret_fails_closed():
    for secrets in ({}, {"reflex": ""}, {"reflex": "short"}, lambda s: None):
        intake, _, _ = make(secrets=secrets)
        assert (await intake.handle(*signed(body()))).status == 401


async def test_first_source_load_failure_fails_closed_then_recovers():
    intake, fake, clock = make()
    fake.down = True
    loop = Loop()
    r = await intake.handle(*signed(body(id="1")), submit=loop.submit_event)
    assert r.status == 401 and r.body == {"ok": False, "error": "unauthorized"}
    fake.down = False
    reads = lambda: sum(1 for c in fake.calls if c[:2] == ("select", "pa_webhook_sources"))
    n = reads()
    clock.advance(2)                                  # retry is rate-limited
    r = await intake.handle(*signed(body(id="2"), ts=int(clock.wall.timestamp())),
                            submit=loop.submit_event)
    assert r.status == 401 and reads() == n
    clock.advance(wh.SOURCE_RETRY_S)
    r = await intake.handle(*signed(body(id="3"), ts=int(clock.wall.timestamp())),
                            submit=loop.submit_event)
    assert r.status == 202 and len(loop.got) == 1


async def test_later_source_refresh_failure_keeps_last_good_copy():
    fake = FakePostgrest()
    fake.tables["pa_webhook_sources"] = [{"name": "reflex", "enabled": False}]
    intake, _, clock = make(fake=fake)
    assert (await intake.handle(*signed(body(id="1")))).status == 401   # switched off
    fake.down = True
    clock.advance(wh.SOURCE_REFRESH_S + 1)
    r = await intake.handle(*signed(body(id="2"), ts=int(clock.wall.timestamp())))
    assert r.status == 401                            # still off, not "default enabled"
    fake.down = False
    fake.tables["pa_webhook_sources"] = [{"name": "reflex", "enabled": True}]
    clock.advance(wh.SOURCE_REFRESH_S + 1)
    r = await intake.handle(*signed(body(id="3"), ts=int(clock.wall.timestamp())))
    assert r.status == 202


async def test_disabled_source_401():
    fake = FakePostgrest()
    fake.tables["pa_webhook_sources"] = [{"name": "reflex", "enabled": False}]
    intake, _, _ = make(fake=fake)
    assert (await intake.handle(*signed(body()))).status == 401


async def test_secrets_and_signature_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    intake, fake, _ = make()
    await intake.handle(*signed(body(id="warm")))     # first source load succeeds
    fake.down = True                         # forces the warning path too
    h, d = signed(body())
    await intake.handle(h, d)
    await intake.handle({**h, "X-PathA-Signature": "sha256=" + "1" * 64}, d)
    text = caplog.text
    assert SECRET not in text and h["X-PathA-Signature"][7:] not in text


# ----------------------------------------------------- replay / idempotency --

async def test_replay_is_acknowledged_but_not_dispatched_again():
    intake, fake, clock = make()
    loop = Loop()
    req = signed(body())
    assert (await intake.handle(*req, submit=loop.submit_event)).status == 202
    clock.advance(120)                                   # still inside ±5 min
    res = await intake.handle(*req, submit=loop.submit_event)
    assert res.status == 200 and res.body["duplicate"] is True
    assert len(loop.got) == 1 and len(fake.tables["pa_events"]) == 1
    clock.advance(400)                                   # outside the window → 401
    assert (await intake.handle(*req, submit=loop.submit_event)).status == 401


async def test_duplicate_id_seen_only_by_the_database():
    """Another process (or a restart) stored it: the unique key catches it."""
    fake = FakePostgrest()
    first, _, _ = make(fake=fake)
    await first.handle(*signed(body()))
    second, _, _ = make(fake=fake)                       # fresh in-process cache
    loop = Loop()
    res = await second.handle(*signed(body(headline="Tesla again")), submit=loop.submit_event)
    assert res.status == 200 and res.body["duplicate"] and loop.got == []


async def test_store_down_still_dispatches_once():
    intake, fake, _ = make()
    await intake.handle(*signed(body(id="warm", headline="Weather")))   # sources loaded once
    fake.down = True
    loop = Loop()
    res = await intake.handle(*signed(body()), submit=loop.submit_event)
    assert res.status == 202 and res.body["stored"] is False and len(loop.got) == 1
    res = await intake.handle(*signed(body()), submit=loop.submit_event)
    assert res.body.get("duplicate") and len(loop.got) == 1


# ---------------------------------------------------------------- validation --

@pytest.mark.parametrize("bad", [
    {"headline": ""}, {"headline": "x" * 501}, {"id": "has space"}, {"id": ""},
    {"published_at": "2026-12-21T14:59:00"},                 # naive
    {"published_at": "2026-12-21T16:00:00Z"},                # > 10 min in the future
    {"published_at": "2026-12-01T00:00:00Z"},                # too old
    {"published_at": "yesterday"}, {"url": "javascript:alert(1)"},
    {"tickers": ["TSLA"] * 26}, {"tickers": ["not a ticker"]}, {"tickers": "TSLA"},
    {"companies": ["x" * 121]}, {"sentiment": True}, {"summary": "y" * 4001},
    {"source": "other"},                                     # body ≠ header source
])
async def test_invalid_bodies_422(bad):
    intake, _, _ = make()
    res = await intake.handle(*signed(body(**bad)))
    assert res.status == 422, res.body


async def test_not_json_400_and_oversized_413():
    intake, _, _ = make()
    assert (await intake.handle(*signed(None, raw=b"{nope"))).status == 400
    big = json.dumps(body(raw={"x": "a" * (wh.MAX_BODY_BYTES + 10)})).encode()
    assert (await intake.handle(*signed(None, raw=big))).status == 413


def test_clean_text_strips_control_and_bidi():
    assert wh.clean_text("a\x00b\u202e c\n\nd", 100, "h") == "a b c d"


# ------------------------------------------------------------------ matching --

async def test_explicit_tickers_beat_aliases_and_unwatched_are_dropped():
    intake, _, _ = make()
    loop = Loop()
    res = await intake.handle(*signed(body(tickers=["nvda", "ZZZZ"])), submit=loop.submit_event)
    assert res.body["matched"] == {"NVDA": "dispatched"}       # Tesla text ignored
    assert loop.got[0][1].relevance == wh.RELEVANCE_EXPLICIT


async def test_cashtag_and_companies_matching():
    intake, _, _ = make()
    loop = Loop()
    r1 = await intake.handle(*signed(body(id="a", headline="$AMD jumps on guidance")),
                             submit=loop.submit_event)
    assert r1.body["matched"] == {"AMD": "dispatched"}
    r2 = await intake.handle(*signed(body(id="b", headline="Chipmaker wins deal",
                                          companies=["Micron Technology"])),
                             submit=loop.submit_event)
    assert r2.body["matched"] == {"MU": "dispatched"}
    r3 = await intake.handle(*signed(body(id="c", headline="Rates rise",
                                          summary="Palantir shares fell")),
                             submit=loop.submit_event)
    assert r3.body["matched"] == {"PLTR": "dispatched"}


async def test_unmatched_is_stored_only():
    intake, fake, _ = make()
    loop = Loop()
    res = await intake.handle(*signed(body(headline="Weather is nice")), submit=loop.submit_event)
    assert res.status == 202 and res.body["status"] == "unmatched" and loop.got == []
    assert fake.tables["pa_events"][0]["status"] == "unmatched"


# ------------------------------------------------------- debounce / deferral --

async def test_debounce_per_ticker_60s():
    intake, fake, clock = make()
    loop = Loop()
    await intake.handle(*signed(body(id="1")), submit=loop.submit_event)
    clock.advance(30)
    r = await intake.handle(*signed(body(id="2"), ts=int(clock.wall.timestamp())),
                            submit=loop.submit_event)
    assert r.body["status"] == "debounced" and len(loop.got) == 1
    r = await intake.handle(*signed(body(id="3", headline="Nvidia news"),
                                    ts=int(clock.wall.timestamp())), submit=loop.submit_event)
    assert r.body["status"] == "dispatched"                    # other ticker unaffected
    clock.advance(31)
    r = await intake.handle(*signed(body(id="4"), ts=int(clock.wall.timestamp())),
                            submit=loop.submit_event)
    assert r.body["status"] == "dispatched" and len(loop.got) == 3


async def test_off_hours_or_no_loop_defers_for_the_0400_replay():
    intake, fake, _ = make()
    loop = Loop(ok=False)                                     # loop says closed
    r = await intake.handle(*signed(body(id="1")), submit=loop.submit_event)
    assert r.body["status"] == "deferred"
    r = await intake.handle(*signed(body(id="2", headline="Nvidia news")), submit=None)
    assert r.body["status"] == "deferred"
    pending = await PathAStore(fake).pending_events(NOW - timedelta(hours=1))
    assert {p["event_id"] for p in pending} == {"1", "2"}
    # deferral doesn't start the debounce window
    r = await intake.handle(*signed(body(id="3")), submit=Loop().submit_event)
    assert r.body["status"] == "dispatched"


async def test_submit_exception_is_contained():
    intake, _, _ = make()

    def boom(*a):
        raise RuntimeError("x")

    r = await intake.handle(*signed(body()), submit=boom)
    assert r.status == 202 and r.body["status"] == "deferred"


async def test_rate_limit_per_source():
    fake = FakePostgrest()
    fake.tables["pa_webhook_sources"] = [{"name": "reflex", "rate_per_min": 4}]
    intake, _, _ = make(fake=fake)
    codes = [(await intake.handle(*signed(body(id=f"r{i}")))).status for i in range(3)]
    assert codes[0] == 202 and 429 in codes


def test_news_item_from_row_replay_matches_live():
    row = {"source": "reflex", "headline": "Nvidia beats earnings estimates",
           "published_at": "2026-12-21T14:59:00+00:00", "sentiment": "0.6",
           "url": "https://example.com/a", "match_kinds": {"NVDA": "explicit"},
           "credibility": 0.8}
    it = wh.news_item_from_row(row, "NVDA")
    assert it.direction == "up" and it.relevance == 1.0 and it.credibility == 0.8
    assert it.event_type.value == "earnings" and it.sources[0].verified is False


@pytest.mark.parametrize("s,want", [("bullish", "up"), ("Negative", "down"), (0.1, "none"),
                                    (-0.5, "down"), (40, "up"), (None, "none"), ("meh", "none")])
def test_direction_from_sentiment(s, want):
    assert wh.direction_from_sentiment(s) == want
