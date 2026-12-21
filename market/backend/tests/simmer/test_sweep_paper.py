"""Readiness sweep → the user's one paper account (origin 'watchlist').

A NEW `ready` alert books the pick's credit spread (open_trade); the `exit` alert that
replaces it closes that trade at the live cost-to-close (close_trade). Paper is
best-effort: a failure never stops or breaks the alert fan-out. No network here."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app import simmer_paper
from app import simmer_watcher as sw
from app import supabase_admin

from .conftest import EXP, readiness_env

ET = ZoneInfo("America/New_York")
KEY = f"NVDA|{EXP}"
EXIT_BAND = 65.0


def _put_book(short_mid: float, long_mid: float) -> list[dict]:
    return [{"side": "put", "strike": 94.0, "bid": short_mid - 0.05, "ask": short_mid + 0.05},
            {"side": "put", "strike": 90.0, "bid": long_mid - 0.05, "ask": long_mid + 0.05}]


@pytest.fixture()
def paper(monkeypatch):
    """Records open_trade / close_trade calls; the session window is open."""
    calls = {"open": [], "close": [], "open_raises": None, "close_raises": None}

    async def fake_open(user_id, symbol, **kw):
        if calls["open_raises"]:
            raise calls["open_raises"]
        calls["open"].append({"user_id": user_id, "symbol": symbol, **kw})
        return {"id": f"t-{user_id}", "entry_credit": kw["entry_price"]}

    async def fake_close(trade_id, exit_price, **kw):
        if calls["close_raises"]:
            raise calls["close_raises"]
        calls["close"].append({"id": trade_id, "exit_price": exit_price, **kw})
        return True

    async def window_open(now_et=None):
        return True

    monkeypatch.setattr(simmer_paper, "open_trade", fake_open)
    monkeypatch.setattr(simmer_paper, "close_trade", fake_close)
    monkeypatch.setattr(sw, "_paper_window_open", window_open)
    monkeypatch.setattr(sw, "_paper_tripped", False)
    return calls


@pytest.fixture()
def fanout_db(monkeypatch):
    """Two users watch NVDA; `held` users already have an open ready alert."""
    db = {"held": set(), "inserts": []}

    async def select_many(table, select="*", filters=None, **kw):
        f = filters or {}
        if table == "simmer_watchlist":
            return [{"user_id": u, "expiration": None} for u in ("u1", "u2")]
        assert table == "simmer_alerts"
        uid = f.get("user_id", "")[3:]
        if f.get("acknowledged") == "eq.false":           # the open-alert dedup probe
            return [{"id": "old"}] if uid in db["held"] else []
        return []

    async def select_one(table, key, value, select):
        return {"min_score": 50}

    async def insert_unique(table, row):
        db["inserts"].append(row)
        return True

    monkeypatch.setattr(supabase_admin, "select_many", select_many)
    monkeypatch.setattr(supabase_admin, "_select_one", select_one)
    monkeypatch.setattr(supabase_admin, "insert_unique", insert_unique)
    return db


# ── entry ────────────────────────────────────────────────────────────────────
async def test_new_ready_alert_books_the_credit_spread(paper, fanout_db):
    env = readiness_env(score=78.0, structure="bull_put")
    assert await sw.fanout_alert(env, {}) == 2
    assert [c["user_id"] for c in paper["open"]] == ["u1", "u2"]
    c = paper["open"][0]
    assert c["symbol"] == "NVDA" and c["origin"] == "watchlist"
    assert c["structure"] == "sell_bull_put" and c["expiration"] == EXP
    assert (c["short_strike"], c["long_strike"]) == (94.0, 90.0)
    assert c["entry_price"] == 0.80 and c["confidence"] == 78.0
    assert c["spot"] == env["spot"]


async def test_bear_call_maps_to_sell_bear_call(paper, fanout_db):
    env = readiness_env(score=78.0, structure="bear_call")
    env["strikes"] = {"short": 106.0, "long": 110.0, "width": 4.0}
    await sw.fanout_alert(env, {})
    assert {c["structure"] for c in paper["open"]} == {"sell_bear_call"}


async def test_user_already_holding_the_alert_is_not_booked_again(paper, fanout_db):
    fanout_db["held"].add("u1")
    await sw.fanout_alert(readiness_env(score=78.0), {})
    assert [c["user_id"] for c in paper["open"]] == ["u2"]


async def test_iron_condor_is_not_booked(paper, fanout_db):
    env = readiness_env(score=78.0, structure="iron_condor")
    assert await sw.fanout_alert(env, {}) == 2              # the alerts still go out
    assert paper["open"] == []


async def test_no_paper_outside_the_window(paper, fanout_db, monkeypatch):
    async def closed(now_et=None):
        return False
    monkeypatch.setattr(sw, "_paper_window_open", closed)
    assert await sw.fanout_alert(readiness_env(score=78.0), {}) == 2
    assert paper["open"] == []


@pytest.mark.parametrize("exc", [RuntimeError("db down"), simmer_paper.PaperRefused("bad"),
                                 asyncio.TimeoutError()])
async def test_open_failure_never_breaks_the_fanout(paper, fanout_db, exc):
    paper["open_raises"] = exc
    assert await sw.fanout_alert(readiness_env(score=78.0), {}) == 2
    assert len(fanout_db["inserts"]) == 2


async def test_entry_is_path_bs_mid_fill_off_this_sweeps_book(paper, fanout_db):
    sw.state.chain_by_key[KEY] = _put_book(1.30, 0.40)      # mids → 0.90 credit to open
    try:
        await sw.fanout_alert(readiness_env(score=78.0), {})  # engine credit_mid says 0.80
    finally:
        sw.state.chain_by_key.clear()
    assert {c["entry_price"] for c in paper["open"]} == {0.90}


# ── the per-sweep breaker ───────────────────────────────────────────────────
async def test_a_hang_trips_the_breaker_and_the_wait_is_bounded(paper, fanout_db, monkeypatch):
    tried = []

    async def hang(user_id, symbol, **kw):
        tried.append(user_id)
        await asyncio.sleep(60)
    monkeypatch.setattr(simmer_paper, "open_trade", hang)
    monkeypatch.setattr(sw, "PAPER_TIMEOUT_SEC", 0.05)
    t0 = time.monotonic()
    assert await sw.fanout_alert(readiness_env(score=78.0), {}) == 2   # alerts all go out
    assert time.monotonic() - t0 < 0.5          # ~one timeout, not one per user
    assert tried == ["u1"]                      # u2 skipped at once: breaker tripped
    assert len(fanout_db["inserts"]) == 2


async def test_breaker_resets_at_the_next_sweep(paper, fanout_db):
    sw._paper_tripped = True                    # a previous sweep tripped it
    await sw.fanout_alert(readiness_env(score=78.0), {})
    assert paper["open"] == []                  # same sweep: still skipped
    await sw.process_alerts({KEY: readiness_env(score=80.0)}, {})
    assert [c["user_id"] for c in paper["open"]] == ["u1", "u2"]


async def test_a_refused_pick_does_not_trip_the_breaker(paper, fanout_db, monkeypatch):
    async def refuse_u1(user_id, symbol, **kw):
        if user_id == "u1":
            raise simmer_paper.PaperRefused("strikes in the wrong order")
        paper["open"].append({"user_id": user_id})
        return {"id": "t", "entry_credit": kw["entry_price"]}
    monkeypatch.setattr(simmer_paper, "open_trade", refuse_u1)
    await sw.fanout_alert(readiness_env(score=78.0), {})
    assert [c["user_id"] for c in paper["open"]] == ["u2"]


# ── the session window ──────────────────────────────────────────────────────
class _Cal:
    def __init__(self, end):
        self.end = end

    async def market_calendar(self, month, year):
        return {"calendar": {"days": {"day": [
            {"date": "2026-12-24", "status": "open", "open": {"start": "09:30", "end": self.end}}]}}}


class _Provider:
    def __init__(self, end):
        self._tradier = _Cal(end)


async def test_window_shut_while_the_market_is_closed(monkeypatch):
    monkeypatch.setattr(simmer_paper, "_closes", {})
    monkeypatch.setattr(sw.state, "provider", _Provider("16:00"))
    sw.state.market_open = False
    assert await sw._paper_window_open(datetime(2026, 12, 24, 10, 0, tzinfo=ET)) is False
    sw.state.market_open = True
    assert await sw._paper_window_open(datetime(2026, 12, 24, 9, 29, tzinfo=ET)) is False
    assert await sw._paper_window_open(datetime(2026, 12, 24, 9, 30, tzinfo=ET)) is True


@pytest.mark.parametrize("end,hhmm,want", [
    ("16:00", (15, 54), True), ("16:00", (15, 55), False),
    ("13:00", (12, 54), True), ("13:00", (12, 55), False),     # half day
])
async def test_window_stops_at_the_paper_backstop(monkeypatch, end, hhmm, want):
    monkeypatch.setattr(simmer_paper, "_closes", {})
    monkeypatch.setattr(sw.state, "provider", _Provider(end))
    sw.state.market_open = True
    now = datetime(2026, 12, 24, *hhmm, tzinfo=ET)
    assert await sw._paper_window_open(now) is want


# ── ready while the window is shut → booked at the first open sweep ────────
@pytest.fixture()
def shut(paper, monkeypatch):
    """A switchable paper window (closed to start), e.g. an 08:00 ready alert."""
    window = {"open": False}

    async def window_open(now_et=None):
        return window["open"]
    monkeypatch.setattr(sw, "_paper_window_open", window_open)
    return window


async def test_ready_while_shut_is_booked_at_the_first_open_sweep_at_live_prices(paper, fanout_db, shut):
    await sw.process_alerts({KEY: readiness_env(score=80.0)}, {})   # 08:00: alert fires
    assert paper["open"] == [] and len(fanout_db["inserts"]) == 2
    assert set(sw._paper_pending) == {("u1", KEY), ("u2", KEY)}
    await sw.process_alerts({KEY: readiness_env(score=80.0)}, {})   # still shut: still parked
    assert paper["open"] == []
    shut["open"] = True                                             # 09:30, first open sweep
    sw.state.chain_by_key[KEY] = _put_book(1.30, 0.40)             # live mids → 0.90
    try:
        await sw.process_alerts({KEY: readiness_env(score=80.0)}, {})
    finally:
        sw.state.chain_by_key.clear()
    assert [c["user_id"] for c in paper["open"]] == ["u1", "u2"]
    assert {c["entry_price"] for c in paper["open"]} == {0.90}
    assert {(c["short_strike"], c["long_strike"]) for c in paper["open"]} == {(94.0, 90.0)}
    assert len(fanout_db["inserts"]) == 2                           # no second alert
    assert sw._paper_pending == {}
    await sw.process_alerts({KEY: readiness_env(score=80.0)}, {})   # booked once only
    assert len(paper["open"]) == 2


async def test_pick_no_longer_ready_by_the_open_is_never_booked(paper, fanout_db, shut):
    await sw.process_alerts({KEY: readiness_env(score=80.0)}, {})
    shut["open"] = True
    await sw.process_alerts({KEY: readiness_env(score=50.0)}, {})   # fell out before the open
    await sw.process_alerts({KEY: readiness_env(score=80.0)}, {})   # (no re-fire: cooling)
    assert paper["open"] == [] and sw._paper_pending == {}


async def test_pick_that_flipped_structure_by_the_open_is_dropped(paper, fanout_db, shut):
    await sw.process_alerts({KEY: readiness_env(score=80.0, structure="bull_put")}, {})
    shut["open"] = True
    await sw.process_alerts({KEY: readiness_env(score=80.0, structure="bear_call")}, {})
    assert paper["open"] == [] and sw._paper_pending == {}


# ── exit ─────────────────────────────────────────────────────────────────────
@pytest.fixture()
def exit_db(monkeypatch):
    """u1 holds a ready bull_put 94/90 alert and an open watchlist paper trade."""
    db = {"trades": [{"id": "p1", "short_strike": 94.0, "long_strike": 90.0}],
          "trade_reads": [], "inserts": [], "strikes": {"short": 94.0, "long": 90.0, "width": 4.0}}

    async def select_many(table, select="*", filters=None, **kw):
        if table == "simmer_watchlist":
            return [{"user_id": "u1", "overrides": {}}]
        if table == "simmer_paper_trades":
            db["trade_reads"].append(filters)
            return db["trades"]
        assert table == "simmer_alerts"
        return [{"id": "r1", "user_id": "u1", "structure": "bull_put", "strikes": db["strikes"]}]

    async def update_rows(table, filters, values):
        return True

    async def insert_unique(table, row):
        db["inserts"].append(row)
        return True

    async def owner_check(rows):
        return lambda r: False

    monkeypatch.setattr(sw.overnight, "owner_check", owner_check)
    monkeypatch.setattr(supabase_admin, "select_many", select_many)
    monkeypatch.setattr(supabase_admin, "update_rows", update_rows)
    monkeypatch.setattr(supabase_admin, "insert_unique", insert_unique)
    sw.state.chain_by_key[KEY] = _put_book(1.60, 0.50)        # cost to close = 1.10
    yield db
    sw.state.chain_by_key.clear()


async def test_exit_alert_closes_the_paper_trade_at_cost_to_close(paper, exit_db):
    env = readiness_env(score=60.0, structure="bull_put")     # dropped below the band
    assert await sw.fanout_exit_alert(env, EXIT_BAND) == 1
    assert len(paper["close"]) == 1
    c = paper["close"][0]
    assert c["id"] == "p1" and c["reason"] == "exit"
    assert c["exit_price"] == pytest.approx(1.10)
    assert c["spot"] == env["spot"]
    f = exit_db["trade_reads"][0]
    assert f["origin"] == "eq.watchlist" and f["status"] == "eq.open"
    assert f["structure"] == "eq.sell_bull_put" and f["expiration"] == f"eq.{EXP}"
    assert f["user_id"] == "eq.u1" and f["symbol"] == "eq.NVDA"


async def test_reversal_exit_uses_the_alerts_own_legs(paper, exit_db):
    # Now a ready bear_call: the trade closed is still the bull_put the alert showed.
    env = readiness_env(score=80.0, structure="bear_call")
    env["strikes"] = {"short": 106.0, "long": 110.0, "width": 4.0}
    assert await sw.fanout_exit_alert(env, EXIT_BAND) == 1
    assert exit_db["trade_reads"][0]["structure"] == "eq.sell_bull_put"
    assert paper["close"][0]["exit_price"] == pytest.approx(1.10)


async def test_a_trade_with_other_legs_is_left_alone(paper, exit_db):
    exit_db["trades"] = [{"id": "p9", "short_strike": 95.0, "long_strike": 90.0}]
    assert await sw.fanout_exit_alert(readiness_env(score=60.0), EXIT_BAND) == 1
    assert paper["close"] == []


async def test_no_exit_signal_no_close(paper, exit_db):
    assert await sw.fanout_exit_alert(readiness_env(score=80.0), EXIT_BAND) == 0
    assert paper["close"] == [] and exit_db["trade_reads"] == []


async def test_legs_off_the_book_leave_it_to_the_backstop(paper, exit_db):
    sw.state.chain_by_key.clear()
    assert await sw.fanout_exit_alert(readiness_env(score=60.0), EXIT_BAND) == 1
    assert paper["close"] == []


async def test_alert_without_strikes_skips_the_close(paper, exit_db):
    exit_db["strikes"] = None
    assert await sw.fanout_exit_alert(readiness_env(score=60.0), EXIT_BAND) == 1
    assert paper["close"] == [] and exit_db["trade_reads"] == []


async def test_close_failure_never_breaks_the_exit(paper, exit_db):
    paper["close_raises"] = RuntimeError("write failed")
    assert await sw.fanout_exit_alert(readiness_env(score=60.0), EXIT_BAND) == 1
    assert exit_db["inserts"][0]["state"] == "exit"


async def test_sweep_alert_pass_books_the_ready_pick(paper, fanout_db):
    """process_alerts end to end: the transition into ready books it for each user."""
    env = readiness_env(score=80.0)
    await sw.process_alerts({KEY: env}, {})
    assert [c["user_id"] for c in paper["open"]] == ["u1", "u2"]
