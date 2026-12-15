"""Same-direction duplicate guard (2026-12-11 14:21:14 ET: two SPY put
signals 19 ms apart both passed "already have a trade?" before either order
existed). The check and the entry are now one step per account + ticker +
direction."""
import asyncio

import pytest
from fastapi import HTTPException

from app.routes import torque as troute
from app.routes.torque import PlaceRequest, torque_place
from tests.torque.conftest import FakeRequest, FakeTradier

DEV = {"id": "dev-local", "email": "dev@local", "auth": "dev"}


def _req(strategy="long_put", symbol="NDX"):
    side = "put" if strategy == "long_put" else "call"
    return PlaceRequest(symbol=symbol, strategy=strategy, order_type="limit", limit_price=70.0, quantity=1,
                        confirm=True, auto_close=False, close_target_pct=50, stop_loss_pct=0, account_id="T",
                        legs=[{"side": side, "strike": 22000.0, "action": "buy_to_open", "quantity": 1,
                               "symbol": f"NDXP260710{side[0].upper()}22000000"}])


async def test_two_same_direction_entries_at_once_only_one_gets_in(monkeypatch):
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}},
                                          {"order": {"id": 2, "status": "ok"}}])
    active = {"n": 0, "max": 0}

    async def _block(c, account_id, symbol, strategy, signal_id=None):
        active["n"] += 1
        active["max"] = max(active["max"], active["n"])
        await asyncio.sleep(0.01)              # the broker read: the window the race used
        active["n"] -= 1
        return "already have an open bearish trade" if client.placed else None
    monkeypatch.setattr(troute, "_same_direction_block", _block)
    troute._ENTRY_LOCKS.clear()

    res = await asyncio.gather(torque_place(_req(), FakeRequest(client), user=DEV),
                               torque_place(_req(), FakeRequest(client), user=DEV),
                               return_exceptions=True)
    assert active["max"] == 1                  # never two checks at once
    assert len(client.placed) == 1             # one entry, not two
    refused = [r for r in res if isinstance(r, HTTPException)]
    assert len(refused) == 1 and refused[0].status_code == 409


async def test_lock_is_per_direction_and_released_on_failure(monkeypatch):
    troute._ENTRY_LOCKS.clear()
    a = troute._entry_lock("T", "SPY", "long_put")
    assert a is troute._entry_lock("T", "spy", "long_put")
    assert a is not troute._entry_lock("T", "SPY", "long_call")
    assert a is not troute._entry_lock("U", "SPY", "long_put")
    assert troute._entry_lock("T", "SPY", "iron_condor") is None       # not directional

    async def _boom(*a, **k):
        raise HTTPException(409, "already")
    monkeypatch.setattr(troute, "_same_direction_block", _boom)
    with pytest.raises(HTTPException):
        await torque_place(_req(), FakeRequest(FakeTradier()), user=DEV)
    assert not troute._entry_lock("T", "NDX", "long_put").locked()     # released after a refusal


async def test_cancelled_waiter_never_releases_the_holders_lock(monkeypatch):
    """A waiter interrupted while waiting for the lock must not free it for
    the entry that holds it — a third signal would then slip past the check."""
    troute._ENTRY_LOCKS.clear()
    holding, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def _block(c, account_id, symbol, strategy, signal_id=None):
        seen.append(signal_id)
        holding.set()
        await release.wait()
        return "stop here"                     # refuse: only the lock matters
    monkeypatch.setattr(troute, "_same_direction_block", _block)

    def _go(sid):
        r = _req()
        r._signal_id = sid
        return asyncio.ensure_future(torque_place(r, FakeRequest(FakeTradier()), user=DEV))
    holder = _go("s1")
    await holding.wait()
    waiter = _go("s2")
    await asyncio.sleep(0.02)                  # now parked in acquire()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    lock = troute._entry_lock("T", "NDX", "long_put")
    assert lock.locked()                       # still the holder's
    third = _go("s3")
    await asyncio.sleep(0.02)
    assert seen == ["s1"]                      # the third can't reach the check while the first places
    release.set()
    for t in (holder, third):
        with pytest.raises(HTTPException):
            await t
    assert not lock.locked()


class _Lagging(FakeTradier):
    """A broker that doesn't list a just-placed order yet."""
    async def get_positions(self, account_id):
        return []
    async def get_orders(self, account_id):
        return list(self._orders)


async def test_just_placed_entry_blocks_until_the_broker_lists_it(monkeypatch):
    troute._RECENT_ENTRIES.clear()
    c = _Lagging(orders=[])
    troute._note_entry("T", "SPY", "long_put", 555, "sig-1")
    why = await troute._same_direction_block(c, "T", "SPY", "long_put", signal_id="sig-2")
    assert why and "just placed" in why                                    # another signal: refused
    assert await troute._same_direction_block(c, "T", "SPY", "long_call", signal_id="sig-2") is None
    assert await troute._same_direction_block(c, "T", "SPY", "long_put", signal_id="sig-1") is None  # own re-place
    c._orders = [{"id": 555, "status": "canceled", "class": "option"}]      # listed (and dead): normal check rules
    assert await troute._same_direction_block(c, "T", "SPY", "long_put", signal_id="sig-2") is None
    c._orders = []
    troute._RECENT_ENTRIES[("T", "SPY", "bear")]["t"] -= 60                 # old record: ignored
    assert await troute._same_direction_block(c, "T", "SPY", "long_put", signal_id="sig-2") is None
    troute._RECENT_ENTRIES.clear()


async def test_place_records_the_accepted_entry(monkeypatch):
    troute._RECENT_ENTRIES.clear()
    troute._ENTRY_LOCKS.clear()
    async def _clear(c, account_id, symbol, strategy, signal_id=None):
        return None
    monkeypatch.setattr(troute, "_same_direction_block", _clear)
    r = _req()
    r._signal_id = "sig-9"
    client = FakeTradier(place_responses=[{"order": {"id": 77, "status": "ok"}}])
    await torque_place(r, FakeRequest(client), user=DEV)
    rec = troute._RECENT_ENTRIES.get(("T", "NDX", "bear"))
    assert rec and rec["order_id"] == "77" and rec["signal_id"] == "sig-9"
    troute._RECENT_ENTRIES.clear()
