"""News-signal order lifecycle after submission.

Covers what the first live sandbox run exposed: Tradier accepts a submission
and rejects it a moment later (so "submitted" != "placed"); a second signal on
the SAME contract is rejected because the first bracket's exit legs already
cover it (retried once on the next expiry as its own trade); Tradier drops the
tag on OTOCO brackets (signal orders are recognised by id instead); cancels
must never be rate-capped; and every signal order's status is kept in
torque_orders, including a cancel done by hand.
"""
from __future__ import annotations

import time

import pytest

from app.routes import torque as troute
from app.routes.torque import ReflexSignalPayload, reflex_signal, torque_cancel, torque_orders

from .conftest import FakeRequest, FakeTradier, raw_chain

CONFLICT = ("Sell order is for more shares than your current long position, please review "
            "current position quantity along with open orders for security. ")
DEV = {"id": "dev-local", "auth": "dev"}


def _payload(**kw):
    base = dict(source_event_id="evt-1", headline="h", symbol="NDX", direction="bullish",
                generated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    base.update(kw)
    return ReflexSignalPayload(**base)


class TwoExpiryTradier(FakeTradier):
    """Two listed expiries, each with its own chain (OCC symbols differ)."""
    def __init__(self, exps, **kw):
        super().__init__(exp=exps[0], **kw)
        self._exps = list(exps)

    async def option_expirations(self, symbol):
        return list(self._exps)

    async def options_chain(self, symbol, expiration, greeks=True):
        return raw_chain(self._spot, exp=expiration)


@pytest.fixture
def enabled(monkeypatch):
    s = troute.get_settings().model_copy(update={
        "accept_reflex_signals": True, "reflex_signal_quantity": 1,
        "devmode": False, "tradier_env": "production", "reflex_signal_max_per_window": 10})
    monkeypatch.setattr(troute, "get_settings", lambda: s)
    return s


@pytest.fixture(autouse=True)
def _world(monkeypatch):
    """One qualified account, market open, in-memory Supabase."""
    troute._REFLEX_SIGNAL_RATE.update(window_start=0.0, count=0)
    troute._SUPERSEDED.clear()
    db = type("DB", (), {})()
    db.seen, db.inserted, db.outcomes, db.status = set(), [], {}, {}

    async def _q(tool):
        return ["u1"]

    async def _tools(uid):
        return ["torque", "news-reactor"]

    async def _open(request):
        return {"open": True}

    async def _claim(eid, row=None):
        if eid in db.seen:
            return False
        db.seen.add(eid)
        return True

    async def _insert(row):
        db.inserted.append(row)
        return True

    async def _outcome(eid, outcome, reason):
        db.outcomes[eid] = (outcome, reason)
        return True

    async def _by_event(eid):
        return [r for r in db.inserted if r["source_event_id"] == eid]

    async def _status(oid, status, reason=None):
        db.status[str(oid)] = (status, reason)
        return True

    async def _noop(row):
        return True
    for name, fn in (("get_users_with_tool", _q), ("get_user_tools", _tools),
                     ("claim_reflex_signal", _claim), ("insert_torque_order", _insert),
                     ("record_reflex_signal_outcome", _outcome),
                     ("get_torque_orders_by_event", _by_event),
                     ("update_torque_order_status", _status), ("upsert_torque_watcher", _noop)):
        monkeypatch.setattr(troute.supabase_admin, name, fn)
    monkeypatch.setattr(troute, "torque_clock", _open)
    yield db
    troute._REFLEX_SIGNAL_RATE.update(window_start=0.0, count=0)
    troute._SUPERSEDED.clear()


def _broker(monkeypatch, client, statuses):
    """Route every per-account broker call to `client`; `statuses` maps an
    order id to the (status, reason) the post-submit confirmation reads."""
    async def _resolve(request, user):
        return "tradier", client, "ACC", True
    monkeypatch.setattr(troute, "resolve_broker", _resolve)

    async def _confirm(uid, oid):
        return statuses.get(str(oid), ("pending", None))
    monkeypatch.setattr(troute, "_confirm_entry_status", _confirm)


# ── submitted is not placed ─────────────────────────────────────────────────
async def test_broker_rejection_after_submit_is_reported_as_rejected(enabled, monkeypatch, _world):
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    _broker(monkeypatch, client, {"1": ("rejected", "insufficient buying power")})
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False
    assert r["results"][0]["rejected"] is True and "insufficient buying power" in r["reason"]
    assert _world.outcomes["evt-1"][0] == "rejected"
    row = _world.inserted[0]
    assert row["status"] == "rejected" and row["status_reason"] == "insufficient buying power"


async def test_immediate_rejection_is_not_reported_as_accepted(enabled, monkeypatch, _world):
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "rejected",
                                                     "reason_description": "bad"}}])
    _broker(monkeypatch, client, {})
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and r["results"][0]["rejected"] is True


async def test_live_order_records_status_and_expiration(enabled, monkeypatch, _world):
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    _broker(monkeypatch, client, {"1": ("pending", None)})
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is True
    row = _world.inserted[0]
    assert row["status"] == "pending" and row["attempt"] == 1 and row["expiration"]


# ── same-contract conflict → next expiry ────────────────────────────────────
async def test_same_contract_conflict_retries_once_on_the_next_expiry(enabled, monkeypatch, _world):
    client = TwoExpiryTradier(["2030-01-02", "2030-01-03"], place_responses=[
        {"order": {"id": 1, "status": "ok"}}, {"order": {"id": 2, "status": "ok"}}])
    _broker(monkeypatch, client, {"1": ("rejected", CONFLICT), "2": ("pending", None)})
    r = await reflex_signal(_payload(), FakeRequest(client))

    assert r["accepted"] is True
    res = r["results"][0]
    assert res["attempt"] == 2 and res["expiration"] == "2030-01-03"
    assert "long position" in res["retried_after"]
    first, retry = _world.inserted
    assert first["status"] == "rejected" and first["expiration"] == "2030-01-02"
    assert retry["attempt"] == 2 and retry["expiration"] == "2030-01-03"
    assert "300103" in retry["legs"][0]["symbol"]           # really a different contract
    assert first["legs"][0]["symbol"] != retry["legs"][0]["symbol"]
    assert _world.outcomes["evt-1"][0] == "placed"


async def test_cancel_after_a_retry_unwinds_the_retried_order(enabled, monkeypatch, _world):
    client = TwoExpiryTradier(["2030-01-02", "2030-01-03"], place_responses=[
        {"order": {"id": 1, "status": "ok"}}, {"order": {"id": 2, "status": "ok"}}],
        order_status_by_id={"1": {"status": "rejected"}, "2": {"status": "open", "exec_quantity": 0.0}})
    _broker(monkeypatch, client, {"1": ("rejected", CONFLICT), "2": ("pending", None)})
    await reflex_signal(_payload(), FakeRequest(client))

    async def _uid(uid):
        return "tradier", client, "ACC"
    monkeypatch.setattr(troute, "resolve_client_for_uid", _uid)
    r = await reflex_signal(ReflexSignalPayload(source_event_id="evt-1-cancel", headline="h",
                                            symbol="NDX", state="cancel", cancels_event_id="evt-1"),
                          FakeRequest(client))
    by_order = {x["entry_order_id"]: x["action"] for x in r["results"]}
    assert by_order["2"] == "canceled"                    # the live retried order was unwound
    assert client._order_status_by_id["2"]["status"] == "canceled"
    assert _world.status["2"][0] == "canceled"             # and recorded in torque_orders


async def test_conflict_with_no_later_expiry_stays_rejected(enabled, monkeypatch, _world):
    client = TwoExpiryTradier(["2030-01-02"], place_responses=[{"order": {"id": 1, "status": "ok"}}])
    _broker(monkeypatch, client, {"1": ("rejected", CONFLICT)})
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False
    assert "no usable next expiry" in r["results"][0]["reason"]
    assert len(_world.inserted) == 1


async def test_other_rejections_are_not_retried(enabled, monkeypatch, _world):
    client = TwoExpiryTradier(["2030-01-02", "2030-01-03"], place_responses=[
        {"order": {"id": 1, "status": "ok"}}])
    _broker(monkeypatch, client, {"1": ("rejected", "insufficient buying power")})
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and len([p for p in client.placed if "_modify" not in p]) == 1


def test_position_conflict_matches_tradiers_actual_message():
    assert troute._is_position_conflict(CONFLICT) is True
    assert troute._is_position_conflict("insufficient buying power") is False
    assert troute._is_position_conflict(None) is False


# ── cancels are never rate-capped ───────────────────────────────────────────
async def test_cancel_is_processed_even_when_the_rate_cap_is_exhausted(enabled, monkeypatch, _world):
    troute._REFLEX_SIGNAL_RATE.update(window_start=time.time(), count=enabled.reflex_signal_max_per_window)
    r = await reflex_signal(_payload(), FakeRequest(FakeTradier()))
    assert "rate cap" in r["reason"]                      # entries ARE capped
    r = await reflex_signal(ReflexSignalPayload(source_event_id="evt-9-cancel", headline="h",
                                            symbol="NDX", state="cancel", cancels_event_id="evt-9"),
                          FakeRequest(FakeTradier()))
    assert "rate cap" not in (r.get("reason") or "")      # cancels are not
    assert "no orders on file" in r["reason"]


# ── orders panel: recognise signal orders by id, sync their status ──────────
async def test_orders_panel_flags_untagged_signal_orders_and_syncs_status(monkeypatch, _world):
    async def _recent(hours=24):
        return [{"entry_order_id": "77", "status": "pending"}]
    monkeypatch.setattr(troute.supabase_admin, "get_recent_torque_orders", _recent)
    client = FakeTradier(orders=[
        {"id": 77, "class": "otoco", "status": "canceled", "tag": None, "symbol": "SPY"},
        {"id": 78, "class": "option", "status": "filled", "tag": None, "symbol": "SPY"},
    ])
    r = await torque_orders(FakeRequest(client), account_id="T", user=DEV)
    hist = {h["id"]: h for h in r["history"]}
    assert hist["77"]["reflex_signal"] is True               # untagged OTOCO still recognised
    assert "78" not in hist                                # an unrelated untagged order is not
    assert _world.status["77"][0] == "canceled"            # e.g. cancelled directly at the broker


async def test_orders_panel_never_overwrites_a_recorded_torque_action(monkeypatch, _world):
    async def _recent(hours=24):
        return [{"entry_order_id": "77", "status": "closed_at_market"}]
    monkeypatch.setattr(troute.supabase_admin, "get_recent_torque_orders", _recent)
    client = FakeTradier(orders=[{"id": 77, "class": "otoco", "status": "filled", "tag": None}])
    await torque_orders(FakeRequest(client), account_id="T", user=DEV)
    assert "77" not in _world.status


async def test_manual_cancel_in_torque_records_canceled(monkeypatch, _world):
    async def _recent(hours=24):
        return [{"entry_order_id": "77", "status": "pending"}]
    monkeypatch.setattr(troute.supabase_admin, "get_recent_torque_orders", _recent)
    client = FakeTradier(order_status={"status": "pending"})
    await torque_cancel("77", FakeRequest(client), account_id="T", user=DEV)
    assert _world.status["77"] == ("canceled", "cancelled manually in Torque")


async def test_cancel_skips_a_rejected_attempt_and_unwinds_only_the_live_retry(enabled, monkeypatch, _world):
    """A retried signal owns two rows; the cancel must not touch (or relabel)
    the rejected first attempt."""
    client = TwoExpiryTradier(["2030-01-02", "2030-01-03"], place_responses=[
        {"order": {"id": 1, "status": "ok"}}, {"order": {"id": 2, "status": "ok"}}],
        order_status_by_id={"1": {"status": "rejected"}, "2": {"status": "open", "exec_quantity": 0.0}})
    _broker(monkeypatch, client, {"1": ("rejected", CONFLICT), "2": ("pending", None)})
    await reflex_signal(_payload(), FakeRequest(client))

    async def _uid(uid):
        return "tradier", client, "ACC"
    monkeypatch.setattr(troute, "resolve_client_for_uid", _uid)
    r = await reflex_signal(ReflexSignalPayload(source_event_id="evt-1-cancel", headline="h",
                                            symbol="NDX", state="cancel", cancels_event_id="evt-1"),
                          FakeRequest(client))
    by_order = {x["entry_order_id"]: x["action"] for x in r["results"]}
    assert by_order == {"2": "canceled", "1": "already_closed"}
    assert "1" not in _world.status                       # rejected attempt's status left as-is
    assert _world.status["2"][0] == "canceled"


async def test_repeated_conflicts_walk_forward_until_an_expiry_takes(enabled, monkeypatch, _world):
    """With a cap of 2+: 01-02 and 01-03 both already taken → lands on the third."""
    s = enabled.model_copy(update={"reflex_signal_max_expiry_retries": 4})
    monkeypatch.setattr(troute, "get_settings", lambda: s)
    client = TwoExpiryTradier(["2030-01-02", "2030-01-03", "2030-01-04"], place_responses=[
        {"order": {"id": n, "status": "ok"}} for n in (1, 2, 3)])
    _broker(monkeypatch, client, {"1": ("rejected", CONFLICT), "2": ("rejected", CONFLICT),
                                  "3": ("pending", None)})
    r = await reflex_signal(_payload(), FakeRequest(client))
    res = r["results"][0]
    assert r["accepted"] is True and res["attempt"] == 3 and res["expiration"] == "2030-01-04"
    assert [row["status"] for row in _world.inserted] == ["rejected", "rejected", "pending"]


async def test_walk_stops_at_the_configured_cap(enabled, monkeypatch, _world):
    s = enabled.model_copy(update={"reflex_signal_max_expiry_retries": 1})
    monkeypatch.setattr(troute, "get_settings", lambda: s)
    client = TwoExpiryTradier(["2030-01-02", "2030-01-03", "2030-01-04"], place_responses=[
        {"order": {"id": n, "status": "ok"}} for n in (1, 2, 3)])
    _broker(monkeypatch, client, {"1": ("rejected", CONFLICT), "2": ("rejected", CONFLICT)})
    r = await reflex_signal(_payload(), FakeRequest(client))
    assert r["accepted"] is False and "after 1 later expiries" in r["results"][0]["reason"]
    assert len(_world.inserted) == 2                       # never tried the third expiry


# ── Reflex engine_v2 symbols + next listed expiry ───────────────────────────
def _penny_pilot_chain(spot, exp, root, premium):
    return raw_chain(spot, step=1, span=10, exp=exp, root=root, price_fn=lambda k, s: premium)


class WeeklyTradier(FakeTradier):
    """A weekly-only name: expiries a week apart, no daily 0DTE."""
    def __init__(self, exps, root, premium, spot, **kw):
        super().__init__(spot=spot, exp=exps[0], raw=_penny_pilot_chain(spot, exps[0], root, premium), **kw)
        self._exps, self._root, self._premium = list(exps), root, premium

    async def option_expirations(self, symbol):
        return list(self._exps)

    async def options_chain(self, symbol, expiration, greeks=True):
        return _penny_pilot_chain(self._spot, expiration, self._root, self._premium)


def _legal(v):
    v = float(v)
    step = 0.05 if v >= 3.0 else 0.01
    return abs(round(v / step) * step - v) < 1e-9


@pytest.mark.parametrize("premium", [2.37, 4.12])
async def test_xle_signal_trades_the_next_listed_expiry_with_legal_bracket_prices(
        enabled, monkeypatch, _world, premium):
    """XLE is now a configured ticker (it used to be dropped); with only weekly
    expiries the entry uses the very next LISTED one, and every price in the
    native bracket is a legal increment on its own side of $3."""
    client = WeeklyTradier(["2030-01-04", "2030-01-11"], root="XLE", premium=premium, spot=90.0,
                           place_responses=[{"order": {"id": 1, "status": "ok"}}])
    _broker(monkeypatch, client, {"1": ("pending", None)})
    r = await reflex_signal(_payload(symbol="XLE"), FakeRequest(client))
    assert r["accepted"] is True and r["symbol"] == "XLE"
    assert _world.inserted[0]["expiration"] == "2030-01-04"           # next listed, not "today"
    entry = client.placed[0]
    prices = [v for k, v in entry.items() if k.startswith(("price[", "stop["))]
    assert prices and all(_legal(v) for v in prices), prices


async def test_weekly_name_conflict_retries_on_the_following_listed_expiry(enabled, monkeypatch, _world):
    client = WeeklyTradier(["2030-01-04", "2030-01-11"], root="SMH", premium=4.12, spot=280.0,
                           place_responses=[{"order": {"id": n, "status": "ok"}} for n in (1, 2)])
    _broker(monkeypatch, client, {"1": ("rejected", CONFLICT), "2": ("pending", None)})
    r = await reflex_signal(_payload(symbol="SMH"), FakeRequest(client))
    assert r["accepted"] is True
    assert [row["expiration"] for row in _world.inserted] == ["2030-01-04", "2030-01-11"]


# ── per-ticker wide-book limit (max_spread_pct, migration 0023) ─────────────
WIDE = 1.71          # raw_chain quotes mid±1 → bid 0.71 / ask 2.71 = 117% of mid


def test_xle_and_xlf_allow_wider_books_others_keep_100():
    from app import torque_config as tc
    assert tc.max_spread_pct("XLE") == 150 and tc.max_spread_pct("XLF") == 150
    for t in ("SPY", "QQQ", "SMH", "IWM", "DJX", "NDX"):
        assert tc.max_spread_pct(t) == tc.MAX_AUTO_CLOSE_SPREAD_PCT == 100


async def test_wide_xle_signal_is_traded_at_mid(enabled, monkeypatch, _world):
    client = WeeklyTradier(["2030-01-04"], root="XLE", premium=WIDE, spot=90.0,
                           place_responses=[{"order": {"id": 1, "status": "ok"}}])
    _broker(monkeypatch, client, {"1": ("pending", None)})
    r = await reflex_signal(_payload(symbol="XLE"), FakeRequest(client))
    assert r["accepted"] is True and r["limit_price"] == WIDE        # entry at mid
    assert client.placed and client.placed[0]["price[0]"] == f"{WIDE:.2f}"


async def test_same_wide_book_on_spy_is_still_refused(enabled, monkeypatch, _world):
    client = WeeklyTradier(["2030-01-04"], root="SPY", premium=WIDE, spot=700.0)
    _broker(monkeypatch, client, {})
    r = await reflex_signal(_payload(symbol="SPY"), FakeRequest(client))
    assert r["accepted"] is False and "spread too wide" in r["reason"]
    assert client.placed == []


async def test_price_endpoint_flags_tradeable_per_ticker():
    from app.routes.torque import PriceRequest, torque_price
    for sym, root, spot, expect_untradeable in (("XLE", "XLE", 90.0, False), ("SPY", "SPY", 700.0, True)):
        client = WeeklyTradier(["2030-01-04"], root=root, premium=WIDE, spot=spot)
        legs = [{"symbol": f"{root}300104C{int(spot * 1000):08d}", "action": "buy_to_open", "quantity": 1}]
        p = await torque_price(PriceRequest(legs=legs, symbol=sym), FakeRequest(client))
        assert p["package_spread_pct"] > 100
        assert p["untradeable"] is expect_untradeable, sym


async def test_near_empty_xle_book_is_still_refused(enabled, monkeypatch, _world):
    """150% cap: a book with almost no bid (≈190% of mid) is still refused."""
    client = WeeklyTradier(["2030-01-04"], root="XLE", premium=1.05, spot=90.0)   # bid 0.05 / ask 2.05
    _broker(monkeypatch, client, {})
    r = await reflex_signal(_payload(symbol="XLE"), FakeRequest(client))
    assert r["accepted"] is False and "spread too wide" in r["reason"]


async def test_reflex_signal_hands_the_step_up_its_mid_ask_and_step(enabled, monkeypatch, _world):
    client = WeeklyTradier(["2030-01-04"], root="XLE", premium=2.37, spot=90.0,
                           place_responses=[{"order": {"id": 1, "status": "ok"}}])
    _broker(monkeypatch, client, {"1": ("pending", None)})
    spawned = []
    monkeypatch.setattr(troute, "_spawn_entry_chase",
                        lambda uid, oid, info, common: spawned.append((uid, oid, info, common)))
    r = await reflex_signal(_payload(symbol="XLE"), FakeRequest(client))
    assert r["accepted"] is True and "_chase" not in r["results"][0]      # internal key never leaks
    (uid, oid, info, common), = spawned
    assert uid == "u1" and oid == "1"
    assert info["limit_price"] == 2.37 and info["ask"] == 3.37            # mid, and the ask cap
    assert info["tick"].at(3.5) == 0.05 and info["expiration"] == "2030-01-04"
    assert common["source_event_id"] == "evt-1"


async def test_rejected_entries_are_not_stepped(enabled, monkeypatch, _world):
    client = WeeklyTradier(["2030-01-04"], root="XLE", premium=2.37, spot=90.0,
                           place_responses=[{"order": {"id": 1, "status": "ok"}}])
    _broker(monkeypatch, client, {"1": ("rejected", "insufficient buying power")})
    spawned = []
    monkeypatch.setattr(troute, "_spawn_entry_chase", lambda *a: spawned.append(a))
    await reflex_signal(_payload(symbol="XLE"), FakeRequest(client))
    assert spawned == []
