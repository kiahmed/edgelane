"""Review 2026-12-29 of "auto-pick = the next available expiry".

When an auto row moves to another contract, two things must hold:
1. a contract that still carries an open alert keeps being read — for the exit check and
   the erosion chip only (no card, no new ready alert, no event);
2. the contract that is no row's pick any more does not stay `ready` in memory, so
   `/simmer/ready` never returns a replaced or an expired expiry.
"""
from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config, simmer_config, simmer_hours, supabase_admin
from app.config import Settings
from app import simmer_watcher as sw
from app.routes import simmer as sroute

from .conftest import FakeSimmerTradier, readiness_env


def d(n: int) -> str:
    return (date.today() + timedelta(days=n)).isoformat()


TODAY, YESTERDAY, FAR = d(0), d(-1), d(31)


# ── 1. open alerts keep their contract read ─────────────────────────────────
@pytest.fixture
def alerts_db(monkeypatch):
    """simmer_alerts as the follow pass reads it; collects the analyses it asks for."""
    box = {"rows": [], "filters": None, "calls": [], "fail": False, "raise_for": set()}

    async def select_many(table, select="*", filters=None, **kw):
        assert table == "simmer_alerts"
        box["filters"], box["select"] = dict(filters or {}), select
        return None if box["fail"] else list(box["rows"])

    async def analyze(provider, db, symbol, expiration=None, **kw):
        box["calls"].append((symbol, expiration, kw.get("persist"), kw.get("keep_book")))
        if symbol in box["raise_for"]:
            raise sw.DataGap("no chain")
        return readiness_env(symbol=symbol, expiration=expiration, score=55.0)
    monkeypatch.setattr(supabase_admin, "select_many", select_many)
    monkeypatch.setattr(sw, "analyze_symbol", analyze)
    monkeypatch.setattr(simmer_hours, "status", lambda now=None: (True, "open"))
    monkeypatch.setattr(sw, "_db_configured", lambda: True)
    return box


async def test_only_a_live_unpicked_contract_with_an_open_alert_is_followed(alerts_db):
    alerts_db["rows"] = [
        {"symbol": "NVDA", "expiration": FAR, "path": None},          # the old pick: followed
        {"symbol": "NVDA", "expiration": FAR, "path": None},          # a second user's alert: once
        {"symbol": "NVDA", "expiration": TODAY, "path": None},        # read in this pass already
        {"symbol": "MSFT", "expiration": FAR, "path": None},          # a pinned pair: the pass owns it
        {"symbol": "TSLA", "expiration": FAR, "path": None},          # not a symbol the sweep reads
        {"symbol": "AMD", "expiration": FAR, "path": "overnight"},    # the overnight engine's own
        {"symbol": "AMD", "expiration": YESTERDAY, "path": None},     # expired: nothing to manage
    ]
    pairs = [("NVDA", None), ("MSFT", FAR), ("AMD", None)]
    results = {f"NVDA|{TODAY}": readiness_env(symbol="NVDA", expiration=TODAY)}
    out = await sw._follow_open_alerts("prov", None, pairs, results, {"r": 1}, {}, [])
    assert alerts_db["calls"] == [("NVDA", FAR, False, True)]        # not stored; its book is kept
    assert list(out) == [f"NVDA|{FAR}"]
    assert f"NVDA|{FAR}" not in sw.state.latest_by_key               # never a card, never "ready"
    f = alerts_db["filters"]
    assert f["state"] == "in.(ready,exit)" and f["replaced_at"] == "is.null"
    assert f["expiration"] == f"gte.{TODAY}"


async def test_a_failed_follow_read_or_a_failed_contract_never_stops_the_pass(alerts_db):
    alerts_db["rows"] = [{"symbol": "NVDA", "expiration": FAR, "path": None},
                         {"symbol": "AMD", "expiration": FAR, "path": None}]
    alerts_db["raise_for"] = {"AMD"}
    out = await sw._follow_open_alerts("prov", None, [("NVDA", None), ("AMD", None)], {}, {}, {}, [])
    assert list(out) == [f"NVDA|{FAR}"]                              # AMD is tried again next sweep
    alerts_db["fail"] = True
    assert await sw._follow_open_alerts("prov", None, [("NVDA", None)], {}, {}, {}, []) == {}
    assert await sw._follow_open_alerts("prov", None, [], {}, {}, {}, []) == {}


async def test_following_stops_at_the_close_and_is_capped(alerts_db, monkeypatch):
    monkeypatch.setattr(sw, "FOLLOW_MAX", 2)
    alerts_db["rows"] = [{"symbol": s, "expiration": d(n), "path": None}
                         for s, n in (("AMD", 19), ("NVDA", 5), ("NVDA", 12))]
    out = await sw._follow_open_alerts("prov", None, [("NVDA", None), ("AMD", None)], {}, {}, {}, [])
    assert list(out) == [f"NVDA|{d(5)}", f"NVDA|{d(12)}"]            # nearest expiry first
    monkeypatch.setattr(simmer_hours, "status", lambda now=None: (False, "closed"))
    assert await sw._follow_open_alerts("prov", None, [("NVDA", None)], {}, {}, {}, []) == {}


async def test_a_followed_contract_gets_its_exit_and_erosion_but_no_ready_alert_and_no_event(monkeypatch):
    seen = {"exit": [], "ready": [], "erosion": [], "events": []}

    async def exit_alert(env, band):
        seen["exit"].append(sw._key(env["symbol"], env["expiration"]))
        return 0

    async def fire_ready(key, env, regime, threshold, db_down=False):
        seen["ready"].append(key)
        return True

    async def erosion(results):
        seen["erosion"].append(set(results))

    async def nothing():
        return None
    monkeypatch.setattr(sw, "fanout_exit_alert", exit_alert)
    monkeypatch.setattr(sw, "_fire_ready", fire_ready)
    monkeypatch.setattr(sw, "update_erosion_chips", erosion)
    monkeypatch.setattr(sw, "_finish_marking", nothing)
    monkeypatch.setattr(sw, "event_transitions", lambda key, *a: seen["events"].append(key) or [])
    new, old = f"NVDA|{TODAY}", f"NVDA|{FAR}"
    await sw.process_alerts({new: readiness_env(expiration=TODAY)}, {}, None,
                            followed={old: readiness_env(expiration=FAR, score=40.0)})
    assert seen["exit"] == [new, old]                    # the old contract's exit is checked
    assert seen["ready"] == [new] and seen["events"] == [new]
    assert seen["erosion"] == [{old, new}]               # one call, both: it forgets what it did not see


async def test_the_exit_really_fires_for_the_old_contract_after_the_pick_moved(monkeypatch):
    """End to end through the real exit code: one user holds a READY alert on the old
    contract; the pick has moved; the old contract drops below the band → its exit."""
    inserts, replaced = [], []

    async def select_many(table, select="*", filters=None, **kw):
        if table == "simmer_watchlist":
            return [{"user_id": "u1", "symbol": "NVDA", "overrides": {}}]
        f = filters or {}
        if f.get("state") == "in.(ready,exit)" and "symbol" not in f:      # the follow read
            return [{"symbol": "NVDA", "expiration": FAR, "path": None}]
        if f.get("state") == "eq.ready" and f.get("expiration") == f"eq.{FAR}":
            return [{"id": "r1", "user_id": "u1", "structure": "bull_put"}]
        return []

    async def update_rows(table, filters, values):
        replaced.append(filters.get("id"))
        return True

    async def insert_unique(table, row):
        inserts.append(row)
        return True

    async def owner_check(rows):
        return lambda r: False

    async def analyze(provider, db, symbol, expiration=None, **kw):
        return readiness_env(symbol=symbol, expiration=expiration, score=40.0)   # lost ready

    async def no_ready(key, env, regime, threshold, db_down=False):
        return True

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(supabase_admin, "select_many", select_many)
    monkeypatch.setattr(supabase_admin, "update_rows", update_rows)
    monkeypatch.setattr(supabase_admin, "insert_unique", insert_unique)
    monkeypatch.setattr(sw.overnight, "owner_check", owner_check)
    monkeypatch.setattr(sw, "analyze_symbol", analyze)
    monkeypatch.setattr(sw, "_fire_ready", no_ready)
    monkeypatch.setattr(sw, "update_erosion_chips", nothing)
    monkeypatch.setattr(sw, "_finish_marking", nothing)
    monkeypatch.setattr(sw, "_db_configured", lambda: True)
    monkeypatch.setattr(simmer_hours, "status", lambda now=None: (True, "open"))
    results = {f"NVDA|{TODAY}": readiness_env(expiration=TODAY, score=80.0)}
    followed = await sw._follow_open_alerts("prov", None, [("NVDA", None)], results, {}, {}, [])
    await sw.process_alerts(results, {}, None, followed=followed)
    assert [(r["state"], r["expiration"], r.get("replaces")) for r in inserts] == [("exit", FAR, "r1")]
    assert replaced == ["in.(r1)"]


# ── 2. the replaced / expired contract does not linger ──────────────────────
@pytest.fixture
def one_sweep(monkeypatch):
    """A live sweep over given pairs with a fake analysis; alerts are recorded, not sent."""
    box = {"pairs": [("NVDA", None)], "pick": {"NVDA": TODAY}, "fail": set(), "alerts": [],
           "during": None}

    async def pairs():
        return list(box["pairs"])

    async def analyze(p, db, sym, exp=None, **k):
        if sym in box["fail"] or (sym, exp) in box["fail"]:
            raise RuntimeError("provider down")
        if box["during"]:
            box["during"]()
        return {**readiness_env(symbol=sym, expiration=exp or box["pick"][sym], score=80.0),
                "computed_at": sw._utc_iso()}

    async def nothing(*a, **k):
        return {}

    async def alert(results, *a, **k):
        box["alerts"].append((set(results), set(k.get("followed") or {})))

    async def no_rq():
        return set()

    async def no_follow(*a, **k):
        return {}
    monkeypatch.setattr(sw, "watchlist_union", pairs)
    monkeypatch.setattr(sw, "analyze_symbol", analyze)
    for name in ("roll_expired_watchlist", "compute_regime", "load_research", "_writeback_flow",
                 "record_iv_history"):
        monkeypatch.setattr(sw, name, nothing)
    monkeypatch.setattr(sw, "process_alerts", alert)
    monkeypatch.setattr(sw, "_follow_open_alerts", no_follow)
    monkeypatch.setattr(sw.supabase_admin, "rq_symbols_active", no_rq)
    monkeypatch.setattr(sw.state, "market_open", True)
    monkeypatch.setattr(simmer_hours, "status", lambda now=None: (True, "open"))
    monkeypatch.setattr(simmer_config, "sweep_enabled", lambda: True)
    monkeypatch.setattr(sw.state, "latest_by_key", {})
    monkeypatch.setattr(sw.state, "alert_states", {})
    monkeypatch.setattr(sw.state, "auto_key", {})
    return box


def old(symbol, exp, **kw):
    return {**readiness_env(symbol=symbol, expiration=exp, score=80.0),
            "computed_at": "2026-12-01T15:00:00Z", **kw}


def ready_list(monkeypatch):
    monkeypatch.setattr(config, "_cached", Settings(simmer_api_token="smr-secret-token"))
    app = FastAPI()
    app.include_router(sroute.router)
    r = TestClient(app).get("/simmer/ready", headers={"Authorization": "Bearer smr-secret-token"})
    monkeypatch.setattr(config, "_cached", None)
    assert r.status_code == 200
    return [(x["symbol"], x["expiration"]) for x in r.json()["ready"]]


async def test_after_the_pick_moves_only_the_new_contract_is_ready(one_sweep, monkeypatch):
    sw.state.latest_by_key.update({f"NVDA|{YESTERDAY}": old("NVDA", YESTERDAY),
                                   f"NVDA|{FAR}": old("NVDA", FAR)})
    sw.state.alert_states.update({f"NVDA|{FAR}": {"state": "fired"}})
    await sw.sweep(FakeSimmerTradier(), None)
    assert set(sw.state.latest_by_key) == {f"NVDA|{TODAY}"}
    assert f"NVDA|{FAR}" not in sw.state.alert_states
    assert ready_list(monkeypatch) == [("NVDA", TODAY)]


async def test_ready_never_returns_an_expired_contract_even_before_a_sweep(monkeypatch):
    """After a restart the stored readings are loaded before any sweep has run."""
    monkeypatch.setattr(sw.state, "latest_by_key", {f"NVDA|{YESTERDAY}": old("NVDA", YESTERDAY),
                                                    f"NVDA|{TODAY}": old("NVDA", TODAY)})
    assert ready_list(monkeypatch) == [("NVDA", TODAY)]


async def test_a_pair_that_merely_failed_keeps_its_last_reading(one_sweep):
    one_sweep["pairs"] = [("NVDA", None), ("MSFT", FAR), ("AMD", None)]
    one_sweep["fail"] = {"NVDA", "MSFT", "AMD"}
    sw.state.latest_by_key.update({
        f"NVDA|{d(3)}": old("NVDA", d(3), computed_at="2026-12-28T15:00:00Z"),   # the auto row's last
        f"NVDA|{FAR}": old("NVDA", FAR, computed_at="2026-12-20T15:00:00Z"),     # a replaced contract
        f"MSFT|{FAR}": old("MSFT", FAR),                                         # the pinned pair
        f"AMD|{YESTERDAY}": old("AMD", YESTERDAY),                               # only an expired one
        f"TSLA|{FAR}": old("TSLA", FAR),                                         # nobody watches it
    })
    await sw.sweep(FakeSimmerTradier(), None)
    assert set(sw.state.latest_by_key) == {f"NVDA|{d(3)}", f"MSFT|{FAR}"}
    assert set(sw.state.last_error_by_symbol) == {"NVDA", "MSFT", "AMD"}


@pytest.mark.parametrize("failing", ["auto only", "both"])
async def test_an_auto_row_keeps_its_card_and_alert_state_when_the_symbol_is_also_pinned(one_sweep, failing):
    """Review 2026-12-29: a good read of the PINNED pair must not count as the auto
    row's reading — its key and its hysteresis state would go, and `ready` fire twice."""
    auto, pin = f"NVDA|{TODAY}", f"NVDA|{FAR}"
    one_sweep["pairs"] = [("NVDA", None), ("NVDA", FAR)]
    await sw.sweep(FakeSimmerTradier(), None)
    assert set(sw.state.latest_by_key) == {auto, pin} and sw.state.auto_key == {"NVDA": auto}
    sw.state.alert_states.update({auto: {"state": "fired"}, pin: {"state": "fired"}})
    one_sweep["fail"] = {("NVDA", None)} if failing == "auto only" else {"NVDA"}
    await sw.sweep(FakeSimmerTradier(), None)
    assert set(sw.state.latest_by_key) == {auto, pin}
    assert sw.state.alert_states == {auto: {"state": "fired"}, pin: {"state": "fired"}}
    one_sweep["fail"] = set()
    await sw.sweep(FakeSimmerTradier(), None)
    assert sw.state.alert_states[auto] == {"state": "fired"}          # never went cold: no second fire


async def test_after_a_restart_a_failed_auto_row_keeps_its_own_newest_key_not_the_pins(one_sweep):
    auto, pin = f"NVDA|{d(3)}", f"NVDA|{FAR}"
    one_sweep["pairs"] = [("NVDA", None), ("NVDA", FAR)]
    one_sweep["fail"] = {"NVDA"}
    sw.state.latest_by_key.update({
        auto: old("NVDA", d(3), computed_at="2026-12-20T15:00:00Z"),
        pin: old("NVDA", FAR, computed_at="2026-12-28T15:00:00Z"),            # newer, but a pin's
        f"NVDA|{d(10)}": old("NVDA", d(10), computed_at="2026-12-10T15:00:00Z"),   # an older contract
    })
    await sw.sweep(FakeSimmerTradier(), None)
    assert set(sw.state.latest_by_key) == {auto, pin}


async def test_an_auto_row_that_is_gone_is_forgotten(one_sweep):
    await sw.sweep(FakeSimmerTradier(), None)
    assert sw.state.auto_key == {"NVDA": f"NVDA|{TODAY}"}
    one_sweep["pairs"] = [("NVDA", FAR)]                               # now only pinned
    await sw.sweep(FakeSimmerTradier(), None)
    assert sw.state.auto_key == {} and set(sw.state.latest_by_key) == {f"NVDA|{FAR}"}


async def test_a_reading_made_while_the_sweep_runs_is_not_pruned(one_sweep):
    """A row added mid-pass is read by `first_reading`; this pass does not know the pair."""
    def add():
        sw.state.latest_by_key.setdefault(
            f"NVDA|{d(7)}", {**readiness_env(expiration=d(7)), "computed_at": sw._utc_iso()})
    one_sweep["during"] = add
    await sw.sweep(FakeSimmerTradier(), None)
    assert set(sw.state.latest_by_key) == {f"NVDA|{TODAY}", f"NVDA|{d(7)}"}


async def test_closed_market_keeps_the_card_each_row_shows(one_sweep, monkeypatch):
    monkeypatch.setattr(sw.state, "market_open", False)
    one_sweep["pairs"] = [("NVDA", None), ("MSFT", YESTERDAY)]
    recent = sw._utc_iso()
    sw.state.latest_by_key.update({
        f"NVDA|{YESTERDAY}": old("NVDA", YESTERDAY, computed_at=recent),     # Friday's card on Saturday
        f"NVDA|{FAR}": old("NVDA", FAR, computed_at="2026-12-01T15:00:00Z"), # the replaced contract
        f"MSFT|{YESTERDAY}": old("MSFT", YESTERDAY, computed_at=recent),     # an expired pin: until the open
    })
    await sw.sweep(FakeSimmerTradier(), None)
    assert set(sw.state.latest_by_key) == {f"NVDA|{YESTERDAY}", f"MSFT|{YESTERDAY}"}
    assert ready_list(monkeypatch) == []                                    # shown, never published


async def test_the_sweep_hands_followed_contracts_to_the_alert_pass_only_when_live(one_sweep, monkeypatch):
    async def follow(provider, db, pairs, results, *a):
        return {f"NVDA|{FAR}": readiness_env(expiration=FAR)}
    monkeypatch.setattr(sw, "_follow_open_alerts", follow)
    await sw.sweep(FakeSimmerTradier(), None)
    assert one_sweep["alerts"] == [({f"NVDA|{TODAY}"}, {f"NVDA|{FAR}"})]
    assert f"NVDA|{FAR}" not in sw.state.latest_by_key


# ── first reading: the review's LOWs ────────────────────────────────────────
@pytest.fixture
def reading(monkeypatch):
    monkeypatch.setattr(sw.state, "market_open", True)
    monkeypatch.setattr(sw.state, "provider", FakeSimmerTradier())
    monkeypatch.setattr(sw.state, "latest_by_key", {})
    monkeypatch.setattr(sw.state, "last_error_by_symbol", {})
    monkeypatch.setattr(sw.state, "auto_key", {})
    monkeypatch.setattr(sw.state, "regime", {"regime": "calm"})
    monkeypatch.setattr(sw, "OPENING_READ", (0, 0))
    monkeypatch.setattr(simmer_hours, "status", lambda now=None: (True, "open"))
    monkeypatch.setattr(simmer_config, "setup_loaded", lambda: True)
    monkeypatch.setattr(simmer_config, "sweep_enabled", lambda: True)

    async def union():
        return [("NVDA", None)]
    monkeypatch.setattr(sw, "watchlist_union", union)


async def test_a_first_reading_that_times_out_shows_on_the_row(reading, monkeypatch):
    monkeypatch.setattr(sw, "FIRST_READING_MAX_S", 0.05)

    async def slow(*a, **k):
        await asyncio.sleep(5)
    monkeypatch.setattr(sw, "analyze_symbol", slow)
    task = sw.start_first_reading(None, "NVDA", None)
    with pytest.raises(asyncio.TimeoutError):
        await task
    assert sw.state.last_error_by_symbol["NVDA"].startswith("TimeoutError: the first reading took longer")


async def test_an_auto_row_is_read_when_only_another_contract_of_it_is_stored(reading, monkeypatch):
    """A pin just cleared back to auto: the old pin's card is not the auto row's reading."""
    from .conftest import EXP
    calls = []

    async def analyze(provider, db, symbol, expiration=None, **kw):
        calls.append(expiration)
        return readiness_env(symbol=symbol, expiration=EXP)
    monkeypatch.setattr(sw, "analyze_symbol", analyze)
    monkeypatch.setattr(sw, "choose_expiration", lambda exps, req, gates=None: EXP)
    assert d(75) != EXP
    sw.state.latest_by_key[f"NVDA|{d(75)}"] = old("NVDA", d(75))             # the old pin
    assert (await sw.first_reading(None, "NVDA", None))["expiration"] == EXP
    assert calls == [None]
    assert await sw.first_reading(None, "NVDA", None) is None and calls == [None]   # its pick is read now


@pytest.mark.parametrize("change,want", [(None, "now"), ("flag", "closed"), ("hours", "closed"),
                                         ("provider", "closed"), ("opening", "opening"),
                                         ("setup", "setup"), ("paused", "paused")])
def test_read_state_says_whether_a_pair_is_being_read_and_why_not(reading, monkeypatch, change, want):
    if change == "flag":
        monkeypatch.setattr(sw.state, "market_open", False)
    elif change == "hours":
        monkeypatch.setattr(simmer_hours, "status", lambda now=None: (False, "closed"))
    elif change == "provider":
        monkeypatch.setattr(sw.state, "provider", None)
    elif change == "opening":
        monkeypatch.setattr(sw, "OPENING_READ", (24, 0))
    elif change == "setup":
        monkeypatch.setattr(simmer_config, "setup_loaded", lambda: False)
    elif change == "paused":
        monkeypatch.setattr(simmer_config, "sweep_enabled", lambda: False)
    assert sw.read_state() == want


def test_status_tells_the_page_what_the_row_label_needs(reading, monkeypatch):
    monkeypatch.setattr(config, "_cached", Settings(auth_enabled=False))
    monkeypatch.setattr(sw, "OPENING_READ", (9, 33))
    app = FastAPI()
    app.include_router(sroute.router)
    app.state.tradier = FakeSimmerTradier()
    body = TestClient(app).get("/simmer/status").json()
    monkeypatch.setattr(config, "_cached", None)
    assert body["opening_read"] == "09:33"
    assert body["readiness_reads"] in ("now", "opening")       # depends on the wall clock
