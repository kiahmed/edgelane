"""Reflex strength sizing (step 1): contracts per entry from the strength block
and the account's settings; fails small."""
import pytest

from app.routes import torque as troute
from tests.torque.conftest import FakeRequest, FakeTradier
from tests.torque.test_reflex_signal import (  # noqa: F401  (fixtures, incl. its autouse stubs)
    _fast_clock, _idempotency_store, _payload, _qualified_uids, _reset_rate_cap, enabled)

_REAL_SIZING = troute._global_reflex_sizing      # captured before the autouse stub

STRONG = {"level": "strong", "confidence": 0.85, "brains_agree": True, "source": "brain"}


def _glob(monkeypatch, qty_strong=2, min_conf=0.70):
    async def _g():
        return {"qty_strong": qty_strong, "min_conf": min_conf}
    monkeypatch.setattr(troute, "_global_reflex_sizing", _g)


@pytest.mark.parametrize("strength,expect", [
    (STRONG, True),
    ({**STRONG, "brains_agree": None}, True),            # unknown agreement is fine
    ({**STRONG, "brains_agree": False}, False),          # brains disagree
    ({**STRONG, "confidence": 0.69}, False),             # under the bar
    ({**STRONG, "confidence": "high"}, False),           # malformed
    ({**STRONG, "confidence": True}, False),             # bool isn't a number here
    ({**STRONG, "confidence": 1.5}, False),              # out of range
    ({**STRONG, "level": "normal"}, False),
    ({"confidence": 0.99}, False),                       # no level
    (None, False), ("strong", False), ([], False),
])
def test_is_strong(strength, expect):
    assert troute._is_strong(strength, 0.70) is expect


async def test_no_strength_block_is_normal_size(monkeypatch):
    _glob(monkeypatch)
    assert await troute._reflex_entry_size({}, None, 1) == (1, "normal")


async def test_strong_gets_the_global_strong_size(monkeypatch):
    _glob(monkeypatch, qty_strong=2)
    assert await troute._reflex_entry_size({}, STRONG, 1) == (2, "strong")


async def test_strong_sizing_off_globally_means_normal_size(monkeypatch):
    _glob(monkeypatch, qty_strong=None)
    assert await troute._reflex_entry_size({}, STRONG, 1) == (1, "strong")


async def test_weak_signal_stays_normal(monkeypatch):
    _glob(monkeypatch, qty_strong=3)
    assert await troute._reflex_entry_size({}, {**STRONG, "confidence": 0.5}, 1) == (1, "normal")


async def test_account_overrides_win(monkeypatch):
    _glob(monkeypatch, qty_strong=2, min_conf=0.70)
    row = {"reflex_qty_normal": 2, "reflex_qty_strong": 4, "reflex_strong_min_conf": 0.9}
    assert await troute._reflex_entry_size(row, None, 1) == (2, "normal")
    assert await troute._reflex_entry_size(row, STRONG, 1) == (2, "normal")     # 0.85 < account 0.9
    assert await troute._reflex_entry_size(row, {**STRONG, "confidence": 0.95}, 1) == (4, "strong")


async def test_malformed_account_values_are_ignored(monkeypatch):
    _glob(monkeypatch, qty_strong=2)
    row = {"reflex_qty_normal": 0, "reflex_qty_strong": 99, "reflex_strong_min_conf": "x"}
    assert await troute._reflex_entry_size(row, None, 1) == (1, "normal")
    assert await troute._reflex_entry_size(row, STRONG, 1) == (2, "strong")


async def test_unreadable_globals_fail_small(monkeypatch):
    async def _none():
        return None
    monkeypatch.setattr(troute, "_global_reflex_sizing", _none)
    qty, why = await troute._reflex_entry_size({"reflex_qty_strong": 5}, STRONG, 1)
    assert qty == 1 and "unreadable" in why


@pytest.fixture
def real_sizing(monkeypatch):
    monkeypatch.setattr(troute, "_global_reflex_sizing", _REAL_SIZING)
    troute._SIZING_CACHE.update(t=0.0, v=None)
    st = troute.get_settings().model_copy(update={"reflex_qty_strong": None, "reflex_strong_min_conf": 0.7})
    monkeypatch.setattr(troute, "get_settings", lambda: st)
    yield monkeypatch
    troute._SIZING_CACHE.update(t=0.0, v=None)


async def test_global_read_uses_app_config_then_last_good_then_none(real_sizing):
    state = {"rows": [{"key": "torque_reflex_qty_strong", "value": "3"},
                      {"key": "torque_reflex_strong_min_conf", "value": "0.8"},
                      {"key": "torque_reflex_signal_quantity", "value": "2"}]}
    async def _sel(table, select="*", filters=None, **kw):
        return state["rows"]
    real_sizing.setattr(troute.supabase_admin, "select_many", _sel)
    want = {"qty_normal": 2, "qty_strong": 3, "min_conf": 0.8}
    assert await troute._global_reflex_sizing() == want
    state["rows"] = None                                   # read fails → last good
    troute._SIZING_CACHE["t"] = 0.0
    assert await troute._global_reflex_sizing() == want
    troute._SIZING_CACHE.update(t=0.0, v=None)             # nothing known → None
    assert await troute._global_reflex_sizing() is None


async def test_global_malformed_values_fall_back_to_config(real_sizing):
    async def _sel(table, select="*", filters=None, **kw):
        return [{"key": "torque_reflex_qty_strong", "value": "lots"},
                {"key": "torque_reflex_strong_min_conf", "value": "7"}]
    real_sizing.setattr(troute.supabase_admin, "select_many", _sel)
    assert await troute._global_reflex_sizing() == {"qty_normal": None, "qty_strong": None, "min_conf": 0.7}


async def _fire(monkeypatch, strength, inserted):
    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)
    async def _ins(row):
        inserted.append(row)
        return True
    monkeypatch.setattr(troute.supabase_admin, "insert_torque_order", _ins)
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    async def _fake_resolve(request, user):
        return "tradier", client, "TEST123", True
    monkeypatch.setattr(troute, "resolve_broker", _fake_resolve)
    r = await troute.reflex_signal(_payload(direction="bullish", symbol="NDX", strength=strength),
                                   FakeRequest(client))
    return r, client


async def test_strong_signal_places_the_strong_size_end_to_end(enabled, monkeypatch):  # noqa: F811
    _glob(monkeypatch, qty_strong=3)
    inserted = []
    r, client = await _fire(monkeypatch, STRONG, inserted)
    assert r["accepted"] is True, r
    assert client.placed[0]["quantity[0]"] == "3"        # entry leg sized strong
    assert inserted and inserted[0]["quantity"] == 3     # recorded size = placed size (cancel/chase use it)


async def test_normal_signal_keeps_the_configured_quantity_end_to_end(enabled, monkeypatch):  # noqa: F811
    _glob(monkeypatch, qty_strong=3)
    inserted = []
    r, client = await _fire(monkeypatch, {**STRONG, "level": "normal"}, inserted)
    assert client.placed[0]["quantity[0]"] == "2"        # reflex_signal_quantity from `enabled`
    assert inserted[0]["quantity"] == 2


async def test_global_normal_quantity_from_the_db_beats_the_config(monkeypatch):
    async def _g():
        return {"qty_normal": 3, "qty_strong": None, "min_conf": 0.7}
    monkeypatch.setattr(troute, "_global_reflex_sizing", _g)
    assert await troute._reflex_entry_size({}, None, 1) == (3, "normal")          # app_config 3 > config 1
    assert await troute._reflex_entry_size({"reflex_qty_normal": 2}, None, 1) == (2, "normal")  # account wins
    assert await troute._reflex_entry_size({}, STRONG, 1) == (3, "strong")        # strong unset → normal size


async def test_no_global_normal_quantity_uses_the_config_value(monkeypatch):
    _glob(monkeypatch)
    assert await troute._reflex_entry_size({}, None, 4) == (4, "normal")
