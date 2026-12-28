"""The News tab route (spec §18.15): Simmer-user gate, validation, states, has_news,
public fields only, entity decoding, the store fallback and the 15 s cache."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import app.config as config
from app.auth import get_current_user
from app.config import Settings
from app.path_a.listen import api, public_api

NOW = datetime(2026, 12, 22, 17, 10, tzinfo=timezone.utc)      # 12:10 ET
DAY = date(2026, 12, 22)
URL = "/simmer/news/{}/today"


def step(name, ok, at="2026-12-22T17:05:50+00:00", data=None):
    return {"name": name, "ok": ok, "reason": "r", "at": at, "data": data or {},
            "cost_usd": 0.01, "latency_s": 1.0}


def row(**kw):
    base = {"id": "a1", "ticker": "NVDA", "day": DAY.isoformat(), "platform": "x",
            "item_key": "1", "author": "deitaone",
            "headline": "S&amp;amp;P: NVIDIA CORP. RATING LOWERED TO &#39;AA-&#39;",
            "url": "https://x.com/deitaone/status/1", "published_at": "2026-12-22T17:05:31+00:00",
            "heard_at": "2026-12-22T17:05:35+00:00", "outcome": "unconfirmed",
            "direction": "down",
            "steps": [step("filter", True), step("judge", True), step("verdict", True),
                      step("stock", False, data={"confirm_s": 300.0}),
                      step("decision", False, data={"tier": None})],
            "verdict": {"gist": "S&amp;P lowers Nvidia rating", "direction": "down",
                        "materiality": 0.6, "sentiment": -0.6, "model": "secret-model-name",
                        "tier": "gemini", "confidence": 0.9},
            "grading": {"lead_s": 3.8, "fav_pct": {"10": 0.07}, "adv_pct": {"10": 0.42}},
            "cost_usd": 0.02}
    base.update(kw)
    return base


FIRE = row(id="a2", heard_at="2026-12-22T17:20:00+00:00", outcome="would_trade",
           platform="benzinga", author=None, headline="Nvidia export curbs",
           steps=[step("filter", True), step("judge", True), step("verdict", True),
                  step("stock", True, data={"confirm_s": 60.0}),
                  step("decision", True, at="2026-12-22T17:21:00+00:00",
                       data={"tier": "stock_only", "play": "long put", "confirm_s": 60.0})],
           grading={"lead_s": 20.0, "fav_pct": {"10": 1.2, "20": 1.8},
                    "adv_pct": {"10": 0.1, "20": 0.2}})
WEAK = row(id="a3", heard_at="2026-12-22T16:00:00+00:00", outcome="weak",
           headline="Elon joke", steps=[step("filter", True), step("judge", False)],
           verdict=None)


class FakeStore:
    def __init__(self, rows=None, fail=False):
        self.rows = rows or []
        self.fail = fail
        self.calls = 0

    async def items(self, *, ticker=None, day=None, **kw):
        self.calls += 1
        self.kw = kw
        if self.fail:
            raise RuntimeError("down")
        return [r for r in self.rows if r["ticker"] == ticker and r["day"] == day.isoformat()]


class FakeService:
    def __init__(self, *, enabled=True, window_open=True, tickers=("NVDA",), on_demand=(),
                 excluded=(), snap=None, store=None):
        self.settings = SimpleNamespace(enabled=enabled)
        self.window_open = window_open
        self.tickers = {t: t for t in tickers}
        self.on_demand = {t: DAY for t in on_demand}
        self.excluded = frozenset(excluded)
        self.snap = snap
        self.store = store or FakeStore()

    def _analyst_snapshot(self, t):
        return self.snap if t == "NVDA" else None

    def next_start(self, now=None):
        return datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(config, "_cached", Settings(auth_enabled=True,
                                                    admin_api_token="tok-for-tests"))


def client(svc, user=None, store=None, tick=None):
    app = FastAPI()
    t = {"v": 0.0}
    r = public_api.build_router(get_service=lambda req: svc,
                                get_store=lambda req: store if store is not None else
                                (svc.store if svc is not None else None),
                                clock=lambda: NOW, monotonic=lambda: t["v"])
    app.include_router(r)
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app), t


def test_requires_simmer_tool(auth_on, monkeypatch):
    async def no_tools(uid):
        return set()

    async def simmer_tool(uid):
        return {"simmer"}

    import app.entitlements as ent
    monkeypatch.setattr(ent.supabase_admin, "get_user_tools", no_tools)
    c, _ = client(FakeService(), user={"id": "u1", "auth": "supabase"})
    assert c.get(URL.format("NVDA")).status_code == 403
    monkeypatch.setattr(ent.supabase_admin, "get_user_tools", simmer_tool)
    assert c.get(URL.format("NVDA")).status_code == 200


def test_no_user_is_refused(auth_on):
    c, _ = client(FakeService())
    assert c.get(URL.format("NVDA")).status_code == 401


@pytest.mark.parametrize("bad", ["nvda1", "TOOLONGSYMBOL", "1ABC", "NV DA", "A_B", "%24NVDA"])
def test_symbol_validation(bad):
    c, _ = client(FakeService(), user={"auth": "admin"})
    assert c.get(URL.format(bad)).status_code in (404, 422)


def test_lowercase_and_class_shares_ok():
    c, _ = client(FakeService(tickers=("BRK.B",)), user={"auth": "admin"})
    r = c.get(URL.format("brk.b"))
    assert r.status_code == 200 and r.json()["symbol"] == "BRK.B"


@pytest.mark.parametrize("svc,state", [
    (FakeService(), "listening"),
    (FakeService(window_open=False), "closed"),
    (FakeService(enabled=False), "off"),
    (FakeService(excluded=("NVDA",)), "excluded"),
    (FakeService(tickers=("AMD",)), "not_watched"),
    (FakeService(tickers=(), on_demand=("NVDA",)), "listening"),
])
def test_states(svc, state):
    c, _ = client(svc, user={"auth": "admin"})
    body = c.get(URL.format("NVDA")).json()
    assert body["state"] == state
    assert (body["opens_at"] is not None) == (state == "closed")


def test_service_absent_is_off_and_reads_the_store():
    store = FakeStore([row()])
    c, _ = client(None, user={"auth": "admin"}, store=store)
    body = c.get(URL.format("NVDA")).json()
    assert body["state"] == "off" and body["has_news"] is True and store.calls == 1


def test_store_failure_is_503():
    c, _ = client(None, user={"auth": "admin"}, store=FakeStore(fail=True))
    assert c.get(URL.format("NVDA")).status_code == 503


def test_has_news_and_watch_result_from_snapshot():
    snap = {"day": DAY.isoformat(), "items": [WEAK, row(), FIRE],
            "story": [{"at": "2026-12-22T17:05:50+00:00", "platform": "x",
                       "gist": "S&amp;P lowers Nvidia rating", "direction": "down",
                       "materiality": 0.6, "item_id": "a1", "live": True, "weight": 1.0},
                      {"at": "2026-12-22T16:00:10+00:00", "platform": "x",
                       "gist": "Elon joke line", "direction": "up",
                       "materiality": 0.9, "item_id": "a3", "live": True, "weight": 1.0}]}
    c, _ = client(FakeService(snap=snap), user={"auth": "admin"})
    body = c.get(URL.format("NVDA")).json()
    assert body["has_news"] is True
    assert [i["outcome"] for i in body["items"]] == ["would_trade", "unconfirmed"]  # weak left out
    assert body["latest"]["source"] == "Benzinga" and body["latest"]["tier"] == "stock_only"
    assert body["watch_result"] == {"count": 1, "direction": "down", "tier": "stock_only",
                                    "confirm_s": 60.0, "gist": "S&P lowers Nvidia rating",
                                    "source": "Benzinga",
                                    "at": "2026-12-22T17:21:00+00:00", "listening_only": True,
                                    "paper": None}     # no paper step on this item
    assert body["grading"] == {"fav_pct_10": 1.2, "adv_pct_10": 0.1, "fav_pct_20": 1.8,
                               "adv_pct_20": 0.2}
    # the weak item's story line (a3) is left out even at high materiality
    assert body["theme"] == [{"at": "2026-12-22T17:05:50+00:00",
                              "gist": "S&P lowers Nvidia rating", "direction": "down"}]


def test_only_weak_items_is_no_news():
    c, _ = client(FakeService(store=FakeStore([WEAK])), user={"auth": "admin"})
    body = c.get(URL.format("NVDA")).json()
    assert body["has_news"] is False and body["latest"] is None and body["items"] == []
    assert body["watch_result"] is None and body["grading"] is None


def test_entities_decoded_and_source_labels():
    c, _ = client(FakeService(store=FakeStore([row()])), user={"auth": "admin"})
    it = c.get(URL.format("NVDA")).json()["latest"]
    assert it["gist"] == "S&P lowers Nvidia rating"
    assert it["source"] == "X · @deitaone"
    assert it["lead_s"] == 3.8 and it["confirm_s"] == 300.0 and it["tier"] is None


def test_public_fields_only():
    c, _ = client(FakeService(store=FakeStore([row(), FIRE])), user={"auth": "admin"})
    body = c.get(URL.format("NVDA")).json()
    text = str(body)
    for leaked in ("steps", "secret-model-name", "cost_usd", "item_key",
                   "confidence", "user", "prompt"):
        assert leaked not in text
    # per-item LLM sentiment never leaves; the day's NET sentiment is the readiness
    # signal (spec §18.17), a deliberate public field
    assert "sentiment" not in str(body["items"]) + str(body["latest"])
    assert set(body["signal"]) == {"state", "sentiment", "materiality", "confirmed",
                                   "tier", "items_n"}
    assert set(body["latest"]) == {"heard_at", "source", "gist", "direction",
                                   "materiality", "outcome", "tier", "confirm_s", "lead_s",
                                   "url", "paper", "path", "summary", "outcome_word", "chart"}
    assert set(body["items"][0]) == {"heard_at", "source", "gist", "direction",
                                     "materiality", "outcome", "tier", "confirm_s",
                                     "lead_s", "url"}


def test_no_third_party_text_only_our_gist():
    """Licensing default: no verbatim Benzinga headline or X post text, only our gist,
    the source name and the link."""
    post = "BREAKING VERBATIM POST TEXT about Nvidia export curbs"
    rows = [row(headline=post, id="b1"),
            FIRE | {"headline": "Benzinga verbatim headline words", "id": "b2"}]
    snap = {"day": DAY.isoformat(), "items": rows,
            "story": [{"at": "2026-12-22T17:05:50+00:00", "gist": "our gist",
                       "direction": "down", "materiality": 0.7, "item_id": "b1"}]}
    c, _ = client(FakeService(snap=snap, store=FakeStore(rows)), user={"auth": "admin"})
    text = str(c.get(URL.format("NVDA")).json())
    assert "VERBATIM" not in text and "verbatim" not in text and "headline" not in text
    assert "S&P lowers Nvidia rating" in text and "https://x.com/deitaone/status/1" in text


def test_memory_and_db_rows_are_merged_memory_wins():
    """MED 1: after a midday restart memory has only the newest items; the morning's
    news still comes from the DB, and memory's copy of a row wins."""
    morning = row(id="m1", heard_at="2026-12-22T14:00:00+00:00")
    db_fire = FIRE | {"outcome": "pending"}             # the DB lags memory
    snap = {"day": DAY.isoformat(), "items": [FIRE], "story": []}
    store = FakeStore([morning, db_fire])
    c, _ = client(FakeService(snap=snap, store=store), user={"auth": "admin"})
    body = c.get(URL.format("NVDA")).json()
    assert [i["heard_at"] for i in body["items"]] == ["2026-12-22T17:20:00+00:00",
                                                      "2026-12-22T14:00:00+00:00"]
    assert body["items"][0]["outcome"] == "would_trade"
    assert store.kw.get("limit", 0) >= 1000             # LOW 2: not just the newest 200


def test_memory_only_when_db_fails():
    snap = {"day": DAY.isoformat(), "items": [FIRE], "story": []}
    c, _ = client(FakeService(snap=snap, store=FakeStore(fail=True)), user={"auth": "admin"})
    body = c.get(URL.format("NVDA")).json()
    assert body["has_news"] is True


def test_single_flight_per_symbol():
    import asyncio

    class SlowStore(FakeStore):
        async def items(self, **kw):
            self.calls += 1
            await asyncio.sleep(0.05)
            return [row()]

    store = SlowStore()
    app = FastAPI()
    app.include_router(public_api.build_router(get_service=lambda r: FakeService(store=store),
                                               get_store=lambda r: store, clock=lambda: NOW))
    app.dependency_overrides[get_current_user] = lambda: {"auth": "admin"}

    async def go():
        import httpx
        tr = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=tr, base_url="http://t") as cl:
            rs = await asyncio.gather(*[cl.get(URL.format("NVDA")) for _ in range(5)])
        return rs

    rs = asyncio.run(go())
    assert all(r.status_code == 200 for r in rs)
    assert store.calls == 1


def test_unsafe_url_dropped():
    c, _ = client(FakeService(store=FakeStore([row(url="javascript:alert(1)")])),
                  user={"auth": "admin"})
    assert c.get(URL.format("NVDA")).json()["latest"]["url"] is None


def test_other_day_rows_ignored():
    old = row(day="2026-12-21")
    snap = {"day": "2026-12-21", "items": [old], "story": []}
    c, _ = client(FakeService(snap=snap, store=FakeStore([old])), user={"auth": "admin"})
    body = c.get(URL.format("NVDA")).json()
    assert body["day"] == "2026-12-22" and body["has_news"] is False


def test_cache_15s_per_symbol():
    store = FakeStore([row()])
    svc = FakeService(store=store)
    c, t = client(svc, user={"auth": "admin"})
    c.get(URL.format("NVDA"))
    c.get(URL.format("NVDA"))
    assert store.calls == 1
    t["v"] = 16.0
    c.get(URL.format("NVDA"))
    assert store.calls == 2


def test_mounted_on_the_listen_router():
    """main.mount_routers includes api.router; the News route comes with it and
    reads the service from app.state."""
    app = FastAPI()
    app.include_router(api.router)
    # this route reads the real clock: the row is dated today, not the fixed test day
    from zoneinfo import ZoneInfo
    now = datetime.now(timezone.utc)
    heard = (now - timedelta(minutes=1)).isoformat()
    today = row(day=now.astimezone(ZoneInfo("America/New_York")).date().isoformat(),
                published_at=heard, heard_at=heard)
    app.state.path_a_listen = FakeService(store=FakeStore([today]))
    app.dependency_overrides[get_current_user] = lambda: {"auth": "admin"}
    r = TestClient(app).get(URL.format("NVDA"))
    assert r.status_code == 200 and r.json()["has_news"] is True


def test_plain_and_labels():
    assert public_api.plain("a &amp;amp; b\n c") == "a & b c"
    assert public_api.plain("") is None
    assert public_api.source_label("edgar", "8-K") == "SEC 8-K"
    assert public_api.source_label("tape", None) == "Volume spike"
    assert public_api.source_label("wire", None) == "Press wire"
    assert public_api.source_label("options", None) == "Options flow"


# ------------------------------------------------------- owner 2026-12-28 --

class _Db:
    """The database's side of ``ListenStore``: a uuid comes back with dashes."""

    def __init__(self, rows):
        self.rows = rows

    async def select_many(self, table, select="*", filters=None, order=None, limit=1000,
                          offset=0):
        return [dict(r) for r in self.rows][offset:offset + limit]


def _spike(n, hhmm, outcome="unconfirmed", **kw):
    hid = f"{n:08x}7b325356915c788c98ce9e2b"
    base = dict(id=hid, platform="tape", author=None, verdict=None, url=None, outcome=outcome,
                headline=f"NVDA -0.5% on 11.{n}× volume", item_key=f"tape-{n}",
                heard_at=f"2026-12-22T{hhmm}:04+00:00",
                steps=[step("filter", True), step("stock", False), step("decision", False)])
    return row(**(base | kw))


def test_a_saved_item_and_its_copy_in_memory_are_one_row():
    # The app's id is 32 hex digits; the database hands the same id back with dashes.
    # Read as it came, every row showed twice (ANT, 2026-12-28).
    from app.path_a.listen.store import ListenStore, own_id
    hid = "4169cf407b325356915c788c98ce9e2b"
    dashed = "4169cf40-7b32-5356-915c-788c98ce9e2b"
    assert own_id(dashed) == hid and own_id(hid) == hid and own_id("a1") == "a1"
    assert own_id(None) is None
    mem = row(id=hid)
    snap = {"day": DAY.isoformat(), "items": [mem], "story": []}
    store = ListenStore(_Db([row(id=dashed), row(id="0658bcc2-133e-54ab-a84b-03120f313666",
                                                 heard_at="2026-12-22T15:00:00+00:00")]))
    c, _ = client(FakeService(snap=snap, store=store), user={"auth": "admin"})
    body = c.get(URL.format("NVDA")).json()
    assert body["pills"]["heard_n"] == 2
    assert len(body["items"]) == 2 and len(body["earlier"]) == 1


def test_plain_volume_spikes_are_counted_in_one_line_not_listed():
    rows = [_spike(1, "13:33"), _spike(2, "13:48"), _spike(3, "14:21"),      # before 09:30 ET
            _spike(4, "14:29"),
            _spike(5, "14:30"), _spike(6, "15:10"),                          # since the open
            _spike(7, "15:11", outcome="repeat"), _spike(8, "15:12", outcome="dropped"),
            # a spike a reason was found for keeps its row
            _spike(9, "16:00", verdict={"gist": "Guidance cut", "direction": "down",
                                        "materiality": 0.7, "sentiment": -0.7}),
            row(id="n1", heard_at="2026-12-22T16:30:00+00:00")]
    body = public_api.build_payload("NVDA", DAY, "listening", None, rows, [], now=NOW)
    assert body["volume_spikes"] == {"before_open": 4, "since_open": 4}
    gists = [e["gist"] for e in body["earlier"]] + [i["gist"] for i in body["items"]]
    assert not any((g or "").startswith("Volume spike") for g in gists)
    assert "Guidance cut" in gists
    assert body["pills"]["heard_n"] == 10                 # they are still counted as heard
    # none today: no line
    assert public_api.build_payload("NVDA", DAY, "listening", None, [row()], [],
                                    now=NOW)["volume_spikes"] is None


# ------------------------------------- today's session, for the dashboard's note ---
def _hours(days):
    from app.path_a.listen.hours import MarketHours, _Day
    h = MarketHours()
    for d, trading, close in days:
        h._days[d] = _Day(d, trading, None, close)
    return h


def test_session_says_todays_close_and_the_next_trading_day():
    from datetime import date as D, datetime as DT, timedelta as TD
    from types import SimpleNamespace as NS
    day = NOW.astimezone(public_api.ET).date()
    half = DT.combine(day, DT.min.time().replace(hour=13), tzinfo=public_api.ET)
    # a half day today, then a holiday, a weekend, and the next session
    h = _hours([(day, True, half), (day + TD(days=1), False, None), (day + TD(days=2), False, None),
                (day + TD(days=3), True, None)])
    got = public_api.session_payload(NS(parts=NS(hours=h)), NOW)
    assert got == {"day": day.isoformat(), "trading": True, "close": half.isoformat(),
                   "next_day": (day + TD(days=3)).isoformat()}
    # not a trading day: no close
    h2 = _hours([(day, False, None), (day + TD(days=1), True, None)])
    got = public_api.session_payload(NS(parts=NS(hours=h2)), NOW)
    assert (got["trading"], got["close"], got["next_day"]) == (False, None, (day + TD(days=1)).isoformat())
    # the next day was not read: no guess
    h3 = _hours([(day, True, None)])
    got = public_api.session_payload(NS(parts=NS(hours=h3)), NOW)
    assert got["trading"] is True and got["close"] and got["next_day"] is None


def test_session_is_empty_when_the_calendar_was_not_read():
    from types import SimpleNamespace as NS
    from app.path_a.listen.hours import MarketHours
    day = NOW.astimezone(public_api.ET).date().isoformat()
    empty = {"day": day, "trading": None, "close": None, "next_day": None}
    assert public_api.session_payload(NS(parts=NS(hours=MarketHours())), NOW) == empty   # never the weekday guess
    assert public_api.session_payload(None, NOW) == empty
    assert public_api.session_payload(NS(parts=NS(hours=None)), NOW) == empty

    class Broken:
        def session_of(self, d):
            raise RuntimeError("x")
    assert public_api.session_payload(NS(parts=NS(hours=Broken())), NOW) == empty


def test_session_route_needs_a_login(auth_on):
    from types import SimpleNamespace as NS
    day = NOW.astimezone(public_api.ET).date()
    svc = NS(parts=NS(hours=_hours([(day, True, None)])))
    c, _ = client(svc)
    assert c.get(public_api.SESSION_PATH).status_code in (401, 403)
    c, _ = client(svc, user={"auth": "admin"})
    r = c.get(public_api.SESSION_PATH)
    assert r.status_code == 200 and r.json()["trading"] is True and r.json()["day"] == day.isoformat()


@pytest.mark.parametrize("role", ["simmer", "all"])
def test_in_the_real_app_the_session_address_reaches_the_session_route(role):
    # review 2026-12-28: under /simmer/news/ the older "/simmer/news/{symbol}" route,
    # mounted first, answered it as a ticker. Checked on the app's own routes
    # (main.mount_routers), not on this router alone.
    from app import main
    app = FastAPI()
    main.mount_routers(app, role)
    app.dependency_overrides[get_current_user] = lambda: {"auth": "admin"}
    c = TestClient(app, raise_server_exceptions=False)
    r = c.get(public_api.SESSION_PATH)
    assert r.status_code == 200 and set(r.json()) == {"day", "trading", "close", "next_day"}
    # and the address it must not have: that one is answered by the ticker route
    old = c.get("/simmer/news/session")
    assert not (old.status_code == 200 and set(old.json()) == {"day", "trading", "close", "next_day"})
