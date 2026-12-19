"""Paper account: Path B calls become 1-lot credit verticals on every enabled account."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app import simmer_paper as paper

ET = ZoneInfo("America/New_York")
SESSION = "2026-12-18"


def _chain(spot: float = 100.0) -> list[dict]:
    out = []
    for k in range(90, 111):
        dist = abs(k - spot)
        otm = max(0.05, 2.0 - 0.3 * dist)              # falls off one strike at a time
        put = otm if k <= spot else otm + (k - spot)
        call = otm if k >= spot else otm + (spot - k)
        out += [{"side": "put", "strike": k, "bid": round(put - 0.05, 2), "ask": round(put + 0.05, 2)},
                {"side": "call", "strike": k, "bid": round(call - 0.05, 2), "ask": round(call + 0.05, 2)}]
    return out


class FakeTradier:
    def __init__(self, close="16:00", status="open", hist=None):
        self.close, self.status, self.hist = close, status, hist

    async def market_calendar(self, month, year):
        return {"calendar": {"days": {"day": [
            {"date": SESSION, "status": self.status, "open": {"start": "09:30", "end": self.close}}]}}}

    async def _get(self, path, params):
        return {"history": {"day": {"date": params["start"], "close": self.hist}}}


class Provider:
    def __init__(self, spot: float = 100.4, tradier=None):
        self.spot = spot
        self._tradier = tradier or FakeTradier()

    async def quote(self, sym):
        return {"last": self.spot}

    async def chain(self, sym, exp):
        return _chain(100.0)


@pytest.fixture
def db(monkeypatch):
    state = {"accounts": [{"user_id": "u1", "paper_enabled": True},
                          {"user_id": "u2", "paper_enabled": False}],
             "trades": [], "rows": [], "fail": set(),
             "watch": [{"user_id": u, "symbol": s, "overrides": {"overnight": {"source": "rq"}}}
                       for u in ("u1", "u2") for s in ("NVDA", "AMD")]}
    sa = paper.supabase_admin

    async def select_many(table, select="*", filters=None, order=None, limit=None, offset=None, **kw):
        if table == "simmer_paper_trades" and (offset or 0) > 0:
            return []
        if table in state["fail"]:
            return None
        f = filters or {}
        if table == "simmer_paper_accounts":
            return state["accounts"]
        if table == "simmer_paper_trades":
            return [t for t in state["trades"] if t["status"] == "open" or t["session_date"] == SESSION]
        if table == "profiles":
            return []
        if table == "simmer_watchlist":
            return state["watch"]
        return []

    async def insert_row(table, row):
        if any(t["user_id"] == row["user_id"] and t["symbol"] == row["symbol"]
               and t["status"] == "open" for t in state["trades"]):
            return False                                  # the open-position unique index
        state["trades"].append({"id": f"t{len(state['trades'])}", "status": "open", **row})
        return True

    async def update_rows(table, filters, values):
        tid = filters["id"][3:]
        for t in state["trades"]:
            if t["id"] == tid and t["status"] == "open":
                t.update(values)
        return True

    async def list_simmer_overnight(session):
        return state["rows"]

    async def ignore(*a, **k):
        return True

    monkeypatch.setattr(sa, "select_many", select_many)
    monkeypatch.setattr(sa, "insert_row", insert_row)
    monkeypatch.setattr(sa, "update_rows", update_rows)
    monkeypatch.setattr(sa, "list_simmer_overnight", list_simmer_overnight)
    monkeypatch.setattr(sa, "insert_row_ignore_duplicates", ignore)
    return state


def _row(call: str, conf: float = 80, sym: str = "NVDA") -> dict:
    return {"symbol": sym, "expiration": "2026-12-24", "verdict": {"live": {
        "call": call, "confidence": conf, "read_at": datetime.now(timezone.utc).isoformat()}}}


def _at(h: int, m: int) -> datetime:
    return datetime(2026, 12, 18, h, m, tzinfo=ET)


def test_legs_are_the_nearest_otm_strike_and_the_next_one_out():
    assert paper.legs(100.4, _chain(), "sell_bull_put") == (100.0, 99.0)
    assert paper.legs(100.4, _chain(), "sell_bear_call") == (101.0, 102.0)


def test_pnl_is_credit_minus_debit_per_contract():
    assert paper.pnl(0.85, 0.30) == 55.0
    assert paper.pnl(0.50, 1.20, qty=2) == -140.0


async def test_a_sell_call_opens_one_position_for_each_enabled_account(db):
    db["rows"] = [_row("sell_bull_put")]
    assert await paper.run(Provider(), SESSION, _at(10, 0), True) == 1
    (t,) = db["trades"]
    assert (t["user_id"], t["structure"], t["short_strike"], t["long_strike"]) == \
        ("u1", "sell_bull_put", 100.0, 99.0)
    assert t["entry_credit"] > 0 and t["expiration"] == "2026-12-24"
    assert await paper.run(Provider(), SESSION, _at(10, 3), True) == 0     # no double entry


async def test_a_weak_first_call_opens_nothing(db):
    db["rows"] = [_row("sell_bull_put", conf=60)]
    assert await paper.run(Provider(), SESSION, _at(10, 0), True) == 0


async def test_an_exit_closes_and_a_later_sell_call_reopens(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    db["rows"] = [_row("wait", conf=30)]
    assert await paper.run(Provider(), SESSION, _at(11, 0), True) == 1
    t = db["trades"][0]
    assert t["status"] == "closed" and t["exit_reason"] == "exit" and t["exit_call"] == "wait"
    assert t["pnl"] == paper.pnl(t["entry_credit"], t["exit_debit"])
    db["rows"] = [_row("sell_bull_put", conf=65)]          # any sell call after an exit
    assert await paper.run(Provider(), SESSION, _at(12, 0), True) == 1
    assert [x["status"] for x in db["trades"]] == ["closed", "open"]


async def test_a_flip_closes_one_side_and_opens_the_other(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    db["rows"] = [_row("sell_bear_call", conf=75)]
    assert await paper.run(Provider(), SESSION, _at(11, 0), True) == 2
    old, new = db["trades"]
    assert old["exit_reason"] == "flip" and old["status"] == "closed"
    assert new["structure"] == "sell_bear_call" and new["status"] == "open"


async def test_every_open_position_is_bought_back_at_1555_and_none_opened(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(15, 50), True)
    db["rows"] = [_row("sell_bull_put"), _row("sell_bear_call", sym="AMD")]
    assert await paper.run(Provider(), SESSION, _at(15, 55), True) == 1
    (t,) = db["trades"]
    assert t["status"] == "closed" and t["exit_reason"] == "close"


async def test_a_close_that_failed_is_retried_after_the_bell(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(15, 0), True)
    assert await paper.run(Provider(), SESSION, _at(16, 2), False) == 1
    assert db["trades"][0]["exit_reason"] == "close"


async def test_a_failed_read_trades_nothing(db):
    db["rows"] = [_row("sell_bull_put")]
    db["fail"] = {"simmer_paper_trades"}
    assert await paper.run(Provider(), SESSION, _at(10, 0), True) == 0
    assert db["trades"] == []


async def test_no_quote_means_no_trade_and_a_retry_next_tick(db):
    db["rows"] = [_row("sell_bull_put")]

    class NoChain(Provider):
        async def chain(self, sym, exp):
            return []
    assert await paper.run(NoChain(), SESSION, _at(10, 0), True) == 0
    assert await paper.run(Provider(), SESSION, _at(10, 1), True) == 1


async def test_only_names_on_the_users_rq_list_are_traded(db):
    db["watch"] = [{"user_id": "u1", "symbol": "NVDA", "overrides": {}}]     # on the list, no RQ tag
    db["rows"] = [_row("sell_bull_put")]
    assert await paper.run(Provider(), SESSION, _at(10, 0), True) == 0


async def test_a_position_is_still_closed_if_the_name_left_the_list(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    db["watch"] = []
    db["rows"] = [_row("wait", conf=30)]
    assert await paper.run(Provider(), SESSION, _at(11, 0), True) == 1
    assert db["trades"][0]["exit_reason"] == "exit"


async def test_turning_paper_off_stops_new_trades_but_still_closes_open_ones(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    db["accounts"][0]["paper_enabled"] = False
    db["rows"] = [_row("sell_bull_put"), _row("sell_bull_put", sym="AMD")]
    assert await paper.run(Provider(), SESSION, _at(10, 5), True) == 0      # no AMD entry
    assert await paper.run(Provider(), SESSION, _at(15, 55), True) == 1     # NVDA still closed
    assert [t["symbol"] for t in db["trades"]] == ["NVDA"]
    assert db["trades"][0]["status"] == "closed"


async def test_a_flip_whose_new_side_cannot_be_priced_is_retried_even_when_weak(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    db["rows"] = [_row("sell_bear_call", conf=75)]

    class NoCalls(Provider):
        async def chain(self, sym, exp):
            return [c for c in _chain() if c["side"] == "put"]
    assert await paper.run(NoCalls(), SESSION, _at(11, 0), True) == 1        # closed only
    db["rows"] = [_row("sell_bear_call", conf=65)]                           # weak now
    assert await paper.run(Provider(), SESSION, _at(11, 3), True) == 1
    assert [(t["structure"], t["status"]) for t in db["trades"]] == \
        [("sell_bull_put", "closed"), ("sell_bear_call", "open")]


async def test_an_expired_position_is_settled_at_its_expiry_day_close(db):
    db["trades"] = [{"id": "old", "user_id": "u1", "symbol": "NVDA", "session_date": "2026-12-17",
                     "structure": "sell_bull_put", "expiration": "2026-12-17", "short_strike": 101.0,
                     "long_strike": 100.0, "qty": 1, "entry_credit": 0.4, "status": "open"}]
    assert await paper.run(Provider(spot=90.0, tradier=FakeTradier(hist=100.4)),
                           SESSION, _at(10, 0), True) == 1                  # not today's 90
    t = db["trades"][0]
    assert t["status"] == "closed" and t["exit_debit"] == 0.6 and t["pnl"] == -20.0


def test_intrinsic_is_capped_at_the_width():
    t = {"structure": "sell_bear_call", "short_strike": 100, "long_strike": 102}
    assert paper.intrinsic(t, 99) == 0 and paper.intrinsic(t, 101) == 1 and paper.intrinsic(t, 110) == 2


@pytest.fixture(autouse=True)
def _fresh_calendar():
    paper._closes.clear()


async def test_a_half_day_closes_everything_at_1255_and_opens_nothing_after(db):
    half = Provider(tradier=FakeTradier(close="13:00"))
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(half, SESSION, _at(11, 0), True)
    db["rows"] = [_row("sell_bull_put"), _row("sell_bear_call", sym="AMD")]
    assert await paper.run(half, SESSION, _at(12, 55), True) == 1
    assert [(t["symbol"], t["status"], t["exit_reason"]) for t in db["trades"]] == \
        [("NVDA", "closed", "close")]


async def test_nothing_is_traded_on_a_holiday(db):
    db["rows"] = [_row("sell_bull_put")]
    assert await paper.run(Provider(tradier=FakeTradier(status="closed")), SESSION, _at(10, 0), True) == 0


async def test_a_new_user_holding_an_rq_name_gets_an_account_and_the_trade(db):
    db["accounts"] = []
    db["rows"] = [_row("sell_bull_put")]
    assert await paper.run(Provider(), SESSION, _at(10, 0), True) == 2       # u1 and u2


async def test_roll_off_calls_the_database_function_with_90_days(monkeypatch):
    seen = {}

    async def rpc(fn, payload):
        seen.update(fn=fn, **payload)
        return 4
    monkeypatch.setattr(paper.supabase_admin, "_rpc", rpc)
    assert await paper.roll_off() == 4
    assert seen == {"fn": "simmer_paper_roll_off", "keep_days": 90}
