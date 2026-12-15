"""News-signal entry step-up + bracket-aware entry state.

The entry goes in at mid (fast-fill tickers: the live ask); every
REFLEX_SIGNAL_ENTRY_STEP_SEC an unfilled entry is cancelled (confirmed) and
re-placed higher — toward the LIVE ask, the last step at it, then up to 2 more
rounds at the live ask — never above the ceiling ($ max per contract; step-up
tickers also first price + REFLEX_MAX_CHASE_PCT), then cancelled. With no live
quote it falls back to one tick a step, capped at the arrival ask. Tradier
reports a bracket's entry fill on its first leg — the parent can read "open"
after the entry filled — so every decision reads the entry leg.
"""
from __future__ import annotations

import pytest

from app import torque_config as tcfg
from app.routes import torque as troute

from .conftest import FakeTradier


def _bracket(entry_status="pending", entry_exec=0.0, exits_exec=(0.0, 0.0), parent="pending"):
    return {"class": "otoco", "status": parent,
            "leg": [{"status": entry_status, "exec_quantity": entry_exec},
                    {"status": "pending", "exec_quantity": exits_exec[0]},
                    {"status": "pending", "exec_quantity": exits_exec[1]}]}


class BracketBook(FakeTradier):
    """Brackets keyed by order id; `fill_on_read[oid]` fills that order's entry
    on its Nth read; `fill_during_cancel` fills it as the cancel lands."""
    def __init__(self):
        super().__init__()
        self.book, self.reads, self.fill_on_read, self.fill_during_cancel = {}, {}, {}, set()
        self.cancels = []

    def add(self, oid):
        self.book[str(oid)] = _bracket()

    async def get_order(self, account_id, order_id):
        k = str(order_id)
        self.reads[k] = self.reads.get(k, 0) + 1
        if self.fill_on_read.get(k) == self.reads[k]:
            self.book[k] = _bracket("filled", 1.0, parent="open")
        return dict(self.book[k], id=order_id)

    async def cancel_order(self, account_id, order_id):
        k = str(order_id)
        self.cancels.append(k)
        if k in self.fill_during_cancel:
            self.book[k] = _bracket("filled", 1.0, parent="canceled")    # exits cancelled with it
            raise RuntimeError("entry already filled")
        if self.book[k]["leg"][0]["status"] == "filled":
            raise RuntimeError("already filled")
        self.book[k] = _bracket("canceled", 0.0, parent="canceled")
        return {"order": {"id": order_id, "status": "ok"}}


@pytest.fixture
def world(monkeypatch):
    s = troute.get_settings().model_copy(update={"reflex_signal_entry_steps": 5,
                                                 "reflex_signal_entry_step_sec": 0.0})
    monkeypatch.setattr(troute, "get_settings", lambda: s)
    book = BracketBook()
    book.add(100)
    w = type("W", (), {})()
    w.book, w.placed, w.status, w.cancelled_db = book, [], {}, False

    async def _resolve(uid):
        return "tradier", book, "ACC"
    monkeypatch.setattr(troute, "resolve_client_for_uid", _resolve)

    async def _place(uid, *, limit_price, **kw):
        oid = str(101 + len(w.placed))
        w.placed.append(limit_price)
        book.add(oid)
        return {"uid": uid, "accepted": True, "entry_order_id": oid}
    monkeypatch.setattr(troute, "_place_reflex_signal_for_uid", _place)

    async def _status(oid, status, reason=None):
        w.status[str(oid)] = (status, reason)
        return True
    monkeypatch.setattr(troute.supabase_admin, "update_torque_order_status", _status)

    async def _select(table, **kw):
        return [{"source_event_id": "x"}] if w.cancelled_db else []
    monkeypatch.setattr(troute.supabase_admin, "select_many", _select)

    w.live_asks = []                              # per step; empty → no live quote
    async def _px(client, symbol, legs):
        if not w.live_asks:
            return None
        a = w.live_asks.pop(0) if len(w.live_asks) > 1 else w.live_asks[0]
        return {"abs_ask": a, "abs_mid": a - 0.01, "complete": True}
    monkeypatch.setattr(troute, "_package_price", _px)
    w.cap = 1000.0                                # $ max per contract → 10.00
    async def _cap(akey, row=None):
        return w.cap
    monkeypatch.setattr(troute, "_reflex_trade_cap", _cap)
    async def _pct():
        return 25.0
    monkeypatch.setattr(troute, "_reflex_max_chase_pct", _pct)
    return w


async def _run(w, *, limit=0.48, ask=0.76, ticker="XLE"):
    await troute._chase_entry_fill(
        "u1", "100", limit_price=limit, ask=ask, tick=tcfg.structure_tick(ticker, single=True),
        legs=[{"symbol": "X"}], expiration="2030-01-04", attempt=1,
        common={"source_event_id": "evt-1", "symbol": ticker})


# ── no live quote: the old one-tick fallback, capped at the arrival ask ─────
async def test_no_live_quote_steps_one_tick_then_cancels(world):
    await _run(world)
    assert world.placed == [0.49, 0.50, 0.51, 0.52, 0.53, 0.54, 0.55]      # 5 steps + 2 final rounds
    for i, (oid, px) in enumerate(zip(["100", "101", "102", "103", "104"], world.placed)):
        assert world.status[oid] == ("canceled", f"repriced: step {i + 1} → {px}")
    assert world.status["107"][0] == "canceled" and "no fill after 5 price steps" in world.status["107"][1]


async def test_stops_as_soon_as_the_entry_fills(world):
    world.book.fill_on_read["102"] = 1          # the 2nd re-placed order fills on its first check
    await _run(world)
    assert world.placed == [0.49, 0.50]
    assert "102" not in world.book.cancels and "102" not in world.status


async def test_no_live_quote_never_steps_above_the_arrival_ask(world):
    await _run(world, limit=0.48, ask=0.50)
    assert world.placed == [0.49, 0.50]         # then waits out the remaining rounds at the ask
    assert "no fill after 5 price steps" in world.status["102"][1]


async def test_penny_pilot_steps_switch_to_nickels_at_three_dollars(world):
    await _run(world, limit=2.98, ask=9.0)
    assert world.placed[:5] == [2.99, 3.00, 3.05, 3.10, 3.15]


# ── live ask (2026-12-14 QQQ 15:50: the arrival ask 0.53 left behind) ────────
async def test_qqq_replay_fast_fill_chases_the_live_ask(world, monkeypatch):
    monkeypatch.setattr(troute.tcfg, "reflex_fast_fill", lambda t: t == "QQQ")
    world.live_asks = [0.66]                    # the put ran to ~0.66-0.72 that minute
    world.book.fill_on_read["101"] = 1
    await _run(world, limit=0.53, ask=0.53, ticker="QQQ")
    assert world.placed == [0.66]               # straight to the live ask, then filled


async def test_step_up_tracks_the_live_ask_and_lands_on_it(world):
    world.live_asks = [0.60]
    await _run(world, limit=0.50, ask=0.51)
    assert world.placed[:5] == [0.52, 0.54, 0.56, 0.58, 0.60]   # even shares; the 5th step at the ask


async def test_step_up_never_passes_first_price_plus_max_chase(world):
    world.live_asks = [0.90]                    # ran 80% — beyond the 25% ceiling
    await _run(world, limit=0.48, ask=0.50)
    assert max(world.placed) == 0.60            # 0.48 × 1.25
    assert "ceiling 0.6" in world.status[str(100 + len(world.placed))][1]


async def test_fast_fill_is_capped_by_the_dollar_max_only(world, monkeypatch):
    monkeypatch.setattr(troute.tcfg, "reflex_fast_fill", lambda t: True)
    world.cap = 70.0                            # $70 per contract → 0.70
    world.live_asks = [0.95]
    await _run(world, limit=0.53, ask=0.53, ticker="QQQ")
    assert world.placed and max(world.placed) == 0.70


async def test_unreadable_dollar_max_leaves_the_order_resting(world):
    world.cap = None
    await _run(world)
    assert world.placed == [] and world.book.cancels == []


def test_chase_step_price_unit():
    f = troute.chase_step_price
    assert f(0.52, 0.70, 0.53, 0.65, 0.01, fast=False, steps_left=5) == 0.56   # .52 + .18/5 → .556 → .56
    assert f(0.52, 0.70, 0.53, 0.65, 0.01, fast=False, steps_left=1) == 0.65   # last step: ask, capped
    assert f(0.52, 0.70, 0.53, 9.99, 0.01, fast=True, steps_left=5) == 0.70    # fast: the live ask
    assert f(0.52, 0.52, 0.53, 9.99, 0.01, fast=True, steps_left=5) == 0.52    # ask at/below: stay
    assert f(0.52, None, 0.53, 9.99, 0.01, fast=False, steps_left=5) == 0.53   # no quote: one tick
    assert f(0.53, None, 0.53, 9.99, 0.01, fast=False, steps_left=5) == 0.53   # …capped at arrival ask


def test_first_price_is_the_ask_on_fast_fill_tickers(monkeypatch):
    monkeypatch.setattr(troute.tcfg, "reflex_fast_fill", lambda t: t == "SPY")
    px = {"abs_mid": 0.52, "abs_ask": 0.53}
    assert troute.reflex_entry_limit("SPY", px, 0.01) == 0.53
    assert troute.reflex_entry_limit("XLE", px, 0.01) == 0.52
    assert troute.reflex_entry_limit("SPY", {"abs_mid": 0.52}, 0.01) == 0.52   # no ask → mid


async def test_a_cancel_signal_stops_the_step_up(world):
    world.book.fill_on_read = {}
    troute._CANCELLED_SIGNALS.add("evt-1")
    await _run(world)
    assert world.placed == [] and world.book.cancels == []    # the cancel handler owns it


async def test_a_cancel_seen_in_the_signal_log_stops_it_on_another_container(world):
    world.cancelled_db = True
    await _run(world)
    assert world.placed == []


async def test_fill_during_the_reprice_cancel_is_flagged_not_replaced(world):
    world.book.fill_during_cancel.add("100")
    await _run(world)
    assert world.placed == []                    # never re-placed on top of a fill
    assert world.status["100"][0] == "needs_attention"


def test_spawn_is_off_when_steps_is_zero(monkeypatch):
    from .conftest import REAL_SPAWN_ENTRY_CHASE
    started = []
    monkeypatch.setattr(troute.asyncio, "create_task", lambda coro, **k: (started.append(1), coro.close()))
    for steps, expect in ((0, 0), (5, 1)):
        s = troute.get_settings().model_copy(update={"reflex_signal_entry_steps": steps})
        monkeypatch.setattr(troute, "get_settings", lambda s=s: s)
        started.clear()
        try:
            REAL_SPAWN_ENTRY_CHASE("u1", "100", {"limit_price": 1.0, "ask": 1.1, "tick": 0.01, "legs": [],
                                                 "expiration": None, "attempt": 1}, {"source_event_id": "e"})
        except AttributeError:
            pass                                  # the stubbed create_task returns a tuple, not a Task
        assert len(started) == expect, steps


# ── bracket-aware entry state ────────────────────────────────────────────────
def test_entry_state_reads_the_entry_leg_of_a_bracket():
    assert troute._entry_state(_bracket("filled", 2.0, parent="open")) == ("filled", 2.0, 2.0)
    assert troute._entry_state(_bracket("filled", 2.0, (1.0, 0.0), parent="open")) == ("filled", 2.0, 1.0)
    assert troute._entry_state(_bracket("pending")) == ("pending", 0.0, 0.0)
    assert troute._entry_state({"class": "option", "status": "filled", "exec_quantity": 1}) == ("filled", 1.0, 1.0)


@pytest.mark.parametrize("order,expect", [
    (_bracket("filled", 2.0, parent="open"), ("close_market", 2.0)),     # was mis-read as unfilled
    (_bracket("filled", 2.0, (2.0, 0.0), parent="filled"), ("already_closed", 0.0)),
    (_bracket("filled", 2.0, (1.0, 0.0), parent="open"), ("close_market", 1.0)),
    (_bracket("pending"), ("canceled", 0.0)),
])
async def test_cancel_signal_closes_only_what_a_bracket_still_holds(order, expect):
    book = BracketBook()
    book.book["7"] = order
    out = await troute._cancel_or_close_entry(book, "ACC", "7", 2)
    assert out == expect
