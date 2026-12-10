"""Per-account REFLEX SL switch (torque_account_settings.reflex_sl_enabled):
off = no stop on this account's Reflex orders (no broker stop leg, guardian
skips them); back on = normal, but a position already past its stop is
alerted, never sold on the spot."""
import pytest

from app import torque_guardian as g
from app.routes import torque as troute
from tests.torque.conftest import FakeRequest, FakeTradier
from tests.torque.test_reflex_account_exits import _fire
from tests.torque.test_reflex_signal import (  # noqa: F401  (fixtures, incl. autouse stubs)
    _fast_clock, _idempotency_store, _payload, _qualified_uids, _reset_rate_cap, enabled)
from tests.torque.test_reflex_trade_cap import DEV

SPY_C = "SPY261209C00721000"


def _unit():
    return g.build_units([{"symbol": SPY_C, "quantity": 1, "cost_basis": 200}], [])[0][0]   # entry 2.00


def _px(mark):
    return {"complete": True, "abs_mid": mark, "net_bid": mark - 0.01, "net_ask": mark + 0.01}


KW = dict(watcher_syms=set(), has_stop=False, now=0.0, akey="A", takeover_sec=10.0)


@pytest.fixture(autouse=True)
def _clean():
    for d in (g._BREACH_SINCE, g._WIDE_TICKS, troute._REFLEX_SL_LKG):
        d.clear()
    yield
    for d in (g._BREACH_SINCE, g._WIDE_TICKS, troute._REFLEX_SL_LKG):
        d.clear()


# ── placing: off → entry + take-profit only ─────────────────────────────────
async def test_switch_off_places_take_profit_only(enabled, monkeypatch):  # noqa: F811
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    r = await _fire(monkeypatch, {"reflex_sl_enabled": False, "reflex_stop_loss_pct": 50,
                                  "reflex_close_target_pct": 30}, client)
    assert r["accepted"] is True, r
    p = client.placed[0]
    assert p["class"] == "oto" and "stop[2]" not in p and "type[2]" not in p
    assert r["results"][0]["place_result"]["mode"] == "oto_bracket"
    assert abs(float(p["price[1]"]) - float(p["price[0]"]) * 1.30) <= 0.5     # take-profit still armed


async def test_switch_on_keeps_the_stop_leg(enabled, monkeypatch):  # noqa: F811
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    r = await _fire(monkeypatch, {"reflex_sl_enabled": True, "reflex_stop_loss_pct": 50}, client)
    p = client.placed[0]
    assert p["class"] == "otoco" and abs(float(p["stop[2]"]) - float(p["price[0]"]) * 0.50) <= 0.1


async def test_switch_off_also_drops_the_extended_session_stop(enabled, monkeypatch):  # noqa: F811
    async def _ext(client):
        return True
    monkeypatch.setattr(troute, "_in_extended_session", _ext)
    async def _hours():
        return ("07:30", "16:15"), frozenset({"NDX"})
    monkeypatch.setattr(troute, "torque_hours", _hours)
    async def _pcts(sym):
        return 10.0, 15.0
    monkeypatch.setattr(troute, "ext_exit_pcts", _pcts)
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    r = await _fire(monkeypatch, {"reflex_sl_enabled": False}, client)
    assert r["accepted"] is True, r
    p = client.placed[0]
    assert p["class"] == "oto" and "stop[2]" not in p


# ── guardian ────────────────────────────────────────────────────────────────
def test_guardian_skips_reflex_stops_when_off_in_both_sessions():
    u = _unit()
    act, note, pct = g.decide(u, row={"state": "watching"}, source="reflex", settings={}, px=_px(0.50),
                              reflex_stop=50.0, reflex_sl_off=True, **KW)        # −75%: would exit
    assert act == "sl_off" and pct is None and "REFLEX SL" in note
    act, _n, _p = g.decide(u, row={"state": "watching"}, source="reflex", settings={}, px=_px(0.50),
                           ext_stop=10.0, reflex_sl_off=True, **KW)
    assert act == "sl_off"


def test_switch_never_touches_page_orders():
    act, _n, _p = g.decide(_unit(), row={"state": "watching"}, source="torque", settings={}, px=_px(0.50),
                           reflex_sl_off=True, **KW)
    assert act == "exit"


def test_back_on_past_the_stop_alerts_instead_of_selling():
    u = _unit()
    act, note, pct = g.decide(u, row={"state": "sl_off"}, source="reflex", settings={}, px=_px(0.50),
                              reflex_stop=50.0, **KW)
    assert act == "past_stop_alert" and "switched back on" in note and pct == 50.0
    # stays an alert while still past it
    act, _n, _p = g.decide(u, row={"state": "past_stop_alert", "note": note}, source="reflex", settings={},
                           px=_px(0.50), reflex_stop=50.0, **KW)
    assert act == "past_stop_alert"


def test_back_on_above_the_stop_works_normally_from_the_db_values():
    u = _unit()
    act, _n, pct = g.decide(u, row={"state": "sl_off"}, source="reflex", settings={}, px=_px(1.50),
                            reflex_stop=50.0, **KW)                              # −25%: fine
    assert act == "watching" and pct == 50.0
    act, _n, pct = g.decide(u, row={"state": "watching"}, source="reflex", settings={}, px=_px(0.90),
                            reflex_stop=50.0, **KW)                              # −55%: breach → exit
    assert act == "exit" and pct == 50.0


async def test_guardian_read_fails_safe_to_on(monkeypatch):
    state = {"row": {"reflex_sl_enabled": False}}
    async def _get(key):
        return state["row"]
    monkeypatch.setattr(troute.supabase_admin, "get_account_settings", _get)
    assert await troute.account_reflex_sl_on("live:A") is False
    state["row"] = None                                    # read fails → last good (off)
    assert await troute.account_reflex_sl_on("live:A") is False
    assert await troute.account_reflex_sl_on("live:B") is True   # nothing known → stops enforced
    state["row"] = {}                                      # no column / no row → on
    assert await troute.account_reflex_sl_on("live:C") is True


# ── the switch endpoint ─────────────────────────────────────────────────────
async def test_endpoint_sets_each_switch_without_touching_the_other(monkeypatch):
    saved, writes = {"reflex_enabled": True}, []
    async def _key(request, user, account_id=None):
        return "live:T"
    async def _get(key):
        return dict(saved)
    async def _up(row):
        writes.append(dict(row))
        saved.update(row)
        return True
    monkeypatch.setattr(troute, "_sl_account_key", _key)
    monkeypatch.setattr(troute.supabase_admin, "get_account_settings", _get)
    monkeypatch.setattr(troute.supabase_admin, "upsert_account_settings", _up)
    req = FakeRequest(FakeTradier())
    got = await troute.torque_account_settings_get(req, user=DEV)
    assert got["reflex_sl_enabled"] is True                        # no value = on
    out = await troute.torque_account_settings_set(
        troute.AccountSettingsRequest(reflex_sl_enabled=False), req, user=DEV)
    assert out == {"reflex_sl_enabled": False}
    assert "reflex_enabled" not in writes[-1]                      # EXEC untouched
    got = await troute.torque_account_settings_get(req, user=DEV)
    assert got["reflex_sl_enabled"] is False and got["reflex_enabled"] is True
    with pytest.raises(troute.HTTPException):
        await troute.torque_account_settings_set(troute.AccountSettingsRequest(), req, user=DEV)
