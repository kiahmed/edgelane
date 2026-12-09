"""Per-account Reflex stop / take-profit (all tickers, regular session)."""
from app import torque_guardian as g
from app.routes import torque as troute
from tests.torque.conftest import FakeRequest, FakeTradier
from tests.torque.test_reflex_signal import (  # noqa: F401  (fixtures, incl. autouse stubs)
    _fast_clock, _idempotency_store, _payload, _qualified_uids, _reset_rate_cap, enabled)


def test_account_override_parsing():
    assert troute._account_reflex_exits({"reflex_stop_loss_pct": 40, "reflex_close_target_pct": 35}) == (40.0, 35.0)
    assert troute._account_reflex_exits({}) == (None, None)
    assert troute._account_reflex_exits(None) == (None, None)
    assert troute._account_reflex_exits({"reflex_stop_loss_pct": 0, "reflex_close_target_pct": 900}) == (None, None)


async def test_guardian_read_reuses_last_good_on_failure(monkeypatch):
    troute._REFLEX_EXITS_LKG.clear()
    state = {"row": {"reflex_stop_loss_pct": 45}}
    async def _get(key):
        return state["row"]
    monkeypatch.setattr(troute.supabase_admin, "get_account_settings", _get)
    assert await troute.account_reflex_exits("live:A") == (45.0, None)
    state["row"] = None                                   # read fails → last good
    assert await troute.account_reflex_exits("live:A") == (45.0, None)
    assert await troute.account_reflex_exits("live:B") == (None, None)   # nothing known → ticker values
    troute._REFLEX_EXITS_LKG.clear()


def test_guardian_regular_exits_use_the_account_override_for_reflex_only():
    u = {"ticker": "SPY"}
    assert g.regular_exit_pcts(u, "reflex", {}, {}, (40.0, 35.0)) == (40.0, 35.0)
    assert g.regular_exit_pcts(u, "reflex", {}, {}, (None, None)) == (30.0, 30.0)   # ticker defaults
    assert g.regular_exit_pcts(u, "torque", {}, {}, (40.0, 35.0)) == (30.0, 30.0)   # page orders untouched


async def _fire(monkeypatch, row, client):
    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)
    async def _fake_resolve(request, user):
        return "tradier", client, "TEST123", True
    monkeypatch.setattr(troute, "resolve_broker", _fake_resolve)
    async def _row(key):
        return row
    monkeypatch.setattr(troute, "_account_row", _row)
    return await troute.reflex_signal(_payload(direction="bullish", symbol="NDX"), FakeRequest(client))


async def test_reflex_entry_uses_the_account_stop_and_target(enabled, monkeypatch):  # noqa: F811
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    r = await _fire(monkeypatch, {"reflex_stop_loss_pct": 45, "reflex_close_target_pct": 20}, client)
    assert r["accepted"] is True, r
    assert r["results"][0]["place_result"]["stop_loss_pct"] == 45.0
    leg = client.placed[0]
    entry = float(leg["price[0]"])
    assert abs(float(leg["stop[2]"]) - entry * 0.55) <= 0.1      # entry × (1 − 45%)
    assert abs(float(leg["price[1]"]) - entry * 1.20) <= 0.5     # entry × (1 + 20%) (+ fees)


async def test_no_account_override_keeps_the_ticker_exits(enabled, monkeypatch):  # noqa: F811
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    r = await _fire(monkeypatch, {}, client)
    assert r["results"][0]["place_result"]["stop_loss_pct"] == 30.0
    leg = client.placed[0]
    assert abs(float(leg["stop[2]"]) - float(leg["price[0]"]) * 0.70) <= 0.1   # entry × (1 − 30%)


async def test_unreadable_account_row_refuses_instead_of_ticker_exits(enabled, monkeypatch):  # noqa: F811
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    r = await _fire(monkeypatch, None, client)              # _account_row → None (read failed)
    assert r["accepted"] is False
    assert "Reflex settings" in str(r["results"][0]["reason"])
    assert client.placed == []                              # nothing placed with looser exits
