"""Reflex first-OTM strike + entry hold (facades-news-reactor proposal §D8)."""
import pytest

from app import torque_engine as teng
from app.routes import torque as troute

_REAL_GLOBAL_HOLD_SEC = troute._global_reflex_hold_sec      # captured before the autouse stub
from tests.torque.conftest import FakeRequest, FakeTradier
from tests.torque.test_reflex_signal import (  # noqa: F401  (fixtures, incl. autouse stubs)
    _fast_clock, _idempotency_store, _payload, _qualified_uids, _reset_rate_cap, enabled)


# ── strike ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("spot,side,want", [
    (755.40, "call", 756), (755.40, "put", 755),
    (755.00, "call", 756), (755.00, "put", 754),      # at a strike: strictly OTM
    (753.10, "call", 754), (753.10, "put", 753),
    (760.00, "call", None), (750.00, "put", None),    # off the grid
])
def test_first_otm_strike(spot, side, want):
    assert teng.first_otm_strike([750.0, 751.0, 752.0, 753.0, 754.0, 755.0, 756.0, 757.0, 758.0, 759.0, 760.0],
                                 spot, side) == want


# ── decision ────────────────────────────────────────────────────────────────
SMH = {"symbol": "SMH", "price_3m_before_news": 427.44, "price_at_news": 431.41,
       "price_best_since_news": 431.5604, "price_at_confirm": 430.865, "chase_bps": 80.1,
       "since_news_bps": -12.6, "off_best_bps": -16.1, "seconds_since_news": 53,
       "threshold_bps": 15.0, "noise_bps": 29.3, "vol_scale": 3.0}


def test_smh_morning_is_moved_far_and_slipping():
    plan, why = troute.reflex_hold_plan(SMH, symbol="SMH", direction="bullish", mult=5)
    assert plan and "slipping" in why
    assert plan["target_etf"] == pytest.approx((427.44 + 430.865) / 2)
    assert plan["run_px"] == pytest.approx(431.5604 * (1 + 29.3 / 1e4))


@pytest.mark.parametrize("change,why", [
    ({"chase_bps": 70.0}, "running"),                               # 70 < 5 x 15
    ({"since_news_bps": 3.0, "off_best_bps": -5.0}, "not slipping"),
    ({"threshold_bps": None}, "threshold_bps missing"),             # XLE routed to QQQ etc.
    ({"symbol": "QQQ"}, "not SMH"),
])
def test_as_today_cases(change, why):
    plan, got = troute.reflex_hold_plan({**SMH, **change}, symbol="SMH", direction="bullish", mult=5)
    assert plan is None and why in got


def test_slipping_by_off_best_alone():
    pc = {**SMH, "since_news_bps": 2.0, "off_best_bps": -30.0}       # −30 ≤ −29.3
    assert troute.reflex_hold_plan(pc, symbol="SMH", direction="bullish", mult=5)[0]


def test_no_block_or_junk_is_as_today():
    assert troute.reflex_hold_plan(None, symbol="SMH", direction="bullish", mult=5)[0] is None
    assert troute.reflex_hold_plan({**SMH, "chase_bps": True}, symbol="SMH", direction="bullish", mult=5)[0] is None


def test_bearish_direction_mirrors():
    pc = {**SMH, "price_3m_before_news": 432.0, "price_at_confirm": 428.0, "price_best_since_news": 427.5}
    plan, _ = troute.reflex_hold_plan(pc, symbol="SMH", direction="bearish", mult=5)
    assert plan["dir"] == -1 and plan["target_etf"] == pytest.approx(430.0)
    assert plan["run_px"] == pytest.approx(427.5 * (1 - 29.3 / 1e4))


# ── hold price ──────────────────────────────────────────────────────────────
class _GreeksClient:
    def __init__(self, delta):
        self.delta = delta
    async def quotes(self, symbols, greeks=False):
        return [{"symbol": symbols[0], "greeks": {"delta": self.delta}}]


async def test_hold_limit_uses_delta_and_the_move_back():
    plan = {"dir": 1, "target_etf": 429.15}
    build = {"spot": 430.95, "legs": [{"symbol": "SMH261209C00431000"}]}
    px, how = await troute._reflex_hold_limit(_GreeksClient(0.45), plan, build, 6.55, 0.05)
    assert px == pytest.approx(teng.round_to_tick(6.55 - 0.45 * 1.80, 0.05)) and "quote" in how


async def test_hold_limit_falls_back_to_half_delta_and_skips_when_already_back():
    plan = {"dir": 1, "target_etf": 429.15}
    build = {"spot": 430.95, "legs": [{"symbol": "X"}]}
    px, how = await troute._reflex_hold_limit(_GreeksClient(None), plan, build, 6.55, 0.05)
    assert px == pytest.approx(teng.round_to_tick(6.55 - 0.5 * 1.80, 0.05)) and "assumed" in how
    px, how = await troute._reflex_hold_limit(_GreeksClient(0.5), plan, {**build, "spot": 429.0}, 6.55, 0.05)
    assert px is None and "already back" in how


# ── end to end through the webhook ──────────────────────────────────────────
def _ndx_pc(**kw):
    pc = {"symbol": "NDX", "price_3m_before_news": 21800.0, "price_at_news": 22050.0,
          "price_best_since_news": 22080.0, "price_at_confirm": 22000.0, "chase_bps": 91.7,
          "since_news_bps": -22.7, "off_best_bps": -36.2, "seconds_since_news": 50,
          "threshold_bps": 5.0, "noise_bps": 8.0, "vol_scale": 1.0}
    pc.update(kw)
    return pc


async def _fire(monkeypatch, pc, hold_on=True, sid=None):
    async def _tools(uid):
        return ["torque", "news-reactor"]
    monkeypatch.setattr(troute.supabase_admin, "get_user_tools", _tools)
    client = FakeTradier(place_responses=[{"order": {"id": 1, "status": "ok"}}])
    async def _fake_resolve(request, user):
        return "tradier", client, "TEST123", True
    monkeypatch.setattr(troute, "resolve_broker", _fake_resolve)
    async def _hold_on(symbol):
        return hold_on
    monkeypatch.setattr(troute, "reflex_hold_enabled", _hold_on)
    spawned = {"hold": [], "chase": []}
    monkeypatch.setattr(troute, "_spawn_hold", lambda uid, oid, info, common, plan: spawned["hold"].append(plan))
    monkeypatch.setattr(troute, "_spawn_entry_chase", lambda uid, oid, info, common: spawned["chase"].append(oid))
    kw = {"source_event_id": sid} if sid else {}
    r = await troute.reflex_signal(_payload(direction="bullish", symbol="NDX", price_context=pc, **kw),
                                   FakeRequest(client))
    return r, client, spawned


async def test_slipping_signal_rests_a_cheaper_limit_and_hands_off_to_the_hold(enabled, monkeypatch):  # noqa: F811
    r, client, spawned = await _fire(monkeypatch, _ndx_pc())
    assert r["accepted"] is True, r
    assert r["hold"]["case"] == "hold"
    assert float(client.placed[0]["price[0]"]) == pytest.approx(r["hold"]["limit"])
    assert r["hold"]["limit"] < r["hold"]["normal_limit"]
    assert spawned["hold"] and not spawned["chase"]


async def test_running_signal_enters_as_today(enabled, monkeypatch):  # noqa: F811
    r, client, spawned = await _fire(monkeypatch, _ndx_pc(since_news_bps=4.0, off_best_bps=-2.0))
    assert r["hold"]["case"] == "as_today" and spawned["chase"] and not spawned["hold"]


async def test_hold_off_or_no_block_enters_as_today(enabled, monkeypatch):  # noqa: F811
    r, _c, spawned = await _fire(monkeypatch, _ndx_pc(), hold_on=False)
    assert r["hold"]["case"] == "as_today" and spawned["chase"]
    r, _c, spawned = await _fire(monkeypatch, None, sid="e-no-block")
    assert r["hold"]["case"] == "as_today" and "no price_context" in r["hold"]["why"]


async def test_reflex_entries_use_the_first_otm_strike(enabled, monkeypatch):  # noqa: F811
    r, client, _s = await _fire(monkeypatch, None, hold_on=False)
    leg = r["results"][0]["place_result"]
    assert r["accepted"] is True
    sym = client.placed[0]["option_symbol[0]"]                 # NDXP…C<strike×1000>
    assert int(sym[-8:]) / 1000 > 22000.0                      # strictly above spot 22000


# ── the hold watcher ────────────────────────────────────────────────────────
class _HoldClient:
    def __init__(self, etf_prices, statuses):
        self.etf = list(etf_prices)
        self.statuses = list(statuses)
        self.cancelled = []
    async def get_order(self, account_id, oid):
        st = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return st
    async def stock_quote(self, symbol):
        px = self.etf.pop(0) if len(self.etf) > 1 else self.etf[0]
        return {"last": px}
    async def cancel_order(self, account_id, oid):
        self.cancelled.append(oid)
        return {"order": {"id": oid, "status": "ok"}}
    async def close(self):
        pass


OPEN = {"status": "open", "exec_quantity": 0}
FILLED = {"status": "filled", "exec_quantity": 1}
CANCELED = {"status": "canceled", "exec_quantity": 0}


def _watch(monkeypatch, client):
    monkeypatch.setattr(troute, "_HOLD_POLL_SEC", 0.0)
    async def _res(uid):
        return "tradier", client, "A1"
    monkeypatch.setattr(troute, "resolve_client_for_uid", _res)
    async def _not_cancelled(sid):
        return False
    monkeypatch.setattr(troute, "_signal_cancelled", _not_cancelled)
    async def _upd(*a, **k):
        return True
    monkeypatch.setattr(troute.supabase_admin, "update_torque_order_status", _upd)
    async def _px(client, symbol, legs):
        return {"mid": 6.40, "abs_mid": 6.40, "bid": 6.30, "ask": 6.50, "abs_ask": 6.50}
    monkeypatch.setattr(troute, "_package_price", _px)
    calls = {"place": [], "chase": []}
    async def _place(uid, **kw):
        calls["place"].append(kw["limit_price"])
        return {"accepted": True, "entry_order_id": "2"}
    monkeypatch.setattr(troute, "_place_reflex_signal_for_uid", _place)
    async def _chase(uid, oid, **kw):
        calls["chase"].append((oid, kw["limit_price"]))
    monkeypatch.setattr(troute, "_chase_entry_fill", _chase)
    return calls


PLAN = {"dir": 1, "run_px": 432.82, "sec": 0.05, "normal_limit": 6.55}
INFO = dict(limit_price=5.65, ask=6.60, tick=0.05, legs=[{"symbol": "X"}], expiration="2026-12-12", attempt=1)
COMMON = {"source_event_id": "e1", "symbol": "SMH"}


async def test_hold_fills_cheaper_and_stops(monkeypatch):
    c = _HoldClient([430.0], [OPEN, FILLED])
    calls = _watch(monkeypatch, c)
    await troute._hold_entry("u1", "1", plan={**PLAN, "sec": 60}, common=COMMON, **INFO)
    assert c.cancelled == [] and calls["place"] == []


async def test_running_again_releases_into_todays_entry(monkeypatch):
    c = _HoldClient([431.0, 433.10], [OPEN, OPEN, CANCELED])
    calls = _watch(monkeypatch, c)
    await troute._hold_entry("u1", "1", plan={**PLAN, "sec": 60}, common=COMMON, **INFO)
    assert c.cancelled == ["1"]
    assert calls["place"] and calls["chase"] == [("2", calls["place"][0])]


async def test_wait_running_out_releases_into_todays_entry(monkeypatch):
    c = _HoldClient([430.0], [OPEN, CANCELED])
    calls = _watch(monkeypatch, c)
    await troute._hold_entry("u1", "1", plan={**PLAN, "sec": 0.0}, common=COMMON, **INFO)
    assert c.cancelled == ["1"] and calls["place"]


async def test_fill_during_release_never_double_enters(monkeypatch):
    c = _HoldClient([430.0], [OPEN, FILLED])
    calls = _watch(monkeypatch, c)
    c.statuses = [OPEN, FILLED]
    await troute._hold_entry("u1", "1", plan={**PLAN, "sec": 0.0}, common=COMMON, **INFO)
    assert calls["place"] == []


async def test_cancel_signal_stops_the_hold(monkeypatch):
    c = _HoldClient([430.0], [OPEN])
    calls = _watch(monkeypatch, c)
    async def _cancelled(sid):
        return True
    monkeypatch.setattr(troute, "_signal_cancelled", _cancelled)
    await troute._hold_entry("u1", "1", plan={**PLAN, "sec": 60}, common=COMMON, **INFO)
    assert c.cancelled == [] and calls["place"] == []


async def test_cancel_landing_during_release_unwinds_the_new_order(monkeypatch):
    c = _HoldClient([430.0], [OPEN, CANCELED])
    calls = _watch(monkeypatch, c)
    checks = iter([False, False, True])      # loop, before re-place, after re-place
    async def _cancel_mid_release(sid):
        return next(checks, True)
    monkeypatch.setattr(troute, "_signal_cancelled", _cancel_mid_release)
    recorded = []
    async def _upd(oid, status, reason):
        recorded.append((oid, status))
    monkeypatch.setattr(troute.supabase_admin, "update_torque_order_status", _upd)
    await troute._hold_entry("u1", "1", plan={**PLAN, "sec": 0.0}, common=COMMON, **INFO)
    assert calls["place"] and c.cancelled == ["1", "2"]       # held one, then the re-placed one
    assert ("2", "canceled") in recorded and calls["chase"] == []


# ── cushion: give back part of the discount so a near miss still fills ─────
async def test_cushion_gives_back_part_of_the_discount():
    # 14:40 SPY call replay: today's 2.28, discount 0.5 × 2.10 = 1.05 → cheap 1.23
    plan = {"dir": 1, "target_etf": 719.505}
    build = {"spot": 721.605, "legs": [{"symbol": "X"}]}
    full, _ = await troute._reflex_hold_limit(_GreeksClient(None), plan, build, 2.28, 0.01)
    cush, how = await troute._reflex_hold_limit(_GreeksClient(None), plan, build, 2.28, 0.01, cushion_pct=25)
    assert full == pytest.approx(1.23)
    assert cush == pytest.approx(1.49) and "cushion 25%" in how      # 2.28 − 0.75 × 1.05
    none, _ = await troute._reflex_hold_limit(_GreeksClient(None), plan, build, 2.28, 0.01, cushion_pct=90)
    assert full < cush < none < 2.28


def test_cushion_setting_bounds():
    assert troute._cushion_ok("25") == 25 and troute._cushion_ok("25%") == 25 and troute._cushion_ok(0) == 0
    assert troute._cushion_ok("91") is None and troute._cushion_ok("-1") is None and troute._cushion_ok("x") is None


async def test_webhook_applies_the_global_cushion(enabled, monkeypatch):  # noqa: F811
    async def _c():
        return 25.0
    monkeypatch.setattr(troute, "_reflex_hold_cushion", _c)
    r, client, _s = await _fire(monkeypatch, _ndx_pc(), sid="e-cushion")
    assert r["hold"]["case"] == "hold" and "cushion 25%" in r["hold"]["how"]
    assert float(client.placed[0]["price[0]"]) == pytest.approx(r["hold"]["limit"])


# ── hold wait: ticker → global REFLEX_HOLD_SEC → 180 ────────────────────────
def test_hold_sec_bounds():
    from app import torque_config as tcfg
    assert tcfg.hold_sec_ok("180") == 180 and tcfg.hold_sec_ok(10) == 10 and tcfg.hold_sec_ok("1800") == 1800
    for bad in ("9", "1801", "x", None, "12.5"):
        assert tcfg.hold_sec_ok(bad) is None


async def test_hold_wait_precedence(monkeypatch):
    async def _g():
        return 240
    monkeypatch.setattr(troute, "_global_reflex_hold_sec", _g)
    monkeypatch.setattr(troute.tcfg, "_row", lambda t: {"reflex_hold_sec": 90} if t == "SMH" else {})
    assert await troute.reflex_hold_wait("SMH") == 90           # the ticker's own wins
    assert await troute.reflex_hold_wait("SPY") == 240          # else the global


async def test_global_hold_wait_reads_app_config_with_fallbacks(monkeypatch):
    real = _REAL_GLOBAL_HOLD_SEC
    vals = {"v": "300"}
    async def _cfg(key):
        assert key == "torque_reflex_hold_sec"
        if vals["v"] == "boom":
            raise RuntimeError("db down")
        return vals["v"]
    monkeypatch.setattr(troute.supabase_admin, "get_app_config", _cfg)
    troute._HOLD_SEC_CACHE.update(t=0.0, v=None)
    assert await real() == 300
    troute._HOLD_SEC_CACHE.update(t=0.0)
    vals["v"] = "5"                                             # out of range → config value (180)
    assert await real() == 180
    troute._HOLD_SEC_CACHE.update(t=0.0)
    vals["v"] = "boom"                                          # failed read → last value
    assert await real() == 180
    troute._HOLD_SEC_CACHE.update(t=0.0, v=None)
