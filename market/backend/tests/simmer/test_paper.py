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

    async def live_quote(self, sym):
        return {"last": self.spot}

    async def live_chain(self, sym, exp):
        return _chain(100.0)


@pytest.fixture
def db(monkeypatch):
    state = {"accounts": [{"user_id": "u1", "paper_enabled": True},
                          {"user_id": "u2", "paper_enabled": False}],
             "trades": [], "rows": [], "fail": set(), "bias": [],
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
            o = f.get("origin", "")
            mine = (lambda t: t.get("origin", "rq") == o[3:]) if o.startswith("eq.") else \
                   (lambda t: t.get("origin", "rq") != o[4:]) if o.startswith("neq.") else (lambda t: True)
            if f.get("status") == "eq.open":
                return [t for t in state["trades"] if t["status"] == "open" and mine(t)]
            return [t for t in state["trades"] if (t["status"] == "open" or t["session_date"] == SESSION) and mine(t)]
        if table == "profiles":
            return []
        if table == "simmer_watchlist":
            return state["watch"]
        if table == "simmer_market_bias":
            return state["bias"]
        return []

    async def insert_row(table, row):
        key = lambda t: (t["user_id"], t["symbol"], t.get("kind", "credit"), t.get("variant", "base"))
        if any(key(t) == key(row) and t["status"] == "open" for t in state["trades"]):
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


def _row(call: str, conf: float = 80, sym: str = "NVDA", **live) -> dict:
    return {"symbol": sym, "expiration": "2026-12-24", "verdict": {"live": {
        "call": call, "confidence": conf, "read_at": datetime.now(timezone.utc).isoformat(),
        "grade": "A", **live}}}


def rows(db, kind="credit", variant="base"):
    return [t for t in db["trades"] if t.get("kind", "credit") == kind
            and t.get("variant", "base") == variant]


def bias(db, label, mode="manual", enabled=True):
    db["bias"] = [{"user_id": "u1", "enabled": enabled, "mode": mode, "bias": label}]


def _at(h: int, m: int) -> datetime:
    return datetime(2026, 12, 18, h, m, tzinfo=ET)


def test_legs_are_the_nearest_otm_strike_and_the_next_one_out():
    assert paper.legs(100.4, _chain(), "sell_bull_put") == (100.0, 99.0)
    assert paper.legs(100.4, _chain(), "sell_bear_call") == (101.0, 102.0)
    # debit shadows buy the strike nearest the money and sell one further out
    assert paper.legs(100.4, _chain(), "buy_bull_call") == (102.0, 101.0)
    assert paper.legs(100.4, _chain(), "buy_bear_put") == (99.0, 100.0)


def test_pnl_is_credit_minus_debit_per_contract():
    assert paper.pnl(0.85, 0.30) == 55.0
    assert paper.pnl(0.50, 1.20, qty=2) == -140.0
    assert paper.pnl(0.40, 0.90, kind="debit") == 50.0          # bought 0.40, sold 0.90


async def test_a_sell_call_opens_a_credit_and_its_debit_shadow_in_both_views(db):
    db["rows"] = [_row("sell_bull_put")]
    assert await paper.run(Provider(), SESSION, _at(10, 0), True) == 4
    (t,) = rows(db)
    assert (t["user_id"], t["structure"], t["short_strike"], t["long_strike"], t["entry_grade"]) == \
        ("u1", "sell_bull_put", 100.0, 99.0, "A")
    assert t["entry_credit"] > 0 and t["expiration"] == "2026-12-24"
    (d,) = rows(db, "debit")
    assert (d["structure"], d["long_strike"], d["short_strike"]) == ("buy_bull_call", 101.0, 102.0)
    assert [x["structure"] for x in rows(db, variant="bias")] == ["sell_bull_put"]
    assert await paper.run(Provider(), SESSION, _at(10, 3), True) == 0     # no double entry


async def test_a_weak_first_call_opens_nothing(db):
    db["rows"] = [_row("sell_bull_put", conf=60)]
    assert await paper.run(Provider(), SESSION, _at(10, 0), True) == 0


async def test_an_exit_closes_both_legs_and_a_later_sell_call_reopens(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    db["rows"] = [_row("wait", conf=30, grade=None)]
    assert await paper.run(Provider(), SESSION, _at(11, 0), True) == 4
    t, d = rows(db)[0], rows(db, "debit")[0]
    assert t["status"] == "closed" and t["exit_reason"] == "exit" and t["exit_call"] == "wait"
    assert t["pnl"] == paper.pnl(t["entry_credit"], t["exit_debit"])
    assert d["status"] == "closed" and d["exit_reason"] == "exit"
    assert d["pnl"] == paper.pnl(d["entry_credit"], d["exit_debit"], kind="debit")
    db["rows"] = [_row("sell_bull_put", conf=65)]          # any sell call after an exit
    assert await paper.run(Provider(), SESSION, _at(12, 0), True) == 4
    assert [x["status"] for x in rows(db)] == ["closed", "open"]


async def test_a_flip_swaps_the_credit_and_its_shadow(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    db["rows"] = [_row("sell_bear_call", conf=75)]
    assert await paper.run(Provider(), SESSION, _at(11, 0), True) == 8
    old, new = rows(db)
    assert old["exit_reason"] == "flip" and new["structure"] == "sell_bear_call"
    assert [(x["structure"], x["status"]) for x in rows(db, "debit")] == \
        [("buy_bull_call", "closed"), ("buy_bear_put", "open")]


async def test_every_open_position_is_closed_at_1555_and_none_opened(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(15, 50), True)
    db["rows"] = [_row("sell_bull_put"), _row("sell_bear_call", sym="AMD")]
    assert await paper.run(Provider(), SESSION, _at(15, 55), True) == 4
    assert {(t["symbol"], t["status"], t["exit_reason"]) for t in db["trades"]} == \
        {("NVDA", "closed", "close")}


async def test_a_close_that_failed_is_retried_after_the_bell(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(15, 0), True)
    assert await paper.run(Provider(), SESSION, _at(16, 2), False) == 4
    assert {t["exit_reason"] for t in db["trades"]} == {"close"}


async def test_a_trade_left_from_an_earlier_session_closes_at_the_next_live_quote(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(15, 0), True)
    for t in db["trades"]:
        t["session_date"] = "2026-01-02"
    db["rows"] = []                                                           # off today's board
    n = len(db["trades"])
    assert n and await paper.run(Provider(), SESSION, _at(9, 34), True) == n
    assert {t["status"] for t in db["trades"]} == {"closed"}


async def test_a_leftover_waits_for_real_option_prices(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(15, 0), True)
    for t in db["trades"]:
        t["session_date"] = "2026-01-02"
    db["rows"] = []
    assert await paper.run(Provider(), SESSION, _at(9, 31), True) == 0


async def test_an_old_debit_never_becomes_todays_twin(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    old = [t for t in db["trades"] if t["kind"] == "debit"]
    assert old
    for t in old:
        t["session_date"] = "2026-01-02"
    await paper.run(Provider(), SESSION, _at(10, 3), True)
    assert {t["status"] for t in old} == {"closed"}
    assert len([t for t in db["trades"] if t["kind"] == "debit" and t["status"] == "open"]) == len(old)


async def test_a_failed_read_trades_nothing(db):
    db["rows"] = [_row("sell_bull_put")]
    db["fail"] = {"simmer_paper_trades"}
    assert await paper.run(Provider(), SESSION, _at(10, 0), True) == 0
    assert db["trades"] == []


async def test_a_failed_bias_read_trades_the_base_view_and_holds_the_bias_view(db):
    db["rows"] = [_row("sell_bull_put")]
    db["fail"] = {"simmer_market_bias"}
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    assert len(rows(db)) == 1 and rows(db, variant="bias") == []          # base only
    db["fail"] = set()
    await paper.run(Provider(), SESSION, _at(10, 3), True)
    assert len(rows(db, variant="bias")) == 1                             # caught up


async def test_no_quote_means_no_trade_and_a_retry_next_tick(db):
    db["rows"] = [_row("sell_bull_put")]

    class NoChain(Provider):
        async def live_chain(self, sym, exp):
            return []
    assert await paper.run(NoChain(), SESSION, _at(10, 0), True) == 0
    assert await paper.run(Provider(), SESSION, _at(10, 1), True) == 4


async def test_a_shadow_that_could_not_be_priced_is_opened_on_the_next_tick(db):
    db["rows"] = [_row("sell_bull_put")]

    class NoCalls(Provider):                                   # puts only: no bull call
        async def live_chain(self, sym, exp):
            return [c for c in _chain() if c["side"] == "put"]
    assert await paper.run(NoCalls(), SESSION, _at(10, 0), True) == 2
    assert rows(db, "debit") == []
    assert await paper.run(Provider(), SESSION, _at(10, 3), True) == 2
    assert [d["structure"] for d in rows(db, "debit")] == ["buy_bull_call"]


async def test_only_names_on_the_users_rq_list_are_traded(db):
    db["watch"] = [{"user_id": "u1", "symbol": "NVDA", "overrides": {}}]     # on the list, no RQ tag
    db["rows"] = [_row("sell_bull_put")]
    assert await paper.run(Provider(), SESSION, _at(10, 0), True) == 0


async def test_a_position_is_still_closed_if_the_name_left_the_list(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    db["watch"] = []
    db["rows"] = [_row("wait", conf=30)]
    assert await paper.run(Provider(), SESSION, _at(11, 0), True) == 4
    assert rows(db)[0]["exit_reason"] == "exit"


async def test_turning_paper_off_stops_new_trades_but_still_closes_open_ones(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    db["accounts"][0]["paper_enabled"] = False
    db["rows"] = [_row("sell_bull_put"), _row("sell_bull_put", sym="AMD")]
    assert await paper.run(Provider(), SESSION, _at(10, 5), True) == 0      # no AMD entry
    assert await paper.run(Provider(), SESSION, _at(15, 55), True) == 4     # NVDA still closed
    assert {t["symbol"] for t in db["trades"]} == {"NVDA"}
    assert {t["status"] for t in db["trades"]} == {"closed"}


async def test_a_flip_whose_new_side_cannot_be_priced_is_retried_even_when_weak(db):
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    db["rows"] = [_row("sell_bear_call", conf=75)]

    class NoCalls(Provider):
        async def live_chain(self, sym, exp):
            return [c for c in _chain() if c["side"] == "put"]
    await paper.run(NoCalls(), SESSION, _at(11, 0), True)                    # closed only
    db["rows"] = [_row("sell_bear_call", conf=65)]                           # weak now
    await paper.run(Provider(), SESSION, _at(11, 3), True)
    assert [(t["structure"], t["status"]) for t in rows(db)] == \
        [("sell_bull_put", "closed"), ("sell_bear_call", "open")]


async def test_an_expired_position_is_settled_at_its_expiry_day_close(db):
    db["trades"] = [{"id": "old", "user_id": "u1", "symbol": "NVDA", "session_date": "2026-12-17",
                     "structure": "sell_bull_put", "kind": "credit", "variant": "base",
                     "expiration": "2026-12-17", "short_strike": 101.0,
                     "long_strike": 100.0, "qty": 1, "entry_credit": 0.4, "status": "open"}]
    assert await paper.run(Provider(spot=90.0, tradier=FakeTradier(hist=100.4)),
                           SESSION, _at(10, 0), True) == 1                  # not today's 90
    t = db["trades"][0]
    assert t["status"] == "closed" and t["exit_debit"] == 0.6 and t["pnl"] == -20.0


def test_intrinsic_is_capped_at_the_width():
    t = {"structure": "sell_bear_call", "short_strike": 100, "long_strike": 102}
    assert paper.intrinsic(t, 99) == 0 and paper.intrinsic(t, 101) == 1 and paper.intrinsic(t, 110) == 2
    d = {"structure": "buy_bull_call", "short_strike": 102, "long_strike": 101}
    assert paper.intrinsic(d, 100) == 0 and paper.intrinsic(d, 101.5) == 0.5 and paper.intrinsic(d, 105) == 1


@pytest.fixture(autouse=True)
def _fresh_calendar():
    paper._biases_seen.update(session=None, biases={})


async def test_a_half_day_closes_everything_at_1255_and_opens_nothing_after(db):
    half = Provider(tradier=FakeTradier(close="13:00"))
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(half, SESSION, _at(11, 0), True)
    db["rows"] = [_row("sell_bull_put"), _row("sell_bear_call", sym="AMD")]
    assert await paper.run(half, SESSION, _at(12, 55), True) == 4
    assert {(t["symbol"], t["status"], t["exit_reason"]) for t in db["trades"]} == \
        {("NVDA", "closed", "close")}


def _today(call, **kw) -> dict:
    return {**_row(call, **kw), "expiration": SESSION}          # expires this very day


@pytest.mark.parametrize("close,before,cut", [("16:00", (15, 29), (15, 30)), ("13:00", (12, 29), (12, 30))])
async def test_nothing_expiring_today_is_opened_in_the_last_30_minutes(db, close, before, cut):
    p = Provider(tradier=FakeTradier(close=close))
    db["rows"] = [_today("sell_bear_call")]
    assert await paper.run(p, SESSION, _at(*cut), True) == 0
    assert db["trades"] == []                                   # no trade, in either view, nor a later expiry
    assert await paper.run(p, SESSION, _at(*before), True) == 4  # a minute earlier it trades


async def test_a_later_expiry_still_opens_in_the_last_30_minutes(db):
    db["rows"] = [_row("sell_bear_call")]
    assert await paper.run(Provider(), SESSION, _at(15, 35), True) == 4


async def test_a_same_day_trade_already_open_is_carried_to_1555(db):
    db["rows"] = [_today("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(15, 0), True)
    assert await paper.run(Provider(), SESSION, _at(15, 35), True) == 0
    assert {t["status"] for t in db["trades"]} == {"open"}
    assert await paper.run(Provider(), SESSION, _at(15, 55), True) == 4
    assert {t["exit_reason"] for t in db["trades"]} == {"close"}


async def test_a_late_same_day_flip_closes_the_old_side_and_opens_nothing(db):
    db["rows"] = [_today("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(15, 0), True)
    db["rows"] = [_today("sell_bear_call")]
    assert await paper.run(Provider(), SESSION, _at(15, 35), True) == 4
    assert {(t["status"], t["exit_reason"]) for t in db["trades"]} == {("closed", "flip")}
    assert await paper.run(Provider(), SESSION, _at(15, 38), True) == 0
    assert len(db["trades"]) == 4


async def test_nothing_is_traded_on_a_holiday(db):
    db["rows"] = [_row("sell_bull_put")]
    assert await paper.run(Provider(tradier=FakeTradier(status="closed")), SESSION, _at(10, 0), True) == 0


async def test_a_new_user_holding_an_rq_name_gets_an_account_and_the_trade(db):
    db["accounts"] = []
    db["rows"] = [_row("sell_bull_put")]
    assert await paper.run(Provider(), SESSION, _at(10, 0), True) == 8       # u1 and u2


async def test_roll_off_calls_the_database_function_with_90_days(monkeypatch):
    seen = {}

    async def rpc(fn, payload):
        seen.update(fn=fn, **payload)
        return 4
    monkeypatch.setattr(paper.supabase_admin, "_rpc", rpc)
    assert await paper.roll_off() == 4
    assert seen == {"fn": "simmer_paper_roll_off", "keep_days": 90}


# ── market bias (spec §9.2): only the user's `bias` view changes ───────────────
def _reading(source, label):
    """An Auto source whose reading has settled on `label`."""
    from app import simmer_market_direction as direction
    direction._state["trk"][source].observe(label, datetime.now(timezone.utc))


def _mine(db, kind="credit", variant="bias"):
    return [t for t in rows(db, kind, variant) if t["user_id"] == "u1"]


async def test_from_10_any_against_bias_blocks_the_entry_in_the_bias_view_only(db):
    for label in ("bullish", "mild_bullish"):
        db["trades"] = []
        bias(db, label)
        db["rows"] = [_row("sell_bear_call")]
        await paper.run(Provider(), SESSION, _at(10, 0), True)
        assert [t["structure"] for t in rows(db)] == ["sell_bear_call"]          # base: as is
        assert _mine(db) == []                                                    # bias: held off


async def test_before_10_the_bias_changes_nothing(db):
    bias(db, "bullish")
    db["rows"] = [_row("sell_bear_call")]
    await paper.run(Provider(), SESSION, _at(9, 55), True)
    (t,) = _mine(db)
    assert (t["entry_bias"], t["bias_mode"]) == ("bullish", "manual")        # recorded, not acted on
    await paper.run(Provider(), SESSION, _at(15, 55), True)                  # the end-of-day close
    assert _mine(db)[0]["exit_bias"] == "bullish"                            # stamped at exit


async def test_a_blocked_call_goes_in_when_the_bias_turns_neutral(db):
    bias(db, "mild_bearish")
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 5), True)
    assert _mine(db) == []
    bias(db, "neutral")
    await paper.run(Provider(), SESSION, _at(10, 20), True)
    (t,) = _mine(db)
    assert t["structure"] == "sell_bull_put" and t["entry_bias"] == "neutral"


async def test_manual_bias_closes_an_against_trade_once_the_stock_gave_back_half(db):
    bias(db, "mild_bullish")
    db["rows"] = [_row("sell_bear_call")]
    await paper.run(Provider(), SESSION, _at(9, 45), True)
    long_ago = datetime(2026, 12, 18, 11, 0, tzinfo=ET).isoformat()
    db["rows"] = [_row("sell_bear_call", giveback_since=long_ago, grade="B")]
    await paper.run(Provider(), SESSION, _at(11, 10), True)
    (b,) = _mine(db)
    assert (b["status"], b["exit_reason"], b["exit_grade"], b["exit_bias"]) == \
        ("closed", "exit", "B", "mild_bullish")
    assert rows(db)[0]["status"] == "open"                                    # base: as is
    assert [t["status"] for t in _mine(db, "debit")] == ["closed"]
    await paper.run(Provider(), SESSION, _at(11, 13), True)                   # not re-opened
    assert [t["status"] for t in _mine(db)] == ["closed"]


async def test_auto_bias_never_closes_a_held_trade(db):
    _reading("rq_breadth", "bullish")
    bias(db, None, mode="auto")
    db["rows"] = [_row("sell_bear_call")]
    await paper.run(Provider(), SESSION, _at(9, 45), True)                   # before 10: in
    long_ago = datetime(2026, 12, 18, 11, 0, tzinfo=ET).isoformat()
    db["rows"] = [_row("sell_bear_call", giveback_since=long_ago)]
    await paper.run(Provider(), SESSION, _at(11, 30), True)
    (t,) = _mine(db)
    assert t["status"] == "open" and t["entry_bias"] == "bullish"             # opened before 10


async def test_auto_reads_the_chosen_source(db):
    _reading("rq_breadth", "neutral")
    _reading("matrix", "bullish")
    db["rows"] = [_row("sell_bear_call")]
    bias(db, None, mode="auto")
    db["bias"][0]["source"] = "matrix"
    await paper.run(Provider(), SESSION, _at(11, 0), True)
    assert _mine(db) == []                                                    # matrix: blocked
    db["bias"][0]["source"] = "rq_breadth"
    await paper.run(Provider(), SESSION, _at(11, 3), True)
    (t,) = _mine(db)                                                          # breadth: neutral
    assert (t["entry_bias"], t["bias_mode"], t["bias_source"], t["bias_changes"]) == \
        ("neutral", "auto", "rq_breadth", 0)


async def test_with_nothing_chosen_the_day_runs_on_auto_and_is_recorded(db, monkeypatch):
    wrote = []

    async def ins(table, row, on_conflict):
        wrote.append((table, row))
        return True
    monkeypatch.setattr(paper.supabase_admin, "insert_row_ignore_duplicates", ins)
    monkeypatch.setattr(paper, "_bias_rows", {})
    _reading("rq_breadth", "bullish")
    db["bias"], db["rows"] = [], [_row("sell_bear_call")]
    await paper.run(Provider(), SESSION, _at(10, 5), True)
    assert len(rows(db)) == 1 and _mine(db) == []                            # held off by Auto
    await paper.run(Provider(), SESSION, _at(10, 6), True)
    days = [r for t, r in wrote if t == "simmer_market_bias"]
    assert sorted(r["user_id"] for r in days) == ["u1", "u2"]                # once per user
    assert all((r["enabled"], r["mode"], r["source"]) == (True, "auto", "rq_breadth") for r in days)


async def test_a_trade_closes_with_the_last_grade_its_call_had(db):
    db["rows"] = [_row("sell_bull_put", grade="new")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    db["rows"] = [_row("wait", grade=None, left={"call": "sell_bull_put", "grade": "B"})]
    await paper.run(Provider(), SESSION, _at(11, 0), True)
    done = rows(db) + rows(db, "debit")
    assert {(t["status"], t["entry_grade"], t["exit_grade"]) for t in done} == {("closed", "new", "B")}
    db["trades"], db["rows"] = [], [_row("sell_bull_put", grade="A")]
    await paper.run(Provider(), SESSION, _at(12, 0), True)
    await paper.run(Provider(), SESSION, _at(15, 55), True)                  # the end-of-day close
    assert {t["exit_grade"] for t in db["trades"]} == {"A"}


async def test_manual_with_nothing_picked_or_turned_off_is_no_bias(db):
    for row in ({"enabled": True, "mode": "manual", "bias": None},
                {"enabled": False, "mode": "manual", "bias": "bullish"}):
        db["trades"] = []
        db["bias"] = [{"user_id": "u1", **row}]
        db["rows"] = [_row("sell_bear_call")]
        await paper.run(Provider(), SESSION, _at(11, 0), True)
        (t,) = _mine(db)
        assert t["entry_bias"] is None


# ── /simmer/market-bias and /simmer/paper (routes) ─────────────────────────────
def _api(monkeypatch, store):
    sa = paper.supabase_admin
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes import simmer as sroute
    async def sel(table, select="*", filters=None, **kw):
        if table == "simmer_market_bias":
            return [r for r in store["bias"] if r["session_date"] == filters["session_date"][3:]] \
                if "session_date" in filters else [r for r in store["bias"] if r.get("enabled")]
        return store.get(table, [])

    async def ups(table, row, on_conflict):
        store["bias"] = [r for r in store["bias"] if r["session_date"] != row["session_date"]] + [row]
        return True

    async def acct(uid):
        return {"starting_balance": 10000, "paper_enabled": True}
    monkeypatch.setattr(sa, "select_many", sel)
    monkeypatch.setattr(sa, "upsert_row", ups)
    monkeypatch.setattr(paper, "ensure_account", acct)
    app = FastAPI()
    app.include_router(sroute.router)
    app.dependency_overrides[sroute.require_simmer_access] = lambda: {"id": "u1"}
    return TestClient(app)


def test_a_new_day_starts_on_auto_reading_rq_breadth(monkeypatch):
    c = _api(monkeypatch, {"bias": [{"session_date": "2000-01-03", "enabled": True,
                                     "mode": "manual", "bias": "bullish"}]})
    _reading("rq_breadth", "neutral")
    r = c.get("/simmer/market-bias").json()
    assert (r["enabled"], r["mode"], r["source"], r["applies"], r["from"]) == \
        (True, "auto", "rq_breadth", {"label": "neutral", "mode": "auto", "source": "rq_breadth",
                                      "changes": 0, "early_close": False}, "10:00")
    assert r["readings"]["rq_breadth"]["settled"] == "neutral"


def test_setting_the_bias(monkeypatch):
    store = {"bias": []}
    c = _api(monkeypatch, store)
    _reading("rq_breadth", "bearish")
    _reading("matrix", "mild_bullish")
    r = c.post("/simmer/market-bias", json={"enabled": True})                 # the toggle alone
    assert r.status_code == 200 and r.json()["applies"]["label"] == "bearish"
    assert c.get("/simmer/market-bias").json()["enabled"] is True               # it stays on
    r = c.post("/simmer/market-bias", json={"enabled": True, "mode": "auto", "source": "matrix"})
    assert r.json()["applies"] == {"label": "mild_bullish", "mode": "auto", "source": "matrix",
                                   "changes": 0, "early_close": False}
    r = c.post("/simmer/market-bias", json={"enabled": True, "mode": "manual"})   # nothing picked
    assert r.status_code == 200 and r.json()["enabled"] and r.json()["applies"] is None
    r = c.post("/simmer/market-bias", json={"enabled": True, "mode": "manual", "bias": "bullish"})
    assert r.json()["applies"]["early_close"] is True
    r = c.post("/simmer/market-bias", json={"enabled": False, "mode": "manual", "bias": "bullish"})
    assert r.json()["applies"] is None
    for bad in ({"enabled": True, "mode": "manual", "bias": "very_bullish"},
                {"enabled": True, "mode": "guess"}, {"enabled": True, "source": "tea_leaves"}):
        assert c.post("/simmer/market-bias", json=bad).status_code == 422


def test_paper_returns_trades_carried_totals_and_bias_days(monkeypatch):
    store = {"bias": [{"session_date": "2026-12-18", "enabled": True, "mode": "manual", "bias": "bullish"}],
             "simmer_paper_trades": [{"id": "t1", "kind": "debit", "variant": "bias"}],
             "simmer_paper_carried": [{"kind": "credit", "variant": "base", "pnl": 5}]}
    r = _api(monkeypatch, store).get("/simmer/paper").json()
    assert r["trades"][0]["variant"] == "bias" and r["carried"][0]["pnl"] == 5
    assert [d["session_date"] for d in r["bias_days"]] == ["2026-12-18"]


async def test_no_shadow_for_a_credit_opened_long_ago_or_with_paper_off(db):
    old = datetime(2026, 12, 18, 9, 40, tzinfo=timezone.utc).isoformat()
    db["trades"] = [{"id": "c1", "user_id": "u1", "symbol": "NVDA", "session_date": SESSION,
                     "structure": "sell_bull_put", "kind": "credit", "variant": "base",
                     "expiration": "2026-12-24", "short_strike": 100.0, "long_strike": 99.0,
                     "qty": 1, "entry_credit": 0.4, "entry_at": old, "status": "open"}]
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 0), True)
    assert [t for t in rows(db, "debit") if t["user_id"] == "u1"] == []
    db["trades"], db["accounts"][0]["paper_enabled"] = [], False
    await paper.run(Provider(), SESSION, _at(10, 3), True)
    assert [t for t in db["trades"] if t["user_id"] == "u1"] == []


async def test_a_failed_bias_read_stamps_the_last_good_bias(db):
    bias(db, "bullish")
    db["rows"] = [_row("sell_bull_put")]
    await paper.run(Provider(), SESSION, _at(10, 5), True)
    db["fail"] = {"simmer_market_bias"}
    await paper.run(Provider(), SESSION, _at(15, 55), True)                  # close, read fails
    assert {t["exit_bias"] for t in rows(db) if t["user_id"] == "u1"} == {"bullish"}


# ---- the shared entry point (spec §10.6) ------------------------------------------------------
@pytest.fixture
def book(db, monkeypatch):
    sa = paper.supabase_admin

    async def ensure_account(uid):
        return next((a for a in db["accounts"] if a["user_id"] == uid), None)

    async def insert_unique(table, row):
        key = lambda t: (t["user_id"], t["symbol"], t["kind"], t["variant"], t.get("origin", "rq"))
        if any(key(t) == key(row) and t["status"] == "open" for t in db["trades"]):
            return False
        db["trades"].append({"id": f"t{len(db['trades'])}", **row})
        return True

    async def select_many(table, select="*", filters=None, **kw):
        f = {k: v[3:] for k, v in (filters or {}).items() if v.startswith("eq.")}
        return [dict(t) for t in db["trades"] if all(str(t.get(k)) == v for k, v in f.items())]

    monkeypatch.setattr(paper, "ensure_account", ensure_account)
    monkeypatch.setattr(sa, "insert_unique", insert_unique)
    monkeypatch.setattr(sa, "select_many", select_many)
    return db


async def test_open_trade_books_a_long_call_from_the_move_catcher(book):
    t = await paper.open_trade("u1", "nvda", origin="watchlist", structure="buy_call", expiration="2026-12-24",
                               entry_price=1.234, long_strike=181, spot=180.2, confidence=71.26)
    assert t["origin"] == "watchlist" and t["kind"] == "debit" and t["short_strike"] is None
    assert t["symbol"] == "NVDA" and t["entry_credit"] == 1.23 and t["status"] == "open"
    assert t["source"] == "live" and t["qty"] == 1 and t["entry_conf"] == 71.26


async def test_a_confirmed_move_books_under_its_own_origin_and_its_own_slot(book):
    """Spec §18.35 b: `move` is a third origin — paper only (tests/simmer/test_live.py
    holds that it is never copied). Its own slot per name, like every origin."""
    assert paper.ORIGINS == ("rq", "watchlist", "move")
    kw = dict(structure="buy_call", expiration="2026-12-24", entry_price=1.2, long_strike=181)
    w = await paper.open_trade("u1", "NVDA", origin="watchlist", **kw)
    m = await paper.open_trade("u1", "NVDA", origin="move", **kw)
    assert w["origin"] == "watchlist" and m["origin"] == "move" and m["id"] != w["id"]
    assert m["kind"] == "debit" and m["source"] == "live" and m["status"] == "open"
    assert await paper.open_trade("u1", "NVDA", origin="move", **kw) is None    # one open per origin


def _migration_checks(tables=("simmer_paper_trades", "simmer_live_orders")) -> dict:
    """{constraint name: {migration file: its check, whitespace squeezed}} for every
    check a migration ADDS by name on these tables (comments stripped)."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[4] / "supabase" / "migrations"
    out: dict = {}
    for path in sorted(root.glob("*.sql")):
        sql = re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))
        for m in re.finditer(r"alter\s+table\s+public\.(\w+)\s+add\s+constraint\s+(\w+)\s+check\s*(\(.*?\))\s*;",
                             sql, re.S | re.I):
            if m.group(1) in tables:
                out.setdefault(m.group(2), {})[path.name] = re.sub(r"\s+", " ", m.group(3)).strip()
    return out


def _in_list(check: str) -> tuple:
    import re
    return tuple(x.strip().strip("'") for x in re.search(r"in\s*\(([^)]*)\)", check).group(1).split(","))


def test_every_copy_of_a_re_added_check_holds_the_final_list():
    """db_push re-runs every migration in order and stops at the first failure. A file
    that drops a check and adds it again with an OLDER list fails as soon as one row
    uses a newer value — and nothing after it runs. Found in review (2026-12-29): 0050
    re-added the four-spread structure list, so the first single-leg news trade in a
    user's paper account would have stopped every later push. Every copy of a check
    that more than one file adds must be the same."""
    checks = _migration_checks()
    again = {name: by for name, by in checks.items() if len(by) > 1}
    assert sorted(again) == ["simmer_paper_trades_origin_check", "simmer_paper_trades_structure_check"], sorted(again)
    for name, by in again.items():
        assert len(set(by.values())) == 1, (name, by)
    # … and the lists are the code's
    origin = checks["simmer_paper_trades_origin_check"]
    assert sorted(origin) == ["0056_simmer_one_account.sql", "0069_paper_origin_move.sql"]
    assert all(_in_list(v) == paper.ORIGINS for v in origin.values()), origin
    structure = checks["simmer_paper_trades_structure_check"]
    assert all(set(_in_list(v)) == set(paper._SIDE) for v in structure.values()), structure


def test_the_table_of_live_orders_refuses_every_origin_that_is_not_copied():
    """The second lock (spec §18.35 b): the engine writes the live order's row before it
    sends anything and sends nothing when that write is refused. The table takes `rq`
    and `watchlist` only — the same two `simmer_live._copies` copies — so no engine
    image, old or new, can turn a `move` paper trade into a broker order."""
    from app import simmer_live
    (by,) = [v for k, v in _migration_checks().items() if k == "simmer_live_orders_origin_check"]
    assert list(by) == ["0069_paper_origin_move.sql"]
    allowed = _in_list(by["0069_paper_origin_move.sql"])
    assert allowed == ("rq", "watchlist") and "move" not in allowed
    sel = {"rq_only": False}
    for origin in paper.ORIGINS:
        copied = any(simmer_live._copies({"origin": origin, "structure": st}, sel) for st in paper._SIDE)
        assert copied is (origin in allowed), origin


async def test_open_trade_refuses_a_second_open_position_for_the_same_origin_only(book):
    kw = dict(structure="sell_bull_put", expiration="2026-12-24", entry_price=0.4, short_strike=180,
              long_strike=179)
    book["trades"].append({"id": "rq1", "user_id": "u1", "symbol": "NVDA", "kind": "credit", "variant": "base",
                           "origin": "rq", "status": "open"})          # Path B holds the name
    assert await paper.open_trade("u1", "NVDA", origin="watchlist", **kw)   # its own slot
    assert await paper.open_trade("u1", "NVDA", origin="watchlist", **kw) is None


async def test_open_trade_does_nothing_when_paper_is_off(book):
    assert await paper.open_trade("u2", "NVDA", origin="watchlist", structure="buy_put", expiration="2026-12-24",
                                  entry_price=1.0, long_strike=170) is None
    assert book["trades"] == []


@pytest.mark.parametrize("kw", [
    dict(origin="other", structure="buy_call", long_strike=181),
    dict(origin="Move", structure="buy_call", long_strike=181),
    dict(origin=None, structure="buy_call", long_strike=181),
    dict(origin="rq", structure="buy_call", long_strike=181),               # Path B books its own
    dict(origin="watchlist", structure="sell_iron_condor", short_strike=1, long_strike=2),
    dict(origin="watchlist", structure="buy_call", short_strike=180, long_strike=181),
    dict(origin="watchlist", structure="buy_bull_call", long_strike=181),
    dict(origin="watchlist", structure="buy_bull_call", short_strike=181, long_strike=181),
    dict(origin="watchlist", structure="buy_bull_call", short_strike=180, long_strike=181),   # inverted
    dict(origin="watchlist", structure="sell_bull_put", short_strike=179, long_strike=180),
    dict(origin="watchlist", structure="sell_bear_call", short_strike=181, long_strike=180),
    dict(origin="watchlist", structure="buy_bear_put", short_strike=181, long_strike=180),
    dict(origin="watchlist", structure="buy_call", long_strike=181, entry_price=0),
])
async def test_open_trade_refuses_input_it_cannot_book(book, kw):
    kw = {"entry_price": 1.0, **kw}
    with pytest.raises(paper.PaperRefused):
        await paper.open_trade("u1", "NVDA", expiration="2026-12-24", **kw)


async def test_close_trade_books_the_pnl_by_kind(book):
    d = await paper.open_trade("u1", "NVDA", origin="watchlist", structure="buy_call", expiration="2026-12-24",
                               entry_price=1.20, long_strike=181)
    c = await paper.open_trade("u1", "AMD", origin="watchlist", structure="sell_bear_call",
                               expiration="2026-12-24", entry_price=0.50, short_strike=150, long_strike=151)
    assert await paper.close_trade(d["id"], 1.80, reason="target", spot=183)
    assert await paper.close_trade(c["id"], 0.20, reason="stop")
    got = {t["symbol"]: t for t in book["trades"]}
    assert got["NVDA"]["pnl"] == 60.0 and got["NVDA"]["exit_reason"] == "target"
    assert got["AMD"]["pnl"] == 30.0 and got["AMD"]["status"] == "closed"
    assert await paper.close_trade(d["id"], 1.0) is False              # already closed


async def test_close_trade_leaves_rq_trades_to_path_b(book):
    book["trades"].append({"id": "rq1", "status": "open", "origin": "rq", "structure": "sell_bull_put",
                           "kind": "credit", "entry_credit": 0.4, "qty": 1})
    with pytest.raises(paper.PaperRefused):
        await paper.close_trade("rq1", 0.2)


def test_single_options_mark_and_settle_without_a_cap():
    ch = _chain(100.0)
    assert paper.mark(ch, "buy_call", None, 102) == pytest.approx(1.4)
    assert paper.intrinsic({"structure": "buy_call", "short_strike": None, "long_strike": 95}, 112) == 17
    assert paper.intrinsic({"structure": "buy_put", "short_strike": None, "long_strike": 95}, 112) == 0


async def test_open_trade_returns_none_rather_than_a_row_without_an_id(book, monkeypatch):
    async def unread(*a, **k):
        return None
    monkeypatch.setattr(paper.supabase_admin, "select_many", unread)
    assert await paper.open_trade("u1", "NVDA", origin="watchlist", structure="buy_call", expiration="2026-12-24",
                                  entry_price=1.0, long_strike=101) is None


def _other(db, **kw):
    t = {"id": f"x{len(db['trades'])}", "user_id": "u1", "symbol": "NVDA", "session_date": SESSION,
         "structure": "buy_call", "kind": "debit", "variant": "base", "origin": "watchlist", "source": "live",
         "expiration": SESSION, "short_strike": None, "long_strike": 101.0, "qty": 1,
         "entry_credit": 1.0, "status": "open", **kw}
    db["trades"].append(t)
    return t


async def test_other_origins_are_closed_at_1555_and_left_alone_before(db):
    t = _other(db)
    await paper.run(Provider(), SESSION, _at(14, 0), True)
    assert t["status"] == "open"
    await paper.run(Provider(), SESSION, _at(15, 56), True)
    assert t["status"] == "closed" and t["exit_reason"] == "close"
    assert t["pnl"] == pytest.approx((paper.mark(_chain(100.0), "buy_call", None, 101) - 1.0) * 100)


async def test_an_expired_other_origin_trade_settles_at_its_expiry_close(db):
    t = _other(db, expiration="2026-12-17", long_strike=95.0)
    await paper.run(Provider(tradier=FakeTradier(hist=99.0)), SESSION, _at(10, 0), True)
    assert t["status"] == "closed" and t["exit_reason"] == "expired" and t["exit_debit"] == 4.0


def test_quote_is_what_the_whole_position_could_be_sold_and_bought_for():
    c = [{"side": "put", "strike": 292.5, "bid": 2.70, "ask": 3.40},
         {"side": "put", "strike": 290, "bid": 1.80, "ask": 2.51}]
    assert paper.quote(c, "sell_bull_put", 292.5, 290.0) == {"bid": 0.19, "ask": 1.60}
    assert paper.quote(c, "buy_bear_put", 290.0, 292.5) == {"bid": 0.19, "ask": 1.60}
    assert paper.quote(c, "buy_put", None, 290.0) == {"bid": 1.80, "ask": 2.51}
    assert paper.quote(c, "sell_bull_put", 292.5, 287.5) is None       # a leg with no quote


async def test_every_rq_trade_keeps_its_bid_and_ask_at_open_and_close(db):
    db["rows"] = [_row("sell_bull_put")]
    now = datetime(2026, 12, 18, 11, 0, tzinfo=ET)
    await paper.run(Provider(), SESSION, now, True)
    opened = [t for t in db["trades"] if t["status"] == "open"]
    assert {t["kind"] for t in opened} == {"credit", "debit"}
    for t in opened:
        assert t["entry_bid"] < t["entry_credit"] < t["entry_ask"]
    await paper.run(Provider(), SESSION, now.replace(hour=15, minute=56), True)
    assert all(t["status"] == "closed" for t in db["trades"])
    for t in db["trades"]:
        assert t["exit_bid"] < t["exit_debit"] < t["exit_ask"]
