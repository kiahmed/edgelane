"""SEC EDGAR current-filings listener."""
from __future__ import annotations

from datetime import timedelta

import httpx

from app.path_a.listen.listeners.edgar import EdgarListener, headline_for, parse_feed
from app.path_a.listen.models import Targets

from tests.path_a.listen._fakes import T0, Clock, Collector, Mono, Sleeps, run_until_cancelled, settings


def entry(acc, cik, company, updated, items, form="8-K"):
    rows = "".join(f"&lt;br&gt;Item {n}: {d}\n" for n, d in items)
    return f"""<entry>
<title>{form} - {company} ({cik}) (Filer)</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/edgar/data/{int(cik)}/x/{acc}-index.htm"/>
<summary type="html"> &lt;b&gt;Filed:&lt;/b&gt; 2026-12-22 &lt;b&gt;AccNo:&lt;/b&gt; {acc} &lt;b&gt;Size:&lt;/b&gt; 1 MB
{rows}</summary>
<updated>{updated}</updated>
<category scheme="https://www.sec.gov/" label="form type" term="{form}"/>
<id>urn:tag:sec.gov,2008:accession-number={acc}</id>
</entry>"""


def feed(*entries) -> bytes:
    return ('<?xml version="1.0" encoding="ISO-8859-1" ?>\n'
            '<feed xmlns="http://www.w3.org/2005/Atom"><title>Latest Filings</title>'
            + "".join(entries) + "</feed>").encode("latin-1")


TICKERS = {"0": {"cik_str": 1736297, "ticker": "ALAB", "title": "Astera Labs, Inc."},
           "1": {"cik_str": 319201, "ticker": "KLAC", "title": "KLA Corp"},
           "2": {"cik_str": 866787, "ticker": "AZO", "title": "AutoZone"}}

FRESH = (T0 - timedelta(minutes=2)).astimezone().isoformat()
OLD = (T0 - timedelta(hours=2)).isoformat()


class FakeSEC:
    def __init__(self, feeds):
        self.feeds = list(feeds)          # successive 8-K feed bodies
        self.log = []

    def __call__(self, req):
        self.log.append((str(req.url), dict(req.headers)))
        if req.url.path == "/files/company_tickers.json":
            return httpx.Response(200, json=TICKERS)
        if "type=6-K" in str(req.url):
            return httpx.Response(200, content=feed())
        body = self.feeds.pop(0) if len(self.feeds) > 1 else self.feeds[0]
        return httpx.Response(200, content=body)


def make(fake, watched=("ALAB", "KLAC"), **kw):
    sl = Sleeps(**kw)
    lst = EdgarListener(settings(sec_contact_email="ops@example.invalid"),
                        transport=httpx.MockTransport(fake), sleep=sl, clock=Clock(),
                        monotonic=Mono())
    sl.listener = lst
    lst.set_targets(Targets(symbols=frozenset(watched)))
    return lst, sl


def test_parse_feed_and_headline():
    body = feed(entry("0001171843-26-008203", "0000866787", "AUTOZONE INC", OLD,
                      [("1.01", "Entry into a Material Definitive Agreement"),
                       ("9.01", "Financial Statements and Exhibits")]))
    [f] = parse_feed(body)
    assert f["form"] == "8-K" and f["cik"] == "0000866787" and f["role"] == "filer"
    assert f["accession"] == "0001171843-26-008203"
    assert f["url"].endswith("-index.htm")
    assert [n for n, _ in f["items"]] == ["1.01", "9.01"]
    assert headline_for(f) == "8-K AUTOZONE INC: Entry into a Material Definitive Agreement"
    assert parse_feed(b"") == []


def test_parse_feed_rejects_garbage():
    import pytest
    with pytest.raises(ValueError):
        parse_feed(b"<feed><entry>")


async def test_first_poll_primes_then_emits_new_watched_filings():
    first = feed(entry("0000000001-26-000001", "0001736297", "Astera Labs, Inc.", OLD,
                       [("2.02", "Results of Operations and Financial Condition")]),
                 entry("0000000002-26-000002", "0000319201", "KLA CORP", FRESH,
                       [("8.01", "Other Events")]),
                 entry("0000000003-26-000003", "0000866787", "AUTOZONE INC", FRESH,
                       [("8.01", "Other Events")]))
    second = feed(entry("0000000004-26-000004", "0001736297", "Astera Labs, Inc.", OLD,
                        [("1.01", "Entry into a Material Definitive Agreement")]),
                  entry("0000000002-26-000002", "0000319201", "KLA CORP", FRESH,
                        [("8.01", "Other Events")]))
    fake = FakeSEC([first, second])
    lst, _ = make(fake)
    out = Collector()
    assert await lst.poll_once(out) == 1                      # old ALAB primed, AZO unwatched
    assert out.items[0].symbols == ("KLAC",) and out.items[0].item_key == \
        "edgar-0000000002-26-000002"
    assert out.items[0].meta["items"] == ["8.01"]
    assert await lst.poll_once(out) == 1                      # after priming: any new filing
    assert out.items[1].symbols == ("ALAB",)
    urls = [u for u, _ in fake.log]
    assert sum("type=6-K" in u for u in urls) == 1             # 6-K only on the 1st of 3 polls
    assert sum(u.endswith("company_tickers.json") for u in urls) == 1   # cached
    ua = fake.log[0][1]["user-agent"]
    assert ua.startswith("EdgeLane ")


async def test_target_ciks_extend_the_sec_map():
    body = feed(entry("0000000009-26-000009", "0000000042", "NEWCO", FRESH, [("8.01", "x")]))
    fake = FakeSEC([body])
    lst, _ = make(fake, watched=("NEWC",))
    lst.set_targets(Targets(symbols=frozenset({"NEWC"}), ciks={"NEWC": "42"}))
    out = Collector()
    await lst.poll_once(out)
    assert [i.symbols for i in out.items] == [("NEWC",)]


async def test_blocked_backs_off_ten_minutes():
    fake = lambda req: httpx.Response(403, text="Undeclared Automated Tool")   # noqa: E731
    lst, sl = make(fake)
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [600.0] and sl.states[0][0] == "down"


async def test_no_watched_tickers_does_not_poll():
    calls = []

    def fake(req):
        calls.append(req)
        return httpx.Response(200)
    lst, sl = make(fake, watched=())
    await run_until_cancelled(lst, Collector())
    assert calls == [] and sl.states[0][0] == "off"


async def test_errors_back_off_then_recover():
    state = {"n": 0}
    good = feed(entry("0000000005-26-000005", "0000319201", "KLA CORP", FRESH, [("8.01", "x")]))

    def fake(req):
        if req.url.path == "/files/company_tickers.json":
            return httpx.Response(200, json=TICKERS)
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(500)
        return httpx.Response(200, content=good)
    lst, sl = make(fake, stop_after=2)
    out = Collector()
    await run_until_cancelled(lst, out)
    assert sl.states[0][0] == "down" and sl.calls[0] == 120.0
    assert sl.states[1][0] == "up" and len(out.items) == 1
