"""Max $ per Reflex CONTRACT: per account, else global (app_config), else 500."""
import pytest
from fastapi import HTTPException

from app.routes import torque as troute
from app.routes.torque import PlaceRequest, torque_place
from tests.torque.conftest import FakeRequest, FakeTradier

_REAL_CAP = troute._reflex_trade_cap     # captured before the autouse stubs
_REAL_ROW = troute._account_row

DEV = {"id": "dev-local", "email": "dev@local", "auth": "dev"}


def _req(price, qty=1, tag="torqueNews", dry=False):
    return PlaceRequest(symbol="NDX", strategy="long_call", order_type="limit", limit_price=price,
                        quantity=qty, confirm=not dry, dry_run=dry, auto_close=True, close_target_pct=30,
                        account_id="T", tag_prefix=tag,
                        legs=[{"side": "call", "strike": 22000.0, "action": "buy_to_open",
                               "quantity": 1, "symbol": "NDXP260710C22000000"}])


@pytest.fixture
def caps(monkeypatch):
    state = {"account": {}, "global": None, "acct_fail": False, "global_fail": False}
    async def _acct(key):
        return None if state["acct_fail"] else state["account"].get(key, {})
    async def _sel(table, select="*", filters=None, **kw):
        if table == "app_config":
            if state["global_fail"]:
                return None
            return [{"value": state["global"]}] if state["global"] is not None else []
        return []
    monkeypatch.setattr(troute.supabase_admin, "get_account_settings", _acct)
    monkeypatch.setattr(troute.supabase_admin, "select_many", _sel)
    troute._ACCOUNT_ROW_LKG.clear()
    monkeypatch.setattr(troute, "_reflex_trade_cap", _REAL_CAP)
    monkeypatch.setattr(troute, "_account_row", _REAL_ROW)
    # hermetic: the code default, not whatever the local config file says
    st = troute.get_settings().model_copy(update={"torque_reflex_max_trade_usd": 500.0})
    monkeypatch.setattr(troute, "get_settings", lambda: st)
    troute._CAP_CACHE.update(t=0.0, **{"global": None})
    async def _clear(*a, **k):
        return None
    monkeypatch.setattr(troute, "_same_direction_block", _clear)
    yield state
    troute._CAP_CACHE.update(t=0.0, **{"global": None})


async def _place(req):
    return await torque_place(req, FakeRequest(FakeTradier()), user=DEV)


async def test_reflex_entry_over_the_default_cap_is_refused(caps):
    with pytest.raises(HTTPException) as ei:
        await _place(_req(6.00))                         # $600 > $500
    assert ei.value.status_code == 400 and "over the $500 max per Reflex contract" in ei.value.detail


async def test_reflex_entry_under_the_cap_goes_through(caps):
    try:
        await _place(_req(4.44))                         # $444
    except HTTPException as e:
        assert "max per Reflex contract" not in str(e.detail)


async def test_cap_is_per_contract_not_per_order(caps):
    try:
        await _place(_req(3.00, qty=2))                  # $300/contract, $600 order — allowed
    except HTTPException as e:
        assert "max per Reflex contract" not in str(e.detail)
    with pytest.raises(HTTPException) as ei:
        await _place(_req(5.50, qty=1))                  # $550/contract > $500
    assert "this one $550" in ei.value.detail


async def test_global_app_config_cap_then_account_override(caps):
    caps["global"] = "1000"
    try:
        await _place(_req(6.00))                         # $600 < $1000 global
    except HTTPException as e:
        assert "max per Reflex contract" not in str(e.detail)
    troute._CAP_CACHE.update(t=0.0, **{"global": None})
    caps["account"]["live:T"] = {"reflex_max_trade_usd": 300}
    with pytest.raises(HTTPException) as ei:
        await _place(_req(4.00))                         # $400 > $300 account
    assert "over the $300 max" in ei.value.detail


async def test_page_orders_and_dry_runs_are_not_capped(caps):
    for req in (_req(9.00, tag="torque"), _req(9.00, dry=True)):
        try:
            await _place(req)
        except HTTPException as e:
            assert "max per Reflex contract" not in str(e.detail)


async def test_failed_account_read_never_loosens_anything(caps):
    caps["account"]["live:T"] = {"reflex_max_trade_usd": 300}
    with pytest.raises(HTTPException):
        await _place(_req(4.00))                         # $400 > $300 — row now known ("on")
    caps["acct_fail"] = True
    with pytest.raises(HTTPException) as ei:
        await _place(_req(1.00))                         # read fails, last row said "on" → refuse
    assert ei.value.status_code == 503


async def test_failed_read_reuses_a_known_switch_off(caps):
    caps["account"]["live:T"] = {"reflex_enabled": False}
    with pytest.raises(HTTPException):
        await _place(_req(1.00))
    caps["acct_fail"] = True
    with pytest.raises(HTTPException) as ei:
        await _place(_req(1.00))
    assert "turned off" in ei.value.detail


async def test_failed_account_read_with_nothing_known_refuses(caps):
    caps["acct_fail"] = True
    with pytest.raises(HTTPException) as ei:
        await _place(_req(1.00))
    assert ei.value.status_code == 503 and "couldn't read this account's Reflex settings" in ei.value.detail


async def test_failed_global_read_keeps_the_last_good_lower_cap(caps):
    caps["global"] = "200"
    with pytest.raises(HTTPException):
        await _place(_req(3.00))                         # $300 > $200 global
    troute._CAP_CACHE["t"] = 0.0                         # force a re-read
    caps["global_fail"] = True
    with pytest.raises(HTTPException) as ei:
        await _place(_req(3.00))                         # read fails → still $200, not $500
    assert "over the $200 max" in ei.value.detail


async def test_failed_global_read_with_nothing_known_refuses(caps):
    caps["global_fail"] = True
    with pytest.raises(HTTPException) as ei:
        await _place(_req(1.00))
    assert ei.value.status_code == 503


async def test_reflex_market_or_priceless_entry_is_refused(caps):
    req = _req(4.00)
    req.order_type, req.limit_price = "market", None
    with pytest.raises(HTTPException) as ei:
        await _place(req)
    assert "must be limit orders" in ei.value.detail or "market" in ei.value.detail


# ── per-account Reflex execution switch (torque_account_settings.reflex_enabled)
async def test_switched_off_account_refuses_reflex_entries(caps):
    caps["account"]["live:T"] = {"reflex_enabled": False}
    with pytest.raises(HTTPException) as ei:
        await _place(_req(1.00))
    assert "Reflex execution is turned off for this account" in ei.value.detail


async def test_switched_on_or_no_row_allows_reflex_entries(caps):
    for row in ({"reflex_enabled": True}, {}):
        caps["account"]["live:T"] = row
        troute._ACCOUNT_ROW_LKG.clear()
        try:
            await _place(_req(1.00))
        except HTTPException as e:
            assert "turned off" not in str(e.detail)


async def test_switch_does_not_touch_page_orders(caps):
    caps["account"]["live:T"] = {"reflex_enabled": False}
    try:
        await _place(_req(1.00, tag="torque"))
    except HTTPException as e:
        assert "turned off" not in str(e.detail)


async def test_account_settings_endpoints(monkeypatch):
    saved = {}
    async def _key(request, user, account_id=None):
        return "live:T"
    async def _get(key):
        return dict(saved)
    async def _up(row):
        saved.update(row)
        return True
    monkeypatch.setattr(troute, "_sl_account_key", _key)
    monkeypatch.setattr(troute.supabase_admin, "get_account_settings", _get)
    monkeypatch.setattr(troute.supabase_admin, "upsert_account_settings", _up)
    req = FakeRequest(FakeTradier())
    assert (await troute.torque_account_settings_get(req, user=DEV))["reflex_enabled"] is True   # no row = on
    await troute.torque_account_settings_set(troute.AccountSettingsRequest(reflex_enabled=False), req, user=DEV)
    assert saved["reflex_enabled"] is False and saved["account_key"] == "live:T"
    assert (await troute.torque_account_settings_get(req, user=DEV))["reflex_enabled"] is False



async def test_signed_in_user_cannot_address_another_account(monkeypatch):
    """A Supabase user's request account_id is ignored for settings keys."""
    seen = {}
    async def _resolve(request, user, account_id=None):
        seen["account_id"] = account_id
        return "tradier", FakeTradier(), "OWN123", False
    monkeypatch.setattr(troute, "_resolve_torque_broker", _resolve)
    key = await troute._sl_account_key(FakeRequest(FakeTradier()), {"id": "u1", "auth": "supabase"}, "VICTIM999")
    assert seen["account_id"] is None and key.endswith(":OWN123") and "VICTIM999" not in key
    # the admin/dev (house) path may still name one
    await troute._sl_account_key(FakeRequest(FakeTradier()), {"id": "admin", "auth": "admin"}, "HOUSE1")
    assert seen["account_id"] == "HOUSE1"
