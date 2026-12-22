"""Press-release wire listener (PR Newswire / Business Wire RSS)."""
from __future__ import annotations

from datetime import timedelta
from email.utils import format_datetime

import httpx

from app.path_a.listen.listeners.wires import (Feed, WiresListener, build_matcher,
                                               exchange_tickers, match_release, parse_rss)
from app.path_a.listen.models import Targets

from tests.path_a.listen._fakes import T0, Clock, Collector, Sleeps, run_until_cancelled


def item(title, desc, guid, when):
    return (f"<item><title>{title}</title><link>https://wire.example/{guid}</link>"
            f"<guid>{guid}</guid><description><![CDATA[<p>{desc}</p>]]></description>"
            f"<pubDate>{format_datetime(when)}</pubDate></item>")


def rss(*items) -> bytes:
    return ("<?xml version='1.0'?><rss version='2.0'><channel><title>w</title>"
            + "".join(items) + "</channel></rss>").encode()


FRESH = T0 - timedelta(minutes=3)
OLD = T0 - timedelta(hours=3)
TARGETS = Targets(symbols=frozenset({"ALAB", "KLAC", "META"}),
                  aliases={"ALAB": ("Astera Labs",), "KLAC": ("KLA Corporation",),
                           "META": ("Meta Platforms",)})


def test_parse_rss_unescapes_and_dates():
    body = rss(item("EIG&amp;amp;apos;s MidOcean deal", "LONDON--(BUSINESS WIRE)-- text", "g1", FRESH))
    [e] = parse_rss(body)
    assert e["title"] == "EIG's MidOcean deal"
    assert e["published"] == FRESH.astimezone(e["published"].tzinfo)
    assert "<p>" not in e["description"]
    assert e["link"] == "https://wire.example/g1"


def test_exchange_tag_variants():
    t = "Astera Labs (NASDAQ: ALAB) and KLA (Nasdaq:KLAC), Foo (NYSE American: FOO) (NYSE: bar)"
    assert exchange_tickers(t) == ["ALAB", "KLAC", "FOO", "BAR"]
    assert exchange_tickers("no tags here") == []


def test_match_release_rules():
    m = build_matcher(TARGETS.aliases, TARGETS.symbols)
    e = {"title": "Astera Labs Announces Q4 Date", "description": "SANTA CLARA (NASDAQ: ALAB)"}
    assert match_release(e, TARGETS.symbols, m) == (("ALAB",), "exchange")
    e = {"title": "Tiny Co partners with KLA Corporation", "description": "(NASDAQ: TINY) ..."}
    assert match_release(e, TARGETS.symbols, m) == ((), "other_company")
    e = {"title": "KLA Corporation to present at conference", "description": "MILPITAS"}
    assert match_release(e, TARGETS.symbols, m) == (("KLAC",), "alias")
    e = {"title": "Metaverse startup raises seed", "description": ""}
    assert match_release(e, TARGETS.symbols, m)[0] == ()


class FakeWire:
    def __init__(self, bodies, status=200):
        self.bodies = list(bodies)
        self.status = status
        self.log = []

    def __call__(self, req):
        self.log.append(dict(req.headers))
        if self.status != 200:
            return httpx.Response(self.status)
        if req.headers.get("if-none-match") == "v-last":
            return httpx.Response(304)
        body = self.bodies.pop(0)
        etag = "v-last" if not self.bodies else "v1"
        return httpx.Response(200, content=body, headers={"ETag": etag})


def make(handler, feeds=(Feed("prnewswire", "https://prn.example/rss"),), **kw):
    sl = Sleeps(**kw)
    lst = WiresListener(feeds=feeds, transport=httpx.MockTransport(handler), sleep=sl,
                        clock=Clock())
    sl.listener = lst
    lst.set_targets(TARGETS)
    return lst, sl


async def test_priming_dedupe_and_conditional_get():
    b1 = rss(item("Astera Labs old news (NASDAQ: ALAB)", "", "a", OLD),
             item("KLA Corporation wins order", "MILPITAS, Calif.", "b", FRESH),
             item("Unrelated Co (NYSE: UNR) news", "", "c", FRESH))
    b2 = rss(item("Astera Labs new launch", "(NASDAQ: ALAB)", "d", FRESH),
             item("KLA Corporation wins order", "MILPITAS, Calif.", "b", FRESH),
             item("Astera Labs older item after priming", "(NASDAQ: ALAB)", "e", OLD))
    fake = FakeWire([b1, b2])
    lst, _ = make(fake)
    out = Collector()
    feed = lst.feeds[0]
    assert await lst.poll_feed(feed, out) == 1
    assert out.items[0].symbols == ("KLAC",) and out.items[0].meta["match"] == "alias"
    assert out.items[0].author == "prnewswire" and out.items[0].text == out.items[0].headline
    assert await lst.poll_feed(feed, out) == 2                   # d + e (primed now), b deduped
    assert [i.symbols for i in out.items[1:]] == [("ALAB",), ("ALAB",)]
    assert fake.log[1].get("if-none-match") == "v1"
    assert await lst.poll_feed(feed, out) == 0                   # 304
    assert fake.log[2].get("if-none-match") == "v-last"
    assert fake.log[0]["user-agent"].startswith("FacadesSimmer/")


async def test_one_failing_feed_does_not_stop_the_other():
    good = rss(item("KLA Corporation wins order", "", "z", FRESH))

    def handler(req):
        if req.url.host == "bad.example":
            return httpx.Response(403)
        return httpx.Response(200, content=good)
    feeds = (Feed("bad", "https://bad.example/rss"), Feed("good", "https://good.example/rss"))
    lst, sl = make(handler, feeds=feeds)
    out = Collector()
    await run_until_cancelled(lst, out)
    assert len(out.items) == 1
    assert sl.states[0][0] == "up" and "failing: bad" in sl.states[0][1]
    assert lst.health()["feeds"] == {"bad": "HTTP 403", "good": "ok"}


async def test_all_feeds_failing_is_down_with_backoff():
    lst, sl = make(FakeWire([], status=500), stop_after=2)
    await run_until_cancelled(lst, Collector())
    assert [s for s, _ in sl.states] == ["down", "down"]
    assert sl.calls == [120.0, 240.0]


async def test_no_watched_tickers_does_not_poll():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, content=rss())
    sl = Sleeps()
    lst = WiresListener(feeds=(Feed("p", "https://p.example"),),
                        transport=httpx.MockTransport(handler), sleep=sl, clock=Clock())
    sl.listener = lst
    await run_until_cancelled(lst, Collector())
    assert calls == [] and sl.states[0][0] == "off"
