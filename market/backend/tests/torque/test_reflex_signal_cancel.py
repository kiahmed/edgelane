"""Torque news-signal CANCEL: unwind a prior signal by source_event_id.

Simulates the full round trip: a signal comes in and becomes a live order,
then a SECOND signal (state="cancel") arrives referencing the first one's
source_event_id and must either market-close whatever actually executed (only
the executed quantity) or let a plain cancel stand for whatever never filled —
regardless of current P/L or the stop-loss level, per spec. See
_handle_cancel_signal / _cancel_or_close_entry in app/routes/torque.py.
"""
from __future__ import annotations

import time

import pytest

from app.routes import torque as troute
from app.routes.torque import ReflexSignalPayload, reflex_signal

from .conftest import FakeTradier, FakeRequest


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _payload(**kw):
    base = dict(
        source_event_id="evt-1", headline="Fed signals pause", category="economic",
        symbol="NDX", direction="bullish", sentiment="bullish", confidence=0.8,
        rationale="test", tradier_confirmation=None, generated_at=_now_iso(),
    )
    base.update(kw)
    return ReflexSignalPayload(**base)


def _cancel_payload(**kw):
    base = dict(source_event_id="evt-1-cancel", headline="retraction", symbol="NDX",
               state="cancel", cancels_event_id="evt-1")
    base.update(kw)
    return ReflexSignalPayload(**base)


@pytest.fixture
def enabled(monkeypatch):
    s = troute.get_settings().model_copy(update={
        "accept_reflex_signals": True,
        # hermetic: never inherit DEVMODE/sandbox from the local config file
        "devmode": False, "tradier_env": "production", "reflex_signal_quantity": 2,
    })
    monkeypatch.setattr(troute, "get_settings", lambda: s)
    return s


@pytest.fixture(autouse=True)
def _qualified_uids(monkeypatch):
    async def _q(tool):
        return ["op-uid-1"]
    monkeypatch.setattr(troute.supabase_admin, "get_users_with_tool", _q)


@pytest.fixture(autouse=True)
def _tools(monkeypatch):
    async def _t(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _t)


@pytest.fixture(autouse=True)
def _reset_rate_cap():
    troute._REFLEX_SIGNAL_RATE.update(window_start=0.0, count=0)
    yield
    troute._REFLEX_SIGNAL_RATE.update(window_start=0.0, count=0)


@pytest.fixture(autouse=True)
def _fast_clock(monkeypatch):
    async def _open(request):
        return {"market_state": "REGULAR", "open": True}
    monkeypatch.setattr(troute, "torque_clock", _open)


@pytest.fixture(autouse=True)
def _reset_superseded():
    troute._SUPERSEDED.clear()
    yield
    troute._WATCHERS.pop("1", None)
    troute._SUPERSEDED.clear()


@pytest.fixture(autouse=True)
def _idempotency_and_correlation(monkeypatch):
    """Stand-in for Supabase: claim_reflex_signal + insert_torque_order (records
    into `inserted`) + get_torque_orders_by_event (reads `inserted` back by
    source_event_id — this IS what the real torque_orders correlation table
    does, just in memory for the test) + upsert_torque_watcher checkpoints."""
    seen = set()
    inserted = []

    async def _claim(source_event_id, row=None):
        if source_event_id in seen:
            return False
        seen.add(source_event_id)
        return True

    async def _insert_order(row):
        inserted.append(row)
        return True

    async def _by_event(source_event_id):
        return [r for r in inserted if r["source_event_id"] == source_event_id]

    async def _upsert_watcher(row):
        return True

    monkeypatch.setattr(troute.supabase_admin, "claim_reflex_signal", _claim)
    outcomes = {}

    async def _outcome(source_event_id, outcome, reason):
        outcomes[source_event_id] = (outcome, reason)
        return True
    monkeypatch.setattr(troute.supabase_admin, "record_reflex_signal_outcome", _outcome)
    monkeypatch.setattr(troute.supabase_admin, "insert_torque_order", _insert_order)
    monkeypatch.setattr(troute.supabase_admin, "get_torque_orders_by_event", _by_event)
    monkeypatch.setattr(troute.supabase_admin, "upsert_torque_watcher", _upsert_watcher)
    return type("NS", (), {"seen": seen, "inserted": inserted})()


async def _place_entry(monkeypatch, client):
    """Step 1 of the round trip: the original directional signal, fanned out
    to the one qualified account, becomes a real (fake-broker) order."""
    async def _fake_resolve(request, user):
        return "tradier", client, "TEST123", True
    monkeypatch.setattr(troute, "resolve_broker", _fake_resolve)
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is True
    return r


async def test_cancel_of_a_never_filled_entry_just_cancels(enabled, monkeypatch):
    """Round trip: signal in -> order placed -> a second (cancel) signal
    arrives before it ever filled -> plain cancel, no market close needed."""
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}],
                         order_status={"status": "open", "exec_quantity": 0.0})
    await _place_entry(monkeypatch, client)

    async def _resolve_uid(uid):
        return "tradier", client, "TEST123"
    monkeypatch.setattr(troute, "resolve_client_for_uid", _resolve_uid)

    r = await reflex_signal(_cancel_payload(), FakeRequest(client))
    assert r["accepted"] is True
    assert r["results"][0]["action"] == "canceled"
    real_orders = [p for p in client.placed if "_modify" not in p]
    assert len(real_orders) == 1   # only the original entry — no close order needed


async def test_cancel_of_a_filled_entry_closes_at_market_for_the_executed_qty(enabled, monkeypatch):
    """Round trip: signal in -> order FILLS -> a second (cancel) signal
    arrives -> closes at market for exactly the executed quantity, regardless
    of current profitability or the stop-loss threshold (per spec)."""
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}],
                         order_status={"status": "filled", "exec_quantity": 2.0})
    await _place_entry(monkeypatch, client)

    async def _resolve_uid(uid):
        return "tradier", client, "TEST123"
    monkeypatch.setattr(troute, "resolve_client_for_uid", _resolve_uid)

    r = await reflex_signal(_cancel_payload(), FakeRequest(client))
    assert r["accepted"] is True
    result = r["results"][0]
    assert result["action"] == "closed_at_market"
    assert result["exec_quantity"] == 2.0

    real_orders = [p for p in client.placed if "_modify" not in p]
    assert len(real_orders) == 2                    # the original entry + the market close
    close = real_orders[-1]
    assert close["type"] == "market" and "price" not in close
    assert close["tag"].startswith("torqueCancelMkt")


async def test_cancel_of_a_partially_filled_entry_closes_only_what_executed(enabled, monkeypatch):
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}],
                         order_status={"status": "partially_filled", "exec_quantity": 1.0})
    await _place_entry(monkeypatch, client)

    async def _resolve_uid(uid):
        return "tradier", client, "TEST123"
    monkeypatch.setattr(troute, "resolve_client_for_uid", _resolve_uid)

    r = await reflex_signal(_cancel_payload(), FakeRequest(client))
    result = r["results"][0]
    assert result["action"] == "closed_at_market"
    assert result["exec_quantity"] == 1.0   # not the full order quantity of 2


async def test_cancel_supersedes_a_still_running_watcher_on_the_same_entry(enabled, monkeypatch):
    """If a TP/SL watcher happens to be actively polling this exact entry
    when the cancel signal lands, it must stop acting on it — never keep
    chasing a stop exit for a position the cancel signal already closed."""
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}],
                         order_status={"status": "filled", "exec_quantity": 2.0})
    await _place_entry(monkeypatch, client)
    w = {"entry_order_id": "1", "state": "watching_fill", "done": False}
    troute._WATCHERS["1"] = w

    async def _resolve_uid(uid):
        return "tradier", client, "TEST123"
    monkeypatch.setattr(troute, "resolve_client_for_uid", _resolve_uid)

    await reflex_signal(_cancel_payload(), FakeRequest(client))
    assert "1" in troute._SUPERSEDED
    assert "superseded_reason" in w


async def test_cancel_with_no_matching_signal_on_file_is_a_clean_no_op(enabled):
    r = await reflex_signal(_cancel_payload(cancels_event_id="evt-never-seen"), FakeRequest(FakeTradier()))
    assert r["accepted"] is False
    assert "no orders on file" in r["reason"]


async def test_cancel_missing_cancels_event_id_is_dropped(enabled):
    r = await reflex_signal(_cancel_payload(cancels_event_id=None), FakeRequest(FakeTradier()))
    assert r["accepted"] is False
    assert "cancels_event_id" in r["reason"]


async def test_cancel_fails_closed_when_market_is_closed(enabled, monkeypatch):
    async def _closed(request):
        return {"market_state": "CLOSED", "open": False}
    monkeypatch.setattr(troute, "torque_clock", _closed)
    r = await reflex_signal(_cancel_payload(), FakeRequest(FakeTradier()))
    assert r["accepted"] is False
    assert "market is closed" in r["reason"]


async def test_cancel_on_an_account_with_no_broker_connection_is_skipped_not_errored(enabled, monkeypatch):
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}],
                         order_status={"status": "filled", "exec_quantity": 2.0})
    await _place_entry(monkeypatch, client)

    async def _no_broker(uid):
        return None
    monkeypatch.setattr(troute, "resolve_client_for_uid", _no_broker)

    r = await reflex_signal(_cancel_payload(), FakeRequest(client))
    assert r["accepted"] is True
    assert r["results"][0]["action"] == "skipped"


@pytest.mark.parametrize("px, action, order_type", [
    ({"complete": True, "abs_mid": 2.0, "net_bid": 1.9, "net_ask": 2.1}, "closing_at_limit", "limit"),
    (None, "needs_attention", None),
])
async def test_cancel_close_never_sends_market_where_market_orders_are_off(enabled, monkeypatch,
                                                                           px, action, order_type):
    """Review: a market close on a ticker like DJX pays ~2x fair. With market
    orders off it crosses at the live bid/ask, or — no quote — is left for a
    human rather than sent at market."""
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}],
                         order_status={"status": "filled", "exec_quantity": 2.0})
    await _place_entry(monkeypatch, client)

    async def _resolve_uid(uid):
        return "tradier", client, "TEST123"

    async def _price(client, symbol, legs):
        return px
    monkeypatch.setattr(troute, "resolve_client_for_uid", _resolve_uid)
    monkeypatch.setattr(troute.tcfg, "market_orders_allowed", lambda t: False)
    monkeypatch.setattr(troute, "_package_price", _price)

    r = await reflex_signal(_cancel_payload(), FakeRequest(client))
    result = r["results"][0]
    assert result["action"] == action
    real_orders = [p for p in client.placed if "_modify" not in p]
    assert all(p.get("type") != "market" for p in real_orders)
    if order_type:
        assert real_orders[-1]["type"] == "limit" and real_orders[-1]["tag"].startswith("torqueCancelLmt")
    else:
        assert len(real_orders) == 1 and "manually" in result["reason"]


async def test_cancel_close_in_the_extended_session_crosses_with_a_limit(enabled, monkeypatch):
    """The broker refuses market orders outside the regular session, so the
    cancel-signal unwind crosses at the live bid/ask instead."""
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}],
                         order_status={"status": "filled", "exec_quantity": 2.0})
    await _place_entry(monkeypatch, client)

    async def _resolve_uid(uid):
        return "tradier", client, "TEST123"

    async def _price(client, symbol, legs):
        return {"complete": True, "net_bid": 1.00, "net_ask": 1.10, "abs_mid": 1.05}

    async def _ext(client):
        return True
    monkeypatch.setattr(troute, "resolve_client_for_uid", _resolve_uid)
    monkeypatch.setattr(troute, "_package_price", _price)
    monkeypatch.setattr(troute, "_in_extended_session", _ext)

    r = await reflex_signal(_cancel_payload(), FakeRequest(client))
    real_orders = [p for p in client.placed if "_modify" not in p]
    assert all(p.get("type") != "market" for p in real_orders)
    assert real_orders[-1]["type"] == "limit" and real_orders[-1]["tag"].startswith("torqueCancelLmt")
    assert r["results"][0]["action"] != "needs_attention"


async def test_cancel_still_processed_when_reflex_is_off_for_the_ticker(enabled, monkeypatch):
    """Switching a ticker's Reflex off must never block unwinding an order a
    signal already placed."""
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}],
                         order_status={"status": "open"})
    await _place_entry(monkeypatch, client)
    async def _resolve_uid(uid):
        return "tradier", client, "TEST123"
    monkeypatch.setattr(troute, "resolve_client_for_uid", _resolve_uid)
    for t in list(troute.tcfg._SETUP):
        troute.tcfg._SETUP[t] = {**troute.tcfg._SETUP[t], "reflex_enabled": False}
    r = await reflex_signal(_cancel_payload(), FakeRequest(client))
    assert "Reflex signals are off" not in str(r.get("reason"))
    assert r.get("results"), r                   # the cancel reached the accounts it fanned out to
