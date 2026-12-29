"""Owner, 2026-12-29: the auto-pick is the NEXT AVAILABLE expiry, and a ticker added
(or re-pinned) in the session is read at once instead of sitting on "pending" until
the next sweep. The first reading is the on-demand analysis — it fills an empty slot
and writes nothing; the sweep stays the only writer and the only alerter."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config
from app.config import Settings
from app import simmer_config, simmer_hours
from app import simmer_watcher as sw
from app import supabase_admin
from app.routes import simmer as sroute

from .conftest import EXP, FakeSimmerTradier

UID = "11111111-2222-3333-4444-555555555555"


def _d(n: int) -> str:
    return (date.today() + timedelta(days=n)).isoformat()


# ── auto-pick: the next available expiry ────────────────────────────────────
def test_auto_pick_is_the_nearest_expiry_the_window_allows():
    listed = [_d(45), _d(3), _d(17), _d(31)]
    assert sw.choose_expiration(listed, None, {"dte_min": 0, "dte_max": 45}) == _d(3)
    # it used to be the one closest to 30 days
    assert sw.choose_expiration(listed, None, {"dte_min": 0, "dte_max": 45}) != _d(31)


def test_auto_pick_counts_todays_expiry_and_skips_passed_ones():
    listed = [_d(-7), _d(-1), _d(0), _d(7)]
    assert sw.choose_expiration(listed, None, {"dte_min": 0, "dte_max": 45}) == _d(0)
    assert sw.choose_expiration([_d(-7), _d(-1), _d(7)], None, {"dte_min": 0, "dte_max": 45}) == _d(7)


def test_auto_pick_respects_the_minimum_days_setting():
    listed = [_d(2), _d(9), _d(30)]
    assert sw.choose_expiration(listed, None, {"dte_min": 7, "dte_max": 45}) == _d(9)


def test_auto_pick_falls_back_to_the_nearest_when_the_window_allows_none():
    assert sw.choose_expiration([_d(60), _d(90)], None, {"dte_min": 0, "dte_max": 45}) == _d(60)
    assert sw.choose_expiration([_d(-9), _d(-2)], None, {"dte_min": 0, "dte_max": 45}) == _d(-2)


def test_a_pinned_expiry_is_still_taken_as_asked():
    listed = [_d(3), _d(17)]
    assert sw.choose_expiration(listed, _d(17), {"dte_min": 0, "dte_max": 45}) == _d(17)
    with pytest.raises(ValueError):
        sw.choose_expiration(listed, _d(18), {"dte_min": 0, "dte_max": 45})


# ── first reading ───────────────────────────────────────────────────────────
@pytest.fixture
def session(monkeypatch):
    """The market is open, the setup is loaded, NVDA (auto) is on the watchlist."""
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
    pairs = [("NVDA", None)]

    async def union():
        return list(pairs)
    monkeypatch.setattr(sw, "watchlist_union", union)
    calls: list[dict] = []

    async def analyze(provider, db, symbol, expiration=None, **kw):
        calls.append({"symbol": symbol, "expiration": expiration, **kw})
        return {"symbol": symbol, "expiration": expiration or EXP, "decision": "watch",
                "computed_at": "2026-12-29T15:00:00Z"}
    monkeypatch.setattr(sw, "analyze_symbol", analyze)
    return {"pairs": pairs, "calls": calls}


async def test_first_reading_fills_the_slot_and_writes_nothing(session):
    env = await sw.first_reading(None, "nvda", None)
    assert env["symbol"] == "NVDA"
    assert sw.state.latest_by_key == {f"NVDA|{EXP}": env}
    assert len(session["calls"]) == 1
    assert session["calls"][0]["persist"] is False          # the sweep stays the only writer
    assert session["calls"][0]["regime"] == {"regime": "calm"}


async def test_first_reading_is_skipped_when_a_reading_exists(session):
    sw.state.latest_by_key[f"NVDA|{EXP}"] = {"symbol": "NVDA", "decision": "ready"}
    assert await sw.first_reading(None, "NVDA", None) is None
    assert await sw.first_reading(None, "NVDA", EXP) is None
    assert session["calls"] == []


async def test_a_new_pin_of_a_ticker_already_read_gets_its_own_reading(session):
    other = _d(60)
    sw.state.latest_by_key[f"NVDA|{EXP}"] = {"symbol": "NVDA"}
    session["pairs"].append(("NVDA", other))
    env = await sw.first_reading(None, "NVDA", other)
    assert env["expiration"] == other and f"NVDA|{other}" in sw.state.latest_by_key


@pytest.mark.parametrize("change", ["closed", "hours", "before_open_read", "setup", "sweep_off",
                                    "no_provider", "not_the_sweeps"])
async def test_first_reading_reads_nothing_the_sweep_would_not(session, monkeypatch, change):
    if change == "closed":
        monkeypatch.setattr(sw.state, "market_open", False)
    elif change == "hours":
        monkeypatch.setattr(simmer_hours, "status", lambda now=None: (False, "closed"))
    elif change == "before_open_read":
        monkeypatch.setattr(sw, "OPENING_READ", (24, 0))
    elif change == "setup":
        monkeypatch.setattr(simmer_config, "setup_loaded", lambda: False)
    elif change == "sweep_off":
        monkeypatch.setattr(simmer_config, "sweep_enabled", lambda: False)
    elif change == "no_provider":
        monkeypatch.setattr(sw.state, "provider", None)
    else:                                    # e.g. owned by the overnight engine today
        session["pairs"].clear()
    assert await sw.first_reading(None, "NVDA", None) is None
    assert session["calls"] == [] and sw.state.latest_by_key == {}


async def test_a_reading_the_sweep_made_meanwhile_wins(session, monkeypatch):
    swept = {"symbol": "NVDA", "expiration": EXP, "decision": "ready", "from": "sweep"}

    async def slow(provider, db, symbol, expiration=None, **kw):
        sw.state.latest_by_key[f"NVDA|{EXP}"] = swept        # the sweep got there first
        return {"symbol": symbol, "expiration": EXP, "decision": "watch"}
    monkeypatch.setattr(sw, "analyze_symbol", slow)
    await sw.first_reading(None, "NVDA", None)
    assert sw.state.latest_by_key[f"NVDA|{EXP}"] is swept


async def test_a_failed_first_reading_shows_on_the_row_and_is_logged_not_raised(session, monkeypatch, caplog):
    async def boom(*a, **kw):
        raise RuntimeError("no chain")
    monkeypatch.setattr(sw, "analyze_symbol", boom)
    task = sw.start_first_reading(None, "NVDA", None)
    with pytest.raises(RuntimeError):
        await task
    await asyncio.sleep(0)
    assert sw.state.last_error_by_symbol == {"NVDA": "RuntimeError: no chain"}
    assert sw.state.latest_by_key == {}
    assert "first reading of NVDA| failed" in caplog.text
    assert sw._first_readings == {}


async def test_one_reading_at_a_time_per_pair_and_none_while_closed(session, monkeypatch):
    gate = asyncio.Event()

    async def held(provider, db, symbol, expiration=None, **kw):
        session["calls"].append(symbol)
        await gate.wait()
        return {"symbol": symbol, "expiration": EXP}
    monkeypatch.setattr(sw, "analyze_symbol", held)
    a = sw.start_first_reading(None, "NVDA", None)
    b = sw.start_first_reading(None, "nvda", None)
    assert a is b
    gate.set()
    await a
    assert session["calls"] == ["NVDA"]
    monkeypatch.setattr(sw.state, "market_open", False)
    assert sw.start_first_reading(None, "NVDA", None) is None


# ── the routes ──────────────────────────────────────────────────────────────
@pytest.fixture
def client(monkeypatch, session):
    monkeypatch.setattr(config, "_cached", Settings(auth_enabled=False))

    async def ok(*a, **kw):
        return True
    monkeypatch.setattr(supabase_admin, "upsert_row", ok)
    monkeypatch.setattr(supabase_admin, "update_rows", ok)
    app = FastAPI()
    app.include_router(sroute.router)
    app.state.tradier = FakeSimmerTradier()
    from app.auth import get_current_user
    app.dependency_overrides[get_current_user] = lambda: {"id": UID, "auth": "supabase"}
    yield TestClient(app, raise_server_exceptions=False)
    monkeypatch.setattr(config, "_cached", None)


def test_adding_a_ticker_in_the_session_reads_it_at_once(client, session):
    r = client.post("/simmer/watchlist", json={"symbol": "NVDA"})
    assert r.status_code == 200 and r.json()["written"] is True
    assert [c["symbol"] for c in session["calls"]] == ["NVDA"]
    assert session["calls"][0]["persist"] is False
    assert f"NVDA|{EXP}" in sw.state.latest_by_key


def test_adding_while_closed_reads_nothing(client, session, monkeypatch):
    monkeypatch.setattr(sw.state, "market_open", False)
    r = client.post("/simmer/watchlist", json={"symbol": "NVDA"})
    assert r.status_code == 200
    assert session["calls"] == [] and sw.state.latest_by_key == {}


def test_a_slow_or_failing_first_reading_never_holds_or_fails_the_add(client, session, monkeypatch):
    monkeypatch.setattr(sw, "FIRST_READING_WAIT_S", 0.05)

    async def slow(*a, **kw):
        await asyncio.sleep(30)
    monkeypatch.setattr(sw, "analyze_symbol", slow)
    r = client.post("/simmer/watchlist", json={"symbol": "NVDA"})
    assert r.status_code == 200 and r.json()["written"] is True

    async def boom(*a, **kw):
        raise RuntimeError("no chain")
    monkeypatch.setattr(sw, "analyze_symbol", boom)
    monkeypatch.setattr(sw, "_first_readings", {})
    r = client.post("/simmer/watchlist", json={"symbol": "NVDA"})
    assert r.status_code == 200 and r.json()["written"] is True


def test_pinning_an_expiry_reads_the_new_pair_and_switching_off_reads_nothing(client, session):
    session["pairs"].append(("NVDA", EXP))
    r = client.patch("/simmer/watchlist/NVDA", json={"expiration": EXP})
    assert r.status_code == 200
    assert [(c["symbol"], c["expiration"]) for c in session["calls"]] == [("NVDA", EXP)]
    session["calls"].clear()
    r = client.patch("/simmer/watchlist/NVDA", json={"active": False})
    assert r.status_code == 200 and session["calls"] == []
    r = client.patch("/simmer/watchlist/NVDA", json={"position": 3})
    assert r.status_code == 200 and session["calls"] == []
