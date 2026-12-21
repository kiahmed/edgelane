"""Golden-set source readers — pure parsers + fake transports only (no network)."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import httpx
import pytest

from app.path_a.contracts import EventType
from app.path_a.lab.golden import ET
from app.path_a.lab.sources import earnings as E
from app.path_a.lab.sources import news as N
from app.path_a.lab.sources import path_b as PB
from app.path_a.lab.sources import tradier_bars as TB


# ── Tradier ──────────────────────────────────────────────────────────────────

def test_parse_timesales_list_and_single():
    row = {"time": "2026-12-18T07:41:00", "timestamp": 1, "price": 1, "open": 10, "high": 11,
           "low": 9.5, "close": 10.5, "volume": 1200, "vwap": 10.2}
    bars = TB.parse_timesales({"series": {"data": [row, {**row, "time": "2026-12-18T07:40:00"}]}})
    assert [b.ts.minute for b in bars] == [40, 41]
    assert bars[0].ts.tzinfo == ET and bars[0].ts.utcoffset().total_seconds() == -5 * 3600
    assert TB.parse_timesales({"series": {"data": row}})[0].vwap == 10.2
    assert TB.parse_timesales({"series": None}) == []
    assert TB.parse_timesales("garbage") == []


def test_parse_daily():
    d = TB.parse_daily({"history": {"day": [
        {"date": "2026-12-18", "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 9},
        {"date": "2026-12-17", "open": 1, "high": 2, "low": 0.5, "close": 1.2, "volume": 9}]}})
    assert [x.day for x in d] == [date(2026, 12, 17), date(2026, 12, 18)]
    assert TB.parse_daily({"history": None}) == []


async def test_tradier_reader_caches_and_uses_market_data_only(tmp_path):
    seen = []

    def handler(req: httpx.Request):
        seen.append(req.url.path)
        return httpx.Response(200, json={"series": {"data": [
            {"time": "2026-12-18T09:30:00", "open": 1, "high": 1, "low": 1, "close": 1,
             "volume": 1}]}})

    tb = TB.TradierBars("t0k", cache_dir=tmp_path, transport=httpx.MockTransport(handler))
    a = await tb.timesales("NVDA", date(2026, 12, 18), date(2026, 12, 18), "1min")
    b = await tb.timesales("NVDA", date(2026, 12, 18), date(2026, 12, 18), "1min")
    assert a == b and len(a) == 1
    assert seen == ["/v1/markets/timesales"]            # second call served from cache
    assert "t0k" not in "".join(p.read_text() for p in tmp_path.iterdir())


async def test_tradier_reader_does_not_cache_errors(tmp_path):
    def handler(req):
        return httpx.Response(400, text="Invalid parameter, start")

    tb = TB.TradierBars("x", cache_dir=tmp_path, transport=httpx.MockTransport(handler))
    assert await tb.timesales("NVDA", date(2026, 1, 1), date(2026, 1, 2), "1min") == []
    assert list(tmp_path.iterdir()) == []


# ── Path B ───────────────────────────────────────────────────────────────────

ROW = {"symbol": "SNDK", "session_date": "2026-12-18", "dir": "down", "gap": -0.0482,
       "crowd": "mixed", "outcome": "faded", "direction_right": True,
       "llm": {"at": "2026-12-18T09:31:02.85-05:00", "catalyst_type": "M&A",
               "one_liner": "Sell bear call: deal worries."}}


def test_seed_from_row():
    s = PB.seed_from_row(ROW)
    assert s.ticker == "SNDK" and s.session_date == date(2026, 12, 18)
    assert s.gap_pct == pytest.approx(-4.82) and s.event_type is EventType.MNA
    assert s.llm_at.tzinfo is not None
    assert PB.seed_from_row({"symbol": "X"}) is None
    assert PB.seed_from_row({**ROW, "llm": None}).event_type is None


def test_catalyst_item_is_search_origin_unverified():
    item = PB.catalyst_item(PB.seed_from_row(ROW))
    assert item.origin == "search" and item.sources[0].verified is False
    assert item.published_at == PB.seed_from_row(ROW).llm_at
    assert PB.catalyst_item(PB.seed_from_row({**ROW, "llm": {}})) is None


@pytest.mark.parametrize("raw,want", [("macro_sector", EventType.MACRO),
                                      ("earnings", EventType.EARNINGS),
                                      ("weird", EventType.OTHER), (None, None)])
def test_map_catalyst(raw, want):
    assert PB.map_catalyst(raw) is want


async def test_fetch_rows_is_get_only_and_pages():
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.params.get("offset")))
        off = int(req.url.params["offset"])
        return httpx.Response(200, json=[ROW] * (2 if off == 0 else 1))

    class S:
        supabase_url = "https://sb.test"
        supabase_service_key = "k"

    rows = await PB.fetch_rows(S(), page=2, transport=httpx.MockTransport(handler))
    assert len(rows) == 3
    assert calls == [("GET", "0"), ("GET", "2")]


# ── headlines ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("h,want", [
    ("Nvidia beats estimates, raises outlook", EventType.EARNINGS),
    ("Morgan Stanley upgrades Micron to overweight", EventType.ANALYST),
    ("AMD agrees to buy chip startup in $2B acquisition", EventType.MNA),
    ("FDA approves new drug", EventType.REGULATORY),
    ("Tesla CEO steps down", EventType.EXEC_CHANGE),
    ("Company announces $5B share repurchase", EventType.BUYBACK),
    ("Sandisk prices offering of 10M shares", EventType.OFFERING),
    ("Stocks to watch this week", EventType.OTHER),
])
def test_classify_headline(h, want):
    assert N.classify_headline(h) is want


def test_headline_direction():
    assert N.headline_direction("Shares surge after upgrade") == "up"
    assert N.headline_direction("Stock plunges on guidance cut") == "down"
    assert N.headline_direction("Company to present at conference") == "none"


def test_relevance_and_aliases():
    assert N.company_aliases("NVIDIA Corp") == ["NVIDIA"]
    assert N.company_aliases("Advanced Micro Devices Inc") == ["Advanced Micro"]
    assert N.company_aliases("Western Digital Corp") == ["Western Digital"]
    assert N.relevance_of("NVDA", "Nvidia eyes acquisition", ["NVDA"], ["NVIDIA"]) == 1.0
    assert N.relevance_of("NVDA", "$NVDA rallies", ["NVDA", "AMD"]) == 1.0
    assert N.relevance_of("ARM", "Arm wrestling champions", ["ARM"]) == 0.3   # ticker is case-sensitive
    assert N.relevance_of("MU", "Chip stocks fall", ["MU"]) == 0.3
    assert N.relevance_of("MU", "Market wrap", ["A", "B", "C", "MU"]) == 0.1


def test_articles_to_items_dedupes_dates_and_novelty():
    t = datetime(2026, 12, 18, 12, 0)                     # naive UTC as simmer_news returns
    arts = [
        {"headline": "Micron beats estimates on AI memory demand", "published_at": t,
         "source": "Reuters", "url": "https://r.test/1", "symbols": ["MU"]},
        {"headline": "Micron beats estimates on AI memory demand", "published_at": t,
         "source": "yahoo", "url": "https://y.test/1", "symbols": ["MU"]},
        {"headline": "Micron beats estimates on AI memory demand, shares jump",
         "published_at": t.replace(minute=5), "source": "yahoo", "url": "", "symbols": ["MU"]},
        {"headline": "undated", "published_at": None},
    ]
    items = N.articles_to_items("MU", arts, ["Micron"])
    assert len(items) == 2
    assert items[0].published_at == t.replace(tzinfo=timezone.utc)
    assert items[0].published_at.tzinfo == ET
    assert items[0].novelty == 1.0 and items[1].novelty == 0.2
    assert items[0].credibility == 0.9 and items[0].relevance == 1.0
    assert items[0].origin == "golden" and items[0].sources[0].verified is True
    assert items[0].event_type is EventType.EARNINGS and items[0].direction == "up"


# ── earnings calendar ────────────────────────────────────────────────────────

def test_earnings_parse_and_reacting_day():
    rows = E.parse_calendar({"earningsCalendar": [
        {"symbol": "MU", "date": "2026-12-17", "hour": "amc"},
        {"symbol": "CCL", "date": "2026-12-18", "hour": "bmo"},
        {"symbol": "BAD"}]})
    assert len(rows) == 2

    def nxt(d):
        return date(2026, 12, 18) if d == date(2026, 12, 17) else date(2026, 12, 21)

    days = E.reacting_days(rows, nxt)
    assert days == {"MU": {date(2026, 12, 18)}, "CCL": {date(2026, 12, 18)}}


async def test_earnings_fetch_slices_weekly(monkeypatch):
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.url.params["from"], req.url.params["to"]))
        assert "token" not in req.url.params and req.headers["X-Finnhub-Token"] == "k"
        return httpx.Response(200, content=json.dumps({"earningsCalendar": []}))

    async def no_sleep(_):
        return None

    monkeypatch.setattr(E.asyncio, "sleep", no_sleep)
    await E.fetch_calendar(date(2026, 12, 1), date(2026, 12, 15), "k",
                           transport=httpx.MockTransport(handler))
    assert seen == [("2026-12-01", "2026-12-07"), ("2026-12-08", "2026-12-14"),
                    ("2026-12-15", "2026-12-15")]
