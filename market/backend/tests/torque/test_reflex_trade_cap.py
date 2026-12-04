"""Max $ per Reflex trade: per account, else global (app_config), else 500."""
import pytest
from fastapi import HTTPException

from app.routes import torque as troute
from app.routes.torque import PlaceRequest, torque_place
from tests.torque.conftest import FakeRequest, FakeTradier

_REAL_CAP = troute._reflex_trade_cap     # captured before the autouse stub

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
    troute._ACCOUNT_CAP_LKG.clear()
    monkeypatch.setattr(troute, "_reflex_trade_cap", _REAL_CAP)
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
    assert ei.value.status_code == 400 and "over the $500 max per Reflex trade" in ei.value.detail


async def test_reflex_entry_under_the_cap_goes_through(caps):
    try:
        await _place(_req(4.44))                         # $444
    except HTTPException as e:
        assert "max per Reflex trade" not in str(e.detail)


async def test_quantity_counts_toward_the_cost(caps):
    with pytest.raises(HTTPException) as ei:
        await _place(_req(3.00, qty=2))                  # $600
    assert "this one $600" in ei.value.detail


async def test_global_app_config_cap_then_account_override(caps):
    caps["global"] = "1000"
    try:
        await _place(_req(6.00))                         # $600 < $1000 global
    except HTTPException as e:
        assert "max per Reflex trade" not in str(e.detail)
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
            assert "max per Reflex trade" not in str(e.detail)


async def test_failed_account_read_keeps_the_last_known_cap(caps):
    caps["account"]["live:T"] = {"reflex_max_trade_usd": 300}
    with pytest.raises(HTTPException):
        await _place(_req(4.00))                         # $400 > $300 — cap 300 now known
    caps["acct_fail"] = True
    with pytest.raises(HTTPException) as ei:
        await _place(_req(4.00))                         # read fails → still $300, not $500
    assert "over the $300 max" in ei.value.detail


async def test_failed_account_read_with_nothing_known_refuses(caps):
    caps["acct_fail"] = True
    with pytest.raises(HTTPException) as ei:
        await _place(_req(1.00))
    assert ei.value.status_code == 503 and "couldn't read the Reflex trade cap" in ei.value.detail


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
