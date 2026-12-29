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
    assert rows["edgar"]["pace"] == [{"label": "each feed", "seconds": 60.0, "setting": "edgar_poll_s",
                                      "min": 30, "max": 1800, "default": None}]
    assert rows["edgar"]["credential"] is None                 # needs none
    assert [p["setting"] for p in rows["tape"]["pace"]] == ["tape_poll_s", "tape_slow_poll_s",
                                                           "tape_quiet_poll_s"]
    assert rows["tape"]["pace"][0]["seconds"] == DEFAULTS.tape_poll_s
    assert rows["options_flow"]["pace"][0] == {"label": "each round", "seconds": DEFAULTS.flow_poll_s,
                                               "setting": "flow_poll_s", "min": 60, "max": 1800,
                                               "default": None}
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
        return self.before if until is not None else self.today      # "before today" has an end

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


# ── daily totals, kept for good (migration 0065) ────────────────────────────
D21, D22, D23 = date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23)


def test_calls_are_totalled_per_new_york_day_and_provider():
    days = costs.by_day([call("2026-12-22T03:30:00+00:00", "Gemini", 0.5, 2),     # Dec 21, 10:30 PM ET
                         call("2026-12-22T15:00:00+00:00", "gemini", 0.25),
                         call("2026-12-22T16:00:00+00:00", "openrouter", 0.0),
                         call("not a time", "gemini", 9.0),
                         call("2026-12-22T17:00:00+00:00", "gemini", "junk", "junk")])
    assert days == {(D21, "gemini"): {"usd": 0.5, "calls": 1, "searches": 2},
                    (D22, "gemini"): {"usd": 0.25, "calls": 2, "searches": 0},
                    (D22, "openrouter"): {"usd": 0.0, "calls": 1, "searches": 0}}


def test_a_kept_day_never_goes_down_and_today_is_never_kept():
    stored = [{"day": "2026-09-20", "source": "gemini", "usd": "3.5", "calls": 40, "searches": 6},
              {"day": "2026-12-21", "source": "gemini", "usd": 1.0, "calls": 10, "searches": 0},
              {"day": "2026-12-23", "source": "gemini", "usd": 9.0, "calls": 1, "searches": 0},   # "today"
              {"day": "junk", "source": "gemini", "usd": 1.0, "calls": 1}]
    counted = {(D21, "gemini"): {"usd": 0.2, "calls": 2, "searches": 0},       # the clean-up cut it
               (D22, "gemini"): {"usd": 0.75, "calls": 3, "searches": 1},      # a new finished day
               (D22, "openrouter"): {"usd": 0.0, "calls": 4, "searches": 0},
               (D23, "gemini"): {"usd": 0.1, "calls": 1, "searches": 0}}       # still running
    days, save = costs.merge_days(stored, counted, before=D23)
    assert days[(D21, "gemini")]["usd"] == 1.0                                 # the stored, larger day
    assert days[(date(2026, 9, 20), "gemini")]["usd"] == 3.5                   # older than any call on file
    assert (D23, "gemini") not in days
    assert save == [{"day": "2026-12-22", "source": "gemini", "usd": 0.75, "calls": 3, "searches": 1},
                    {"day": "2026-12-22", "source": "openrouter", "usd": 0.0, "calls": 4, "searches": 0}]
    totals = costs.sum_days(days)
    assert totals["gemini"] == {"usd": 5.25, "calls": 53, "searches": 7, "first_day": date(2026, 9, 20)}
    assert totals["openrouter"]["first_day"] == D22
    again, save = costs.merge_days(stored + save, counted, before=D23)
    assert save == [] and again == days                                        # written once


class KeptStore(CostStore):
    """A store that has the kept table."""
    def __init__(self):
        super().__init__()
        self.kept: list[dict] = [{"day": "2026-09-20", "source": "gemini", "usd": 3.5, "calls": 40,
                                  "searches": 6}]
        self.kept_ok = self.save_ok = True
        self.saves: list[list[dict]] = []

    async def cost_days(self):
        return list(self.kept) if self.kept_ok else None

    async def save_cost_days(self, rows):
        self.saves.append(list(rows))
        if self.save_ok:
            self.kept += rows
        return self.save_ok


async def test_service_keeps_finished_days_and_counts_the_ones_older_than_any_call():
    store = KeptStore()
    svc, _state, _ = ts.make(store=store)
    out = await svc.costs(KEYS)
    row = {r["key"]: r for r in out["sources"]}["gemini"]
    assert row["since_usd"] == 6.0 and row["since_day"] == "2026-09-20"       # 3.5 kept + 2.0 + 0.5 today
    assert out["kept_for_good"] is True
    assert store.saves == [[{"day": "2026-12-21", "source": "gemini", "usd": 2.0, "calls": 1,
                             "searches": 0}]]
    await svc.costs(KEYS)
    assert len(store.saves) == 1                                               # once a day
    # only the calls from the newest kept day on were read — never everything on file
    start = datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc)
    assert store.reads[0] == (datetime(2026, 9, 20, 4, 0, tzinfo=timezone.utc), start)


async def test_with_nothing_kept_yet_every_call_on_file_is_read_once():
    store = KeptStore()
    store.kept = []
    svc, _state, _ = ts.make(store=store)
    await svc.costs(KEYS)
    assert store.reads[0] == (None, datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc))
    assert costs.last_day([{"day": "2026-12-22"}, {"day": "junk"}, {"day": "2026-12-20"}],
                          before=date(2026, 12, 22)) == date(2026, 12, 20)


@pytest.mark.parametrize("broken", ["kept read", "save"])
async def test_a_failed_kept_read_is_not_read_and_a_failed_save_is_tried_again(broken):
    store = KeptStore()
    svc, _state, _ = ts.make(store=store)
    if broken == "kept read":
        store.kept_ok = False
        out = await svc.costs(KEYS)
        assert {r["key"]: r for r in out["sources"]}["gemini"]["since_usd"] is None   # never a part total
    else:
        store.save_ok = False
        out = await svc.costs(KEYS)
        assert {r["key"]: r for r in out["sources"]}["gemini"]["since_usd"] == 6.0    # read fine; not saved
        assert svc._cost_before is None
    store.kept_ok = store.save_ok = True
    out = await svc.costs(KEYS)
    assert {r["key"]: r for r in out["sources"]}["gemini"]["since_usd"] == 6.0
    assert store.kept[-1]["day"] == "2026-12-21" and svc._cost_before is not None


async def test_the_clean_up_waits_until_the_finished_days_are_kept():
    """The 90-day clean-up removes the calls a day's total is counted from."""
    store = KeptStore()
    rolled = []

    async def roll_off():
        rolled.append(len(store.kept))
        return 3
    store.roll_off = roll_off
    svc, _state, _ = ts.make(store=store)
    store.save_ok = False
    await svc._roll_off_history(date(2026, 12, 22))
    assert rolled == [] and svc.last_roll_off == {"day": "2026-12-22", "deleted": None, "ok": False}
    store.save_ok = True
    await svc._roll_off_history(date(2026, 12, 22))
    assert rolled == [2] and svc.last_roll_off["ok"] is True                   # kept first, then cleaned
    await svc._roll_off_history(date(2026, 12, 22))
    assert rolled == [2]                                                       # once a day


async def test_store_reads_and_writes_the_kept_days():
    class C(Client):
        def __init__(self, rows, ok=True):
            super().__init__(rows)
            self.ok, self.written = ok, []

        async def upsert_row(self, table, row, on_conflict):
            self.written.append((table, row, on_conflict))
            return self.ok
    c = C([{"day": "2026-12-21", "source": "gemini", "usd": 1, "calls": 1, "searches": 0}])
    st = ListenStore(c)
    assert len(await st.cost_days()) == 1 and c.calls[0][0] == "pa_cost_days"
    rows = [{"day": "2026-12-22", "source": "gemini", "usd": 0.5, "calls": 2, "searches": 0}]
    assert await st.save_cost_days(rows) is True
    assert c.written == [("pa_cost_days", rows[0], "day,source")]
    assert await ListenStore(C([], ok=False)).save_cost_days(rows) is False
    assert await st.save_cost_days([]) is True


# ── pace: how often a polled source is read ─────────────────────────────────
def test_the_pace_row_is_clamped_and_laid_over_the_settings():
    from app.path_a.listen import settings as sm
    got = sm.parse_pace({"tape_poll_s": 5, "wires_poll_s": 45, "flow_poll_s": "fast", "enabled": False,
                         "repos.check_s": 99999, "edgar_poll_s": True, "min_materiality": 0.1})
    assert got == {"tape_poll_s": 60.0, "wires_poll_s": 45.0, "repos.check_s": 21600.0}
    assert sm.parse_pace("not json") is None and sm.parse_pace([1]) is None
    assert sm.parse_pace({"tape_poll_s": 10 ** 400, "flow_poll_s": float("nan"),
                          "wires_poll_s": float("inf")}) == {"wires_poll_s": 1800.0}
    assert sm.parse_pace('{"flow_poll_s": 300}') == {"flow_poll_s": 300.0}
    s = sm.with_pace(DEFAULTS, {"tape_poll_s": 90.0, "repos.check_s": 600.0, "wires_poll_s": 45.0})
    assert s.tape_poll_s == 90.0 and s.repos.check_s == 600 and s.flow_poll_s == DEFAULTS.flow_poll_s
    assert s.min_materiality == DEFAULTS.min_materiality and s.enabled == DEFAULTS.enabled
    assert sm.with_pace(DEFAULTS, {}) is DEFAULTS
    assert set(sm.PACE_LISTENERS) <= set(sm.PACE_RANGES)


class PaceStore(CostStore):
    def __init__(self):
        super().__init__()
        self.pace: dict | None = {}
        self.pace_writes: list[tuple] = []

    async def pace_row(self):
        return None if self.pace is None else dict(self.pace)

    async def set_pace(self, setting, seconds):
        if self.pace is None:
            return None
        self.pace_writes.append((setting, seconds))
        self.pace = {k: v for k, v in self.pace.items() if k != setting}
        if seconds is not None:
            self.pace[setting] = float(seconds)
        return dict(self.pace)


async def test_a_changed_pace_applies_at_once_and_survives_a_settings_refresh():
    store = PaceStore()
    svc, _state, _ = ts.make(store=store)
    wires = SimpleNamespace(poll_s=60.0)
    svc.parts.listeners = {**(svc.parts.listeners or {}), "wires": wires}
    await svc.refresh_settings()
    base = svc.settings.tape_poll_s
    assert await svc.set_pace("tape_poll_s", 240) == {"tape_poll_s": 240.0}
    assert await svc.set_pace("wires_poll_s", 45) == {"tape_poll_s": 240.0, "wires_poll_s": 45.0}
    assert svc.settings.tape_poll_s == 240.0 and wires.poll_s == 45.0
    await svc.refresh_settings()                               # the settings row is read again
    assert svc.settings.tape_poll_s == 240.0 and wires.poll_s == 45.0
    out = await svc.costs(KEYS)
    rows = {r["key"]: r for r in out["sources"]}
    assert out["pace_set"] == ["tape_poll_s", "wires_poll_s"]
    assert rows["tape"]["pace"][0]["seconds"] == 240.0 and rows["tape"]["pace"][0]["default"] == base
    assert rows["wires"]["pace"][0] == {"label": "each feed", "seconds": 45.0, "setting": "wires_poll_s",
                                        "min": 30, "max": 1800, "default": 60.0}
    assert await svc.set_pace("wires_poll_s", None) == {"tape_poll_s": 240.0}       # back to the default
    assert wires.poll_s == 60.0
    assert await svc.set_pace("tape_poll_s", None) == {} and svc.settings.tape_poll_s == base


async def test_the_settings_are_never_seen_without_the_page_pace_during_a_refresh():
    """The pace row is read before the settings are swapped (review 2026-12-29)."""
    store = PaceStore()
    svc, _state, _ = ts.make(store=store)
    await svc.refresh_settings()
    await svc.set_pace("tape_poll_s", 600)
    seen = []
    read = store.pace_row

    async def watching():
        seen.append(svc.settings.tape_poll_s)          # a listener starting a cycle now
        return await read()
    store.pace_row = watching
    await svc.refresh_settings()
    assert seen == [600.0] and svc.settings.tape_poll_s == 600.0


async def test_an_unreadable_pace_row_keeps_the_last_good_one_and_is_never_overwritten():
    store = PaceStore()
    svc, _state, _ = ts.make(store=store)
    await svc.refresh_settings()
    await svc.set_pace("flow_poll_s", 600)
    store.pace = None                                          # the row cannot be read
    await svc.refresh_settings()
    assert svc.settings.flow_poll_s == 600.0                   # the last good value stays
    assert await svc.set_pace("flow_poll_s", 300) is None and svc.settings.flow_poll_s == 600.0


async def test_store_writes_only_its_own_pace_row():
    class C(Client):
        def __init__(self, rows, ok=True):
            super().__init__(rows)
            self.ok, self.written = ok, []

        async def upsert_row(self, table, row, on_conflict):
            self.written.append((table, row, on_conflict))
            return self.ok
    c = C([{"section": "path_a_listen_pace", "settings": {"tape_poll_s": 90, "junk": 1}}])
    st = ListenStore(c)
    assert await st.pace_row() == {"tape_poll_s": 90.0}
    assert c.calls[0][:2] == ("simmer_engine_settings", {"section": "eq.path_a_listen_pace"})
    assert await st.set_pace("wires_poll_s", 45) == {"tape_poll_s": 90.0, "wires_poll_s": 45.0}
    assert c.written == [("simmer_engine_settings",
                          {"section": "path_a_listen_pace",
                           "settings": {"tape_poll_s": 90.0, "wires_poll_s": 45.0}}, "section")]
    assert await st.set_pace("tape_poll_s", None) == {}
    assert await ListenStore(C([])).pace_row() == {}                              # no row yet
    assert await ListenStore(C([{"settings": "{{"}])).pace_row() is None          # malformed
    assert await ListenStore(C([{"settings": "{{"}])).set_pace("tape_poll_s", 90) is None
    assert await ListenStore(C([], ok=False)).set_pace("tape_poll_s", 90) is None


def test_pace_route_is_admin_only_and_refuses_what_is_out_of_range(monkeypatch):
    monkeypatch.setattr(config, "_cached",
                        Settings(auth_enabled=True, admin_api_token="tok", simmer_admin_user_ids="owner-1"))
    asked = []

    class Svc:
        saved = True

        async def set_pace(self, setting, seconds):
            asked.append((setting, seconds))
            return {setting: seconds} if self.saved else None
    svc = Svc()
    app = FastAPI()
    app.include_router(api.build_router(get_service=lambda r: svc))
    url = "/simmer/path-a/listen/pace"
    app.dependency_overrides[get_current_user] = lambda: {"id": "u-9", "auth": "supabase"}
    assert TestClient(app).post(url, json={"setting": "tape_poll_s", "seconds": 90}).status_code == 403
    app.dependency_overrides[get_current_user] = lambda: {"id": "owner-1", "auth": "supabase"}
    c = TestClient(app)
    assert c.post(url, json={"setting": "tape_poll_s", "seconds": 90}).json()["pace"] == {"tape_poll_s": 90}
    assert c.post(url, json={"setting": "tape_poll_s", "seconds": None}).status_code == 200
    for bad in ({"setting": "min_materiality", "seconds": 0.1}, {"setting": "enabled", "seconds": 1},
                {"setting": "tape_poll_s", "seconds": 5}, {"setting": "wires_poll_s", "seconds": 99999},
                {"setting": "tape_poll_s", "seconds": "soon"}):
        assert c.post(url, json=bad).status_code == 422, bad
    assert asked == [("tape_poll_s", 90), ("tape_poll_s", None)]                  # nothing else got through
    svc.saved = False
    assert c.post(url, json={"setting": "tape_poll_s", "seconds": 90}).status_code == 503
    monkeypatch.setattr(config, "_cached", None)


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
