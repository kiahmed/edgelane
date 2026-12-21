"""Torque news-signal ingestion (facades-news-reactor webhook).

See docs/torque_spec.md 'News-signal ingestion' and the sibling repo's
docs/torque-integration-proposal.md.
"""
from __future__ import annotations

import time

import pytest

from app.routes import torque as troute
from app.routes.torque import ReflexSignalPayload, reflex_signal
from app import torque_config as tcfg

from .conftest import FakeTradier, FakeRequest


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _payload(**kw):
    base = dict(
        # NDX matches FakeTradier's default synthetic chain (root NDXP, spot
        # 22000) so strikes actually resolve without a custom chain fixture.
        source_event_id="evt-1", headline="Fed signals pause", category="economic",
        symbol="NDX", direction="bullish", sentiment="bullish", confidence=0.8,
        rationale="test", tradier_confirmation={"symbol": "SPY", "samples": 3, "agreed": True, "lean": "call"},
        generated_at=_now_iso(),
    )
    base.update(kw)
    return ReflexSignalPayload(**base)


@pytest.fixture
def enabled(monkeypatch):
    """Flip the feature on for this test, restored automatically after.
    Settings is a frozen pydantic model, so this patches get_settings()
    itself to return a modified copy rather than mutating the singleton."""
    s = troute.get_settings().model_copy(update={
        "accept_reflex_signals": True,
        # hermetic: never inherit DEVMODE/sandbox from the local config file
        "devmode": False, "tradier_env": "production",
        "reflex_signal_quantity": 2,
    })
    monkeypatch.setattr(troute, "get_settings", lambda: s)
    return s


def _mock_qualified_uids(monkeypatch, uids):
    """Which accounts get fanned out to is now a live Supabase query
    (get_users_with_tool), not a static allowlist — see news_signal's own
    docstring. Per-account entitlement (get_user_tools, checked separately
    inside _place_reflex_signal_for_uid) still needs its own mock in tests that
    exercise it."""
    async def _q(tool):
        return list(uids)
    monkeypatch.setattr(troute.supabase_admin, "get_users_with_tool", _q)


@pytest.fixture(autouse=True)
def _qualified_uids(monkeypatch):
    _mock_qualified_uids(monkeypatch, ["op-uid-1"])


@pytest.fixture(autouse=True)
def _reset_rate_cap():
    """_REFLEX_SIGNAL_RATE is a module-level counter (by design — it must
    persist across requests, not reset per-request); reset it here so one
    test's calls don't count against another's cap budget."""
    troute._REFLEX_SIGNAL_RATE.update(window_start=0.0, count=0)
    yield
    troute._REFLEX_SIGNAL_RATE.update(window_start=0.0, count=0)


@pytest.fixture(autouse=True)
def _fast_clock(monkeypatch):
    async def _open(request):
        return {"market_state": "REGULAR", "open": True}
    monkeypatch.setattr(troute, "torque_clock", _open)


@pytest.fixture(autouse=True)
def _idempotency_store(monkeypatch):
    """Real claim_reflex_signal/insert_torque_order hit Supabase over the
    network — replace with an in-memory stand-in so tests never depend on
    (or accidentally hit) a real project. `seen` is exposed on the fixture
    object so a test can pre-seed it or inspect it directly."""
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

    monkeypatch.setattr(troute.supabase_admin, "claim_reflex_signal", _claim)
    outcomes = {}

    async def _outcome(source_event_id, outcome, reason):
        outcomes[source_event_id] = (outcome, reason)
        return True
    monkeypatch.setattr(troute.supabase_admin, "record_reflex_signal_outcome", _outcome)
    monkeypatch.setattr(troute.supabase_admin, "insert_torque_order", _insert_order)

    # _checkpoint_watcher fires a fire-and-forget asyncio.create_task for any
    # per_user watcher — without this, that task would make a REAL network
    # call to whatever Supabase project the local config happens to point at,
    # unpredictably depending on event-loop timing. Mock it closed here too.
    checkpoints = []

    async def _upsert_watcher(row):
        checkpoints.append(row)
        return True
    monkeypatch.setattr(troute.supabase_admin, "upsert_torque_watcher", _upsert_watcher)

    ns = type("NS", (), {"seen": seen, "inserted": inserted, "checkpoints": checkpoints})()
    return ns


async def test_disabled_by_default_drops_without_placing(monkeypatch):
    # Explicit, not ambient — don't rely on whatever the real local config
    # file happens to have the flag set to.
    s = troute.get_settings().model_copy(update={"accept_reflex_signals": False})
    monkeypatch.setattr(troute, "get_settings", lambda: s)
    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r == {"ok": True, "accepted": False, "reason": "ACCEPT_REFLEX_SIGNALS is off"}
    assert client.placed == []


async def test_unrecognized_direction_is_dropped(enabled):
    client = FakeTradier()
    r = await reflex_signal(_payload(direction="sideways"), FakeRequest(client))
    assert r["accepted"] is False and "direction" in r["reason"]
    assert client.placed == []


async def test_unconfigured_ticker_is_dropped(enabled):
    client = FakeTradier()
    r = await reflex_signal(_payload(symbol="ZZZZ"), FakeRequest(client))
    assert r["accepted"] is False and "ZZZZ" in r["reason"]
    assert client.placed == []


async def test_market_closed_defensive_check_drops(enabled, monkeypatch):
    async def _closed(request):
        return {"market_state": "CLOSED", "open": False}
    monkeypatch.setattr(troute, "torque_clock", _closed)
    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and "closed" in r["reason"]
    assert client.placed == []


async def test_no_qualified_accounts_is_dropped(enabled, monkeypatch):
    _mock_qualified_uids(monkeypatch, [])
    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and "news-reactor" in r["reason"]
    assert client.placed == []


async def test_operator_missing_torque_tool_is_dropped(enabled, monkeypatch):
    async def _tools(uid):
        return ["news-reactor"]   # has the news entitlement but not torque itself
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)
    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False
    assert len(r["results"]) == 1 and r["results"][0]["accepted"] is False
    assert "torque" in r["results"][0]["reason"]
    assert client.placed == []


async def test_operator_missing_news_reactor_tool_is_dropped(enabled, monkeypatch):
    async def _tools(uid):
        return ["torque"]        # can use Torque, but never opted into news-reactor
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)
    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False
    assert "news-reactor" in r["results"][0]["reason"]
    assert client.placed == []


async def test_operator_with_no_broker_connection_is_dropped_not_errored(enabled, monkeypatch):
    """resolve_broker raises 403 for a supabase user with no active broker
    connection — must surface as a graceful accepted:false, not an exception,
    and never fall back to the house account for execution."""
    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)

    from fastapi import HTTPException
    async def _no_broker(request, user):
        raise HTTPException(403, "No active brokerage connection for your account.")
    monkeypatch.setattr(troute, "resolve_broker", _no_broker)

    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False
    assert "brokerage" in r["results"][0]["reason"]
    assert client.placed == []


async def test_two_qualified_accounts_both_get_the_order_from_one_post(enabled, monkeypatch):
    """The sender posts once; Torque fans out to every qualified account —
    not the other way around. One account with no broker must not block a
    second account that has one."""
    _mock_qualified_uids(monkeypatch, ["op-uid-1", "op-uid-2"])

    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)

    from fastapi import HTTPException
    client2 = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    async def _fake_resolve(request, user):
        if user["id"] == "op-uid-1":
            raise HTTPException(403, "No active brokerage connection for your account.")
        return "tradier", client2, "TEST456", True
    monkeypatch.setattr(troute, "resolve_broker", _fake_resolve)

    client = FakeTradier()   # the house client used for the shared build/price step
    r = await reflex_signal(_payload(direction="bullish", symbol="NDX"), FakeRequest(client))

    assert r["accepted"] is True
    assert len(r["results"]) == 2
    by_uid = {x["uid"]: x for x in r["results"]}
    assert by_uid["op-uid-1"]["accepted"] is False and "brokerage" in by_uid["op-uid-1"]["reason"]
    assert by_uid["op-uid-2"]["accepted"] is True
    assert len(client2.placed) == 1   # op-uid-2's own connection is what actually got the order


async def test_spread_too_wide_is_dropped(enabled, monkeypatch):
    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)

    def _wide_price(legs, px_map):
        return {"complete": True, "net_bid": 0.05, "net_ask": 6.00, "abs_mid": 3.00}
    monkeypatch.setattr(troute.teng, "price_structure", _wide_price)

    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and "spread too wide" in r["reason"]
    assert client.placed == []


async def test_bullish_signal_places_a_long_call_with_stop_and_news_tag(enabled, monkeypatch):
    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)

    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])

    async def _fake_resolve(request, user):
        assert user == {"id": "op-uid-1", "auth": "supabase"}   # acts as the resolved operator
        return "tradier", client, "TEST123", True
    monkeypatch.setattr(troute, "resolve_broker", _fake_resolve)

    r = await reflex_signal(_payload(direction="bullish", symbol="NDX"), FakeRequest(client))

    assert r["accepted"] is True
    assert r["symbol"] == "NDX" and r["strategy"] == "long_call"
    assert r["stop_loss_pct"] == tcfg.stop_loss_default("SPY") or tcfg.DEFAULT_STOP_LOSS_PCT
    assert len(client.placed) == 1
    entry = client.placed[0]
    assert entry["class"] == "otoco"                    # native bracket: TP + SL both broker-held
    assert entry["quantity[0]"] == "2"                  # reflex_signal_quantity from the `enabled` fixture
    assert entry["tag"].startswith("torqueNews")        # distinguishable from a normal UI-placed order


async def test_bearish_signal_places_a_long_put(enabled, monkeypatch):
    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)

    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])

    async def _fake_resolve(request, user):
        return "tradier", client, "TEST123", True
    monkeypatch.setattr(troute, "resolve_broker", _fake_resolve)

    r = await reflex_signal(_payload(direction="bearish", symbol="NDX"), FakeRequest(client))
    assert r["accepted"] is True and r["strategy"] == "long_put"


# ── idempotency, fail-closed clock, rate cap ────────────────────────────────
async def test_replay_of_the_same_source_event_id_does_not_place_twice(enabled, monkeypatch):
    """The legitimate sender's own retry, or a captured-and-replayed request
    within the signature's timestamp window, must never place a second order.
    claim_reflex_signal is Supabase-backed in production; the autouse
    _idempotency_store fixture stands in for it here with the same
    claim-once semantics."""
    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)

    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])

    async def _fake_resolve(request, user):
        return "tradier", client, "TEST123", True
    monkeypatch.setattr(troute, "resolve_broker", _fake_resolve)

    req = FakeRequest(client)
    payload = _payload(source_event_id="evt-replay-1")
    r1 = await reflex_signal(payload, req)
    r2 = await reflex_signal(payload, req)   # identical event, same request

    assert r1["accepted"] is True
    assert r2["accepted"] is False and "duplicate" in r2["reason"]
    assert len(client.placed) == 1   # only the first call ever placed anything


async def test_claim_failure_drops_rather_than_risk_a_double_place(enabled, monkeypatch):
    """claim_reflex_signal returning False for ANY reason (real duplicate,
    Supabase misconfigured, a transient error) must block placement the same
    way — refuse to guess, never place without confirmed replay protection."""
    async def _always_false(source_event_id, row=None):
        return False
    monkeypatch.setattr(troute.supabase_admin, "claim_reflex_signal", _always_false)
    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and "duplicate" in r["reason"]
    assert client.placed == []


async def test_market_clock_failure_fails_closed_not_open(enabled, monkeypatch):
    """An unattended trader must never act on an uncertain market-open read —
    a calendar-fetch exception must drop the signal, not proceed as if open."""
    async def _boom(request):
        raise RuntimeError("calendar fetch failed")
    monkeypatch.setattr(troute, "torque_clock", _boom)

    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and "market" in r["reason"]
    assert client.placed == []


async def test_market_open_unknown_fails_closed(enabled, monkeypatch):
    async def _unknown(request):
        return {"market_state": None, "open": None}
    monkeypatch.setattr(troute, "torque_clock", _unknown)

    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and "market" in r["reason"]


async def test_rate_cap_blocks_after_the_configured_limit(enabled, monkeypatch):
    s = troute.get_settings().model_copy(update={"reflex_signal_max_per_window": 2})
    monkeypatch.setattr(troute, "get_settings", lambda: s)

    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)

    results = []
    for i in range(3):
        client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])

        async def _fake_resolve(request, user, _c=client):
            return "tradier", _c, "TEST123", True
        monkeypatch.setattr(troute, "resolve_broker", _fake_resolve)
        troute._RECENT_ENTRIES.clear()         # this test is about the rate cap, not duplicates
        r = await reflex_signal(_payload(source_event_id=f"evt-rate-{i}"), FakeRequest(client))
        results.append(r["accepted"])

    assert results == [True, True, False]   # third call in the same window is capped


# ── staleness (generated_at) + full-payload signal log ──────────────────────
def _iso_ago(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds))


def _capture_outcomes(monkeypatch):
    seen = {}

    async def _outcome(source_event_id, outcome, reason):
        seen[source_event_id] = (outcome, reason)
        return True
    monkeypatch.setattr(troute.supabase_admin, "record_reflex_signal_outcome", _outcome)
    return seen


async def test_entry_older_than_max_age_is_dropped_and_never_placed(enabled, monkeypatch):
    outcomes = _capture_outcomes(monkeypatch)
    client = FakeTradier()
    r = await reflex_signal(_payload(generated_at=_iso_ago(enabled.reflex_signal_max_age_sec + 30)),
                          FakeRequest(client))
    assert r["accepted"] is False and "stale signal" in r["reason"]
    assert client.placed == []
    assert outcomes["evt-1"][0] == "dropped" and "stale" in outcomes["evt-1"][1]


async def test_entry_just_inside_max_age_is_not_treated_as_stale(enabled, monkeypatch):
    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])

    async def _fake_resolve(request, user):
        return "tradier", client, "TEST123", True
    monkeypatch.setattr(troute, "resolve_broker", _fake_resolve)
    outcomes = _capture_outcomes(monkeypatch)
    r = await reflex_signal(_payload(generated_at=_iso_ago(enabled.reflex_signal_max_age_sec - 30)),
                          FakeRequest(client))
    assert r["accepted"] is True
    assert outcomes["evt-1"] == ("placed", None)


async def test_entry_with_missing_generated_at_is_dropped(enabled):
    client = FakeTradier()
    r = await reflex_signal(_payload(generated_at=None), FakeRequest(client))
    assert r["accepted"] is False and "unknown age" in r["reason"]
    assert client.placed == []


async def test_entry_with_unparseable_generated_at_is_dropped(enabled):
    r = await reflex_signal(_payload(generated_at="yesterday-ish"), FakeRequest(FakeTradier()))
    assert r["accepted"] is False and "unknown age" in r["reason"]


async def test_entry_generated_far_in_the_future_is_dropped(enabled):
    r = await reflex_signal(_payload(generated_at=_iso_ago(-3600)), FakeRequest(FakeTradier()))
    assert r["accepted"] is False and "in the future" in r["reason"]


async def test_stale_cancel_is_still_processed_not_dropped(enabled, monkeypatch):
    """Unwinding late is still risk-reducing — the age limit is entry-only."""
    async def _by_event(eid):
        return []
    monkeypatch.setattr(troute.supabase_admin, "get_torque_orders_by_event", _by_event)
    r = await reflex_signal(ReflexSignalPayload(
        source_event_id="evt-1-cancel", headline="x", symbol="NDX", state="cancel",
        cancels_event_id="evt-1", generated_at=_iso_ago(3600)), FakeRequest(FakeTradier()))
    assert "stale" not in (r.get("reason") or "")
    assert "no orders on file" in r["reason"]   # reached the cancel handler itself


async def test_claim_carries_the_full_payload_in_the_same_insert(enabled, monkeypatch):
    rows = {}

    async def _claim(source_event_id, row=None):
        rows[source_event_id] = row
        return True
    monkeypatch.setattr(troute.supabase_admin, "claim_reflex_signal", _claim)
    gen = _iso_ago(10)
    await reflex_signal(_payload(direction="bearish", generated_at=gen), FakeRequest(FakeTradier()))
    row = rows["evt-1"]
    assert row["symbol"] == "NDX" and row["direction"] == "bearish"
    assert row["payload"]["headline"] == "Fed signals pause"
    assert row["payload"]["generated_at"] == gen
    assert row["generated_at"] is not None


async def test_unparseable_generated_at_is_kept_in_payload_but_not_the_typed_column(enabled, monkeypatch):
    """A bad timestamp must never break the claim insert (that would drop the
    signal as a false "duplicate") — the raw value survives in payload."""
    rows = {}

    async def _claim(source_event_id, row=None):
        rows[source_event_id] = row
        return True
    monkeypatch.setattr(troute.supabase_admin, "claim_reflex_signal", _claim)
    await reflex_signal(_payload(generated_at="garbage"), FakeRequest(FakeTradier()))
    assert rows["evt-1"]["generated_at"] is None
    assert rows["evt-1"]["payload"]["generated_at"] == "garbage"


async def test_duplicate_never_overwrites_the_original_outcome(enabled, monkeypatch):
    outcomes = _capture_outcomes(monkeypatch)

    async def _dup(source_event_id, row=None):
        return False
    monkeypatch.setattr(troute.supabase_admin, "claim_reflex_signal", _dup)
    r = await reflex_signal(_payload(), FakeRequest(FakeTradier()))
    assert "duplicate" in r["reason"]
    assert outcomes == {}


async def test_news_reactor_real_payload_shapes_parse(enabled):
    """The exact shapes facades-news-reactor sends (no confidence; state=
    confirmed / cancel)."""
    ReflexSignalPayload(**{"source_event_id": "nr-9779493-97df2d09",
                         "headline": "Senior Iranian Official: ...", "symbol": "SPY",
                         "state": "confirmed", "direction": "bearish",
                         "sentiment": "very_bearish", "generated_at": "2026-09-25T16:34:38.000Z"})
    ReflexSignalPayload(**{"source_event_id": "nr-9779493-b1d1b4ff-cancel",
                         "headline": "Senior Iranian Official: ...", "symbol": "SPY",
                         "state": "cancel", "cancels_event_id": "nr-9779493-b1d1b4ff",
                         "generated_at": "2026-09-25T16:36:13.000Z"})
    assert troute._parse_generated_at("2026-09-25T16:34:38.000Z") is not None


# ── out-of-hours in DEVMODE: sandbox accounts only ─────────────────────────
@pytest.fixture
def sandbox_override(enabled, monkeypatch):
    s = enabled.model_copy(update={"devmode": True})
    monkeypatch.setattr(troute, "get_settings", lambda: s)

    async def _closed(request):
        return {"market_state": "CLOSED", "open": False}
    monkeypatch.setattr(troute, "torque_clock", _closed)
    return s


def _two_accounts(monkeypatch, envs):
    """envs: {uid: tradier_env}; each uid gets its own FakeTradier."""
    _mock_qualified_uids(monkeypatch, list(envs))

    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)

    async def _cfg(uid, config_id=None):
        return {"broker": "tradier", "tradier_env": envs[uid], "tradier_token": "t"}
    monkeypatch.setattr(troute.supabase_admin, "get_broker_config", _cfg)
    clients = {uid: FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}]) for uid in envs}

    async def _resolve(request, user):
        return "tradier", clients[user["id"]], "ACC", True
    monkeypatch.setattr(troute, "resolve_broker", _resolve)
    return clients


async def test_production_mode_market_closed_still_drops_everything(enabled, monkeypatch):
    s = enabled.model_copy(update={"devmode": False, "tradier_env": "production"})
    monkeypatch.setattr(troute, "get_settings", lambda: s)
    async def _closed(request):
        return {"market_state": "CLOSED", "open": False}
    monkeypatch.setattr(troute, "torque_clock", _closed)
    clients = _two_accounts(monkeypatch, {"sbx": "sandbox", "prod": "production"})
    r = await reflex_signal(_payload(), FakeRequest(FakeTradier()))
    assert r["accepted"] is False and "market is closed" in r["reason"]
    assert all(c.placed == [] for c in clients.values())


async def test_override_on_market_closed_trades_sandbox_only(sandbox_override, monkeypatch):
    clients = _two_accounts(monkeypatch, {"sbx": "sandbox", "prod": "production"})
    r = await reflex_signal(_payload(), FakeRequest(FakeTradier()))
    assert r["accepted"] is True and r["test_mode"]
    by = {x["uid"]: x for x in r["results"]}
    assert by["sbx"]["accepted"] is True and len(clients["sbx"].placed) == 1
    assert by["prod"]["accepted"] is False and "sandbox" in by["prod"]["reason"]
    assert clients["prod"].placed == []          # real money never touched out of hours


async def test_override_on_but_market_open_behaves_normally(sandbox_override, monkeypatch):
    async def _open(request):
        return {"market_state": "REGULAR", "open": True}
    monkeypatch.setattr(troute, "torque_clock", _open)
    clients = _two_accounts(monkeypatch, {"sbx": "sandbox", "prod": "production"})
    r = await reflex_signal(_payload(), FakeRequest(FakeTradier()))
    assert "test_mode" not in r
    assert len(clients["prod"].placed) == 1 and len(clients["sbx"].placed) == 1


async def test_is_sandbox_account_fails_closed(monkeypatch):
    async def _cfg(uid, config_id=None):
        return {"webull": {"broker": "webull", "webull_env": "sandbox"},
                "prod": {"broker": "tradier", "tradier_env": "production"},
                "none": None}.get(uid) if uid != "boom" else (_ for _ in ()).throw(RuntimeError("x"))
    monkeypatch.setattr(troute.supabase_admin, "get_broker_config", _cfg)
    for uid in ("webull", "prod", "none", "boom"):
        assert await troute._is_sandbox_account(uid) is False


async def test_cancel_override_on_market_closed_unwinds_sandbox_only(sandbox_override, monkeypatch):
    sbx = FakeTradier(order_status={"status": "open", "exec_quantity": 0.0})
    sbx.base_url = "https://sandbox.tradier.com"
    prod = FakeTradier(order_status={"status": "open", "exec_quantity": 0.0})
    prod.base_url = "https://api.tradier.com"
    rows = [
        {"uid": "sbx", "entry_order_id": "1", "symbol": "NDX", "strategy": "long_call", "quantity": 1,
         "is_single": True, "entry_type": "debit", "legs": [{"symbol": "X1", "action": "buy_to_open", "quantity": 1}]},
        {"uid": "prod", "entry_order_id": "2", "symbol": "NDX", "strategy": "long_call", "quantity": 1,
         "is_single": True, "entry_type": "debit", "legs": [{"symbol": "X1", "action": "buy_to_open", "quantity": 1}]},
    ]

    async def _by_event(eid):
        return rows
    monkeypatch.setattr(troute.supabase_admin, "get_torque_orders_by_event", _by_event)

    async def _resolve_uid(uid):
        return "tradier", {"sbx": sbx, "prod": prod}[uid], "ACC"
    monkeypatch.setattr(troute, "resolve_client_for_uid", _resolve_uid)
    r = await reflex_signal(ReflexSignalPayload(
        source_event_id="evt-1-cancel", headline="x", symbol="NDX", state="cancel",
        cancels_event_id="evt-1"), FakeRequest(FakeTradier()))
    by = {x["uid"]: x for x in r["results"]}
    assert by["sbx"]["action"] == "canceled"
    assert by["prod"]["action"] == "skipped" and "sandbox" in by["prod"]["reason"]
    assert prod._order_status_by_id == {}         # never cancelled
    troute._SUPERSEDED.clear()


# ── Torque trading window: regular + extended session ────────────────────────
def _ext_clock(monkeypatch, *, session, tickers=("NDX",)):
    async def _clock(request):
        return {"market_state": "PRE", "open": False, "session": session,
                "extended_tickers": list(tickers)}
    monkeypatch.setattr(troute, "torque_clock", _clock)


async def test_extended_session_listed_ticker_trades_in_production(enabled, monkeypatch):
    _ext_clock(monkeypatch, session="extended")
    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    async def _resolve(request, user):
        return "tradier", client, "TEST123", True
    monkeypatch.setattr(troute, "resolve_broker", _resolve)
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is True and "test_mode" not in r
    assert len(client.placed) == 1              # production account, real order


async def test_extended_session_unlisted_ticker_is_rejected(enabled, monkeypatch):
    _ext_clock(monkeypatch, session="extended", tickers=("SPY",))
    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and "extended hours" in r["reason"]
    assert client.placed == []


async def test_outside_trading_window_drops(enabled, monkeypatch):
    _ext_clock(monkeypatch, session="closed")
    client = FakeTradier()
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and "market is closed" in r["reason"]
    assert client.placed == []


def _fix_now(monkeypatch, hhmm):
    from datetime import datetime as _dt
    h, m = (int(x) for x in hhmm.split(":"))
    fixed = _dt(2026, 11, 17, h, m, tzinfo=troute._NY_TZ)

    class _FixedDT(_dt):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)
    monkeypatch.setattr(troute, "datetime", _FixedDT)


@pytest.mark.parametrize("hhmm,close,expected", [
    ("07:29", "16:00", "closed"), ("07:30", "16:00", "extended"),
    ("09:27", "16:00", "extended"),            # the broker's 09:25-09:30 pause is inside the window
    ("12:00", "16:00", "regular"),
    ("16:00", "16:00", "extended"), ("16:14", "16:00", "extended"), ("16:15", "16:00", "closed"),
    ("13:14", "13:00", "extended"), ("13:15", "13:00", "closed"),    # early close -> 13:15
    ("16:05", "13:00", "closed"),
])
async def test_torque_session_windows(monkeypatch, hhmm, close, expected):
    _fix_now(monkeypatch, hhmm)
    async def _state(client):
        return ("REGULAR", True) if expected == "regular" else ("PRE", False)
    monkeypatch.setattr(troute, "_tradier_market_state", _state)
    async def _days(client):
        return {"2026-11-17": {"date": "2026-11-17", "status": "open",
                               "open": {"start": "09:30", "end": close}}}
    monkeypatch.setattr(troute, "_tradier_calendar_days", _days)
    async def _hours():
        return ("07:30", "16:15"), frozenset({"SPY"})
    monkeypatch.setattr(troute, "torque_hours", _hours)
    assert (await troute._torque_session(None))[2] == expected


async def test_torque_session_holiday_is_closed(monkeypatch):
    _fix_now(monkeypatch, "08:00")
    async def _state(client):
        return "CLOSED", False
    monkeypatch.setattr(troute, "_tradier_market_state", _state)
    async def _days(client):
        return {"2026-11-17": {"date": "2026-11-17", "status": "closed"}}
    monkeypatch.setattr(troute, "_tradier_calendar_days", _days)
    assert (await troute._torque_session(None))[2] == "closed"


@pytest.mark.parametrize("db_hours,db_tickers,want_hours,want_has", [
    ("08:00-16:10", "TSLA,NVDA", ("08:00", "16:10"), "TSLA"),     # DB wins
    ("garbage", None, ("07:30", "16:15"), "SPY"),                 # malformed/missing -> config
])
async def test_torque_hours_db_then_config(monkeypatch, db_hours, db_tickers, want_hours, want_has):
    troute._HOURS_CACHE.update(t=0.0, hours=None, tickers=None)
    s = troute.get_settings().model_copy(update={
        "torque_trading_hours": "07:30-16:15", "torque_extended_hours_tickers": "SPY,QQQ"})
    monkeypatch.setattr(troute, "get_settings", lambda: s)
    async def _cfg(key):
        return {"torque_trading_hours": db_hours, "torque_extended_hours_tickers": db_tickers}[key]
    monkeypatch.setattr(troute.supabase_admin, "get_app_config", _cfg)
    hours, tickers = await troute.torque_hours()
    troute._HOURS_CACHE.update(t=0.0, hours=None, tickers=None)
    assert hours == want_hours and want_has in tickers


async def test_torque_hours_db_error_falls_back_to_config(monkeypatch):
    troute._HOURS_CACHE.update(t=0.0, hours=None, tickers=None)
    async def _boom(key):
        raise RuntimeError("supabase down")
    monkeypatch.setattr(troute.supabase_admin, "get_app_config", _boom)
    hours, tickers = await troute.torque_hours()
    troute._HOURS_CACHE.update(t=0.0, hours=None, tickers=None)
    assert hours == troute._parse_hours(troute.get_settings().torque_trading_hours)
    assert tickers


# ── Reflex exit levels come from torque_tickers_setup, else code defaults ────
def _place_one(monkeypatch):
    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    async def _resolve(request, user):
        return "tradier", client, "TEST123", True
    monkeypatch.setattr(troute, "resolve_broker", _resolve)
    return client


async def test_reflex_tp_and_sl_come_from_the_ticker_row(enabled, monkeypatch):
    tcfg._SETUP["NDX"] = {**tcfg._SETUP["NDX"], "stop_loss_default": 40, "close_target_default": 55}
    _place_one(monkeypatch)
    r = await reflex_signal(_payload(), FakeRequest(FakeTradier()))
    assert r["accepted"] is True
    assert r["stop_loss_pct"] == 40 and r["close_target_pct"] == 55


async def test_reflex_tp_and_sl_default_when_the_row_has_none(enabled, monkeypatch):
    tcfg._SETUP["NDX"] = {**tcfg._SETUP["NDX"], "stop_loss_default": None, "close_target_default": None}
    _place_one(monkeypatch)
    r = await reflex_signal(_payload(), FakeRequest(FakeTradier()))
    assert r["stop_loss_pct"] == tcfg.DEFAULT_STOP_LOSS_PCT
    assert r["close_target_pct"] == tcfg.DEFAULT_CLOSE_TARGET_PCT


@pytest.mark.parametrize("stop,target", [(150, 900), (0, 0), (-5, -1)])
def test_reflex_exit_pcts_out_of_range_fall_back(stop, target):
    tcfg._SETUP["NDX"] = {**tcfg._SETUP["NDX"], "stop_loss_default": stop, "close_target_default": target}
    assert troute._reflex_signal_exit_pcts("NDX") == (tcfg.DEFAULT_STOP_LOSS_PCT, tcfg.DEFAULT_CLOSE_TARGET_PCT)


async def test_reflex_ignores_the_pages_saved_stop_setting(enabled, monkeypatch):
    """The Torque page's per-account stop toggle/% (torque_sl_settings) never
    reaches a Reflex entry — only the ticker row does."""
    tcfg._SETUP["NDX"] = {**tcfg._SETUP["NDX"], "stop_loss_default": 40, "close_target_default": 55}
    async def _saved(key):
        return [{"ticker": "NDX", "enabled": False, "pct": 10}]
    monkeypatch.setattr(troute.supabase_admin, "get_sl_settings", _saved)
    _place_one(monkeypatch)
    r = await reflex_signal(_payload(), FakeRequest(FakeTradier()))
    assert r["stop_loss_pct"] == 40 and r["close_target_pct"] == 55


# ── per-ticker Reflex on/off (torque_tickers_setup.reflex_enabled) ──────────
async def test_reflex_off_for_the_ticker_drops_the_entry(enabled, monkeypatch):
    tcfg._SETUP["NDX"] = {**tcfg._SETUP["NDX"], "reflex_enabled": False}
    client = _place_one(monkeypatch)
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and r["reason"] == "Reflex signals are off for NDX"
    assert client.placed == []


async def test_reflex_on_by_default_and_other_tickers_unaffected(enabled, monkeypatch):
    tcfg._SETUP["SPY"] = {**tcfg._SETUP["SPY"], "reflex_enabled": False}
    row = dict(tcfg._SETUP["NDX"]); row.pop("reflex_enabled", None)
    tcfg._SETUP["NDX"] = row
    assert tcfg.reflex_enabled("NDX") is True
    _place_one(monkeypatch)
    r = await reflex_signal(_payload(), FakeRequest(FakeTradier()))
    assert r["accepted"] is True


async def test_global_switch_wins_over_reflex_enabled(monkeypatch):
    s = troute.get_settings().model_copy(update={"accept_reflex_signals": False})
    monkeypatch.setattr(troute, "get_settings", lambda: s)
    r = await reflex_signal(_payload(), FakeRequest(FakeTradier()))
    assert r["accepted"] is False and "ACCEPT_REFLEX_SIGNALS" in r["reason"]


def test_reflex_enabled_seed_rows_default_true():
    assert all(tcfg.reflex_enabled(t) for t in tcfg.tickers())


async def test_refused_ticker_does_not_use_up_the_rate_cap(enabled, monkeypatch):
    s = enabled.model_copy(update={"reflex_signal_max_per_window": 1})
    monkeypatch.setattr(troute, "get_settings", lambda: s)
    tcfg._SETUP["SPY"] = {**tcfg._SETUP["SPY"], "reflex_enabled": False}
    for i in range(3):
        r = await reflex_signal(_payload(source_event_id=f"off-{i}", symbol="SPY"), FakeRequest(FakeTradier()))
        assert r["reason"] == "Reflex signals are off for SPY"
    _place_one(monkeypatch)
    r = await reflex_signal(_payload(source_event_id="on-1"), FakeRequest(FakeTradier()))
    assert r["accepted"] is True                 # the cap is still available for NDX


# ── state routing: "active" nudges are logged, unknown states never trade ───
async def test_active_nudge_for_a_placed_entry_is_logged_not_traded(enabled, monkeypatch):
    async def _rows(eid):
        return [{"source_event_id": eid, "order_id": "1"}]
    monkeypatch.setattr(troute.supabase_admin, "get_torque_orders_by_event", _rows)
    client = FakeTradier()
    r = await reflex_signal(_payload(source_event_id="nr-1-active1", state="active", refers_to_event_id="nr-1",
                                   trend="building", since_entry={"seconds": 49, "move_bps": 9.5}),
                          FakeRequest(client))
    assert r["accepted"] is True and r["action"] == "logged" and client.placed == []


async def test_active_nudge_for_an_unknown_entry_is_ignored(enabled, monkeypatch):
    async def _none(eid):
        return []
    monkeypatch.setattr(troute.supabase_admin, "get_torque_orders_by_event", _none)
    client = FakeTradier()
    r = await reflex_signal(_payload(source_event_id="nr-9-active1", state="active", refers_to_event_id="nr-9",
                                   trend="fading"), FakeRequest(client))
    assert r["accepted"] is False and "no order for nr-9" in r["reason"] and client.placed == []


async def test_unknown_state_is_never_an_entry(enabled):
    client = FakeTradier()
    r = await reflex_signal(_payload(state="whatever"), FakeRequest(client))
    assert r["accepted"] is False and "unknown state" in r["reason"] and client.placed == []


def test_strength_block_is_kept_in_the_stored_payload():
    p = _payload(strength={"level": "strong", "confidence": 0.82, "brains_agree": True,
                           "confirm_move_bps": 11.5, "confirm_volume_ratio": 3.4,
                           "seconds_since_news": 42, "source": "brain"})
    row = troute._signal_log_row(p)
    assert row["payload"]["strength"]["level"] == "strong" and row["payload"]["strength"]["confidence"] == 0.82


def test_price_context_block_is_kept_in_the_stored_payload():
    pc = {"symbol": "SMH", "price_3m_before_news": 427.30, "price_at_news": 431.41,
          "price_best_since_news": 431.60, "price_at_confirm": 430.92, "chase_bps": 85,
          "since_news_bps": -11, "off_best_bps": -16, "seconds_since_news": 53,
          "threshold_bps": 10.0, "noise_bps": 9.8, "vol_scale": 2.0}
    row = troute._signal_log_row(_payload(price_context=pc))
    assert row["payload"]["price_context"] == pc


def test_price_context_with_nulls_is_accepted():
    p = _payload(price_context={"symbol": "SMH", "price_3m_before_news": None, "chase_bps": None})
    assert troute._signal_log_row(p)["payload"]["price_context"]["chase_bps"] is None
