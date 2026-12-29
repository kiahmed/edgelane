"""The cost and connection view (owner, 2026-12-29): one row per listening source — what
it connects to, how often it is read, and what it has cost today and since the first
record. An unread figure is None, never 0; a credential is set / missing, never shown."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.config as config
from app.auth import get_current_user
from app.config import Settings
from app.path_a.listen import api, costs
from app.path_a.listen.settings import DEFAULTS
from app.path_a.listen.store import ListenStore

from tests.path_a.listen import test_service as ts

DAY = date(2026, 12, 29)
KEYS = SimpleNamespace(x_bearer_token="", x_api_key="k", x_api_secret="s", gemini_api_key="g",
                       openrouter_api_key="", alpaca_key_id="a", alpaca_secret_key="b",
                       active_tradier_token="t")
SECRETS = ("k", "s", "g")


def call(ts_iso, backend, cost, searches=0):
    return {"ts": ts_iso, "backend": backend, "cost_usd": cost, "searches": searches}


def build(**kw):
    base = dict(day=DAY, settings=DEFAULTS, app_settings=KEYS,
                health={"x": {"state": "up", "detail": "following 47 handles",
                              "connected_at": "2026-12-29T15:22:47+00:00"},
                        "wires": {"state": "up", "detail": "polling"}},
                repos_health={"state": "on", "stalled": None}, consts={"edgar": 60.0, "wires": 60.0},
                x_days=[{"day": "2026-12-22", "posts": 72, "lookups": 44},
                        {"day": "2026-12-29", "posts": 7, "lookups": 8}],
                x_live={"posts": 9, "lookups": 8},
                calls_before=costs.sum_calls([call("2026-12-22T14:48:58+00:00", "openrouter", 0.0),
                                              call("2026-12-23T15:00:00+00:00", "gemini", 1.25, 3)]),
                calls_today=costs.sum_calls([call("2026-12-29T15:11:26+00:00", "gemini", 0.017072, 1),
                                             call("2026-12-29T15:28:35+00:00", "gemini", 0.029687, 2)]))
    base.update(kw)
    out = costs.build(**base)
    return out, {r["key"]: r for r in out["sources"]}


def test_x_is_priced_from_what_x_bills_and_today_uses_the_larger_count():
    out, rows = build()
    x = rows["x"]
    assert x["today"] == {"posts": 9, "lookups": 8}            # the stream's count runs ahead
    assert x["today_usd"] == pytest.approx(9 * 0.005 + 8 * 0.01)
    assert x["since_usd"] == pytest.approx(72 * 0.005 + 44 * 0.01 + 9 * 0.005 + 8 * 0.01)
    assert x["since_day"] == "2026-12-22"
    assert x["state"] == "up" and x["how"] == "stream" and x["pace"] == []
    assert x["credential"] is True and x["paid"] is True


def test_model_calls_are_summed_per_provider_with_their_first_day():
    out, rows = build()
    g, o = rows["gemini"], rows["openrouter"]
    assert g["today_usd"] == 0.0468 and g["today"] == {"calls": 2, "searches": 3}   # 4 decimals
    assert g["since_usd"] == 1.2968 and g["since_day"] == "2026-12-23"
    assert o["today_usd"] == 0.0 and o["since_usd"] == 0.0 and o["since_day"] == "2026-12-22"
    assert o["credential"] is False                            # configured key missing → said
    assert out["total"]["today_usd"] == pytest.approx(rows["x"]["today_usd"] + 0.0468)
    assert out["total"]["since_day"] == "2026-12-22"


def test_a_call_late_in_the_evening_utc_belongs_to_its_new_york_day():
    t = costs.sum_calls([call("2026-12-23T03:30:00+00:00", "gemini", 0.5)])   # 10:30 PM ET, Dec 22
    assert t["gemini"]["first_day"] == date(2026, 12, 22)
    assert costs.et_day("2026-12-29T15:00:00Z") == DAY
    assert costs.et_day("nonsense") is None and costs.et_day(datetime(2026, 12, 29)) is None


def test_bad_cost_values_never_poison_a_total():
    t = costs.sum_calls([call("2026-12-29T15:00:00+00:00", "gemini", None),
                         call("2026-12-29T15:00:01+00:00", "gemini", "abc"),
                         call("2026-12-29T15:00:02+00:00", "gemini", float("nan")),
                         call("2026-12-29T15:00:03+00:00", "gemini", -5),
                         call("2026-12-29T15:00:04+00:00", "", 0.25, "x")])
    assert t["gemini"] == {"usd": 0.0, "calls": 4, "searches": 0, "first_day": DAY}
    assert t["unknown"]["usd"] == 0.25


def test_an_unread_figure_is_none_never_zero():
    out, rows = build(x_days=None)
    assert rows["x"]["today_usd"] is None and rows["x"]["since_usd"] is None
    assert out["total"]["today_usd"] is None and out["total"]["since_usd"] is None
    out, rows = build(calls_before=None)                       # the older calls could not be read
    assert rows["gemini"]["today_usd"] is None and rows["gemini"]["since_usd"] is None
    assert rows["x"]["today_usd"] is not None and out["total"]["since_usd"] is None
    out, rows = build(calls_today=None)
    assert rows["openrouter"]["since_usd"] is None


def test_free_sources_show_zero_their_pace_and_whether_a_key_is_needed():
    out, rows = build()
    assert rows["edgar"]["today_usd"] == 0.0 and rows["edgar"]["paid"] is False
    assert rows["edgar"]["pace"] == [{"label": "each feed", "seconds": 60.0, "setting": None}]
    assert rows["edgar"]["credential"] is None                 # needs none
    assert [p["setting"] for p in rows["tape"]["pace"]] == ["tape_poll_s", "tape_slow_poll_s",
                                                           "tape_quiet_poll_s"]
    assert rows["tape"]["pace"][0]["seconds"] == DEFAULTS.tape_poll_s
    assert rows["options_flow"]["pace"][0] == {"label": "each round", "seconds": DEFAULTS.flow_poll_s,
                                               "setting": "flow_poll_s"}
    assert rows["repos"]["pace"][0]["seconds"] == float(DEFAULTS.repos.check_s)
    assert rows["repos"]["state"] == "on"
    assert rows["benzinga"]["credential"] is True and rows["tape"]["credential"] is True
    assert set(rows) == {s.key for s in costs.SOURCES}


def test_a_provider_we_have_no_row_for_still_shows_its_spend():
    out, rows = build(calls_today=costs.sum_calls([call("2026-12-29T15:00:00+00:00", "newvendor", 0.4)]))
    assert rows["newvendor"]["today_usd"] == 0.4 and rows["newvendor"]["paid"] is True
    assert out["total"]["today_usd"] == pytest.approx(rows["x"]["today_usd"] + 0.4)


def test_no_secret_value_is_in_the_view():
    out, _ = build()
    text = repr(out)
    assert "'credential': True" in text
    for attr in ("x_api_key", "x_api_secret", "gemini_api_key"):
        assert attr not in text
    assert "token" not in text.replace("(a token only raises the hourly limit)", "")


# ── the two reads ───────────────────────────────────────────────────────────
class Client:
    def __init__(self, rows, fail_at=None):
        self.rows, self.fail_at, self.calls = rows, fail_at, []

    async def select_many(self, table, select="*", filters=None, order=None, limit=None, offset=None):
        self.calls.append((table, dict(filters or {}), order, limit, offset))
        if self.fail_at is not None and len(self.calls) > self.fail_at:
            return None
        return self.rows[offset or 0:(offset or 0) + (limit or len(self.rows))]


async def test_llm_cost_rows_pages_to_the_end_and_bounds_the_time(monkeypatch):
    from app.path_a.listen import store as store_mod
    monkeypatch.setattr(store_mod, "COST_PAGE", 2)
    c = Client([{"ts": i} for i in range(5)])
    since = datetime(2026, 12, 29, 5, 0, tzinfo=timezone.utc)
    rows = await ListenStore(c).llm_cost_rows(since, None)
    assert [r["ts"] for r in rows] == [0, 1, 2, 3, 4]
    assert [call[4] for call in c.calls] == [0, 2, 4]
    assert c.calls[0][:3] == ("pa_llm_calls", {"ts": "gte.2026-12-29T05:00:00Z"}, "ts.asc,id.asc")
    c = Client([])
    await ListenStore(c).llm_cost_rows(None, since)
    assert c.calls[0][1] == {"ts": "lt.2026-12-29T05:00:00Z"}
    c = Client([])
    await ListenStore(c).llm_cost_rows(since, since)
    assert c.calls[0][1] == {"and": "(ts.gte.2026-12-29T05:00:00Z,ts.lt.2026-12-29T05:00:00Z)"}


async def test_a_failed_or_endless_read_is_none_not_a_part_total(monkeypatch):
    from app.path_a.listen import store as store_mod
    monkeypatch.setattr(store_mod, "COST_PAGE", 2)
    assert await ListenStore(Client([{"ts": i} for i in range(5)], fail_at=1)).llm_cost_rows(None, None) is None
    monkeypatch.setattr(store_mod, "COST_MAX_PAGES", 2)
    assert await ListenStore(Client([{"ts": i} for i in range(9)])).llm_cost_rows(None, None) is None
    assert await ListenStore(Client([{"day": "2026-12-22"}] * 3, fail_at=1)).x_usage_days() is None
    assert len(await ListenStore(Client([{"day": "2026-12-22"}] * 3)).x_usage_days()) == 3


# ── the service ─────────────────────────────────────────────────────────────
class CostStore(ts.FakeStore):
    def __init__(self):
        super().__init__()
        self.reads: list[tuple] = []
        self.before = [call("2026-12-21T15:00:00+00:00", "gemini", 2.0)]
        self.today = [call("2026-12-22T15:00:00+00:00", "gemini", 0.5)]
        self.x = [{"day": "2026-12-21", "posts": 10, "lookups": 0}]

    async def llm_cost_rows(self, since, until):
        self.reads.append((since, until))
        return self.before if since is None else self.today

    async def x_usage_days(self):
        return self.x


async def test_service_totals_the_past_once_a_day_and_today_every_time():
    store = CostStore()
    svc, _state, _ = ts.make(store=store)
    out = await svc.costs(KEYS)
    rows = {r["key"]: r for r in out["sources"]}
    assert out["day"] == "2026-12-22"
    assert rows["gemini"]["today_usd"] == 0.5 and rows["gemini"]["since_usd"] == 2.5
    assert rows["x"]["since_usd"] == pytest.approx(0.05) and rows["x"]["today_usd"] == 0.0
    start = datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc)          # midnight in New York
    assert store.reads == [(None, start), (start, None)]
    store.today = store.today + [call("2026-12-22T15:30:00+00:00", "gemini", 0.25)]
    out = await svc.costs(KEYS)
    assert {r["key"]: r for r in out["sources"]}["gemini"]["since_usd"] == 2.75
    assert store.reads[2:] == [(start, None)]                          # the past was not read again


async def test_service_retries_a_failed_read_of_the_past():
    store = CostStore()
    svc, _state, _ = ts.make(store=store)
    good = store.before
    store.before = None
    out = await svc.costs(KEYS)
    assert {r["key"]: r for r in out["sources"]}["gemini"]["since_usd"] is None
    store.before = good
    out = await svc.costs(KEYS)
    assert {r["key"]: r for r in out["sources"]}["gemini"]["since_usd"] == 2.5


# ── the route ───────────────────────────────────────────────────────────────
def test_costs_route_is_admin_only(monkeypatch):
    monkeypatch.setattr(config, "_cached",
                        Settings(auth_enabled=True, admin_api_token="tok", simmer_admin_user_ids="owner-1"))

    class Svc:
        async def costs(self, app_settings):
            return {"day": "2026-12-29", "sources": [], "asked_with_settings": app_settings is not None}
    app = FastAPI()
    app.include_router(api.build_router(get_service=lambda r: Svc()))
    app.dependency_overrides[get_current_user] = lambda: {"id": "u-9", "auth": "supabase"}
    assert TestClient(app).get("/simmer/path-a/listen/costs").status_code == 403
    app.dependency_overrides[get_current_user] = lambda: {"id": "owner-1", "auth": "supabase"}
    r = TestClient(app).get("/simmer/path-a/listen/costs")
    assert r.status_code == 200 and r.json()["asked_with_settings"] is True
    monkeypatch.setattr(config, "_cached", None)
