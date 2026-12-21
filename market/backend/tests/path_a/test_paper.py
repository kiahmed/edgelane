"""Path A paper account (spec §5A steps 5–7, §5C, §8.3): fills, incremental
exits (parity with playbook.simulate_exits), P&L, TCA, persistence."""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.path_a.contracts import Decision, EventType, ExitPlan
from app.path_a.paper import ExitEngine, PaperAccount, PaperTrade, run_path
from app.path_a.playbook import simulate_exits
from app.path_a.plays import OptionLeg, PlayIdea

ET = ZoneInfo("America/New_York")
T0 = datetime(2026, 12, 15, 10, 0, tzinfo=ET)
CLOSE = datetime(2026, 12, 15, 16, 0, tzinfo=ET)
PLAN = ExitPlan()
NOFEE = {"fee_per_contract_usd": 0.0}


def dec(ts=T0, direction="up") -> Decision:
    return Decision("NVDA", ts, "go", direction, 85, "impulse", 4.0, 30, [], "t")


def idea(ask=2.00, bid=1.96, contracts=2, legs=1, premarket=False) -> PlayIdea:
    ls = [OptionLeg("NVDA261218C00100000", 100.0, "call", "2026-12-18", "buy", bid, ask)]
    if legs == 2:
        ls.append(OptionLeg("NVDA261218C00104000", 104.0, "call", "2026-12-18", "sell", 0.5, 0.52))
    return PlayIdea(ticker="NVDA", play_type="long_call", direction="up", legs=ls,
                    bid=bid, ask=ask, mid=round((bid + ask) / 2, 4), contracts=contracts,
                    premarket=premarket, max_spread_pct=0.10)


class FakeStore:
    def __init__(self, fail=False):
        self.accounts: dict[str, dict] = {}
        self.trades: dict[str, dict] = {}
        self.writes = 0
        self.fail = fail

    async def upsert_paper_account(self, row):
        if self.fail:
            return False
        self.accounts[row["account_key"]] = dict(row)
        return True

    async def load_paper_account(self, key):
        return self.accounts.get(key)

    async def upsert_paper_trade(self, row):
        self.writes += 1
        if self.fail:
            return False
        self.trades[row["trade_id"]] = dict(row)
        return True

    async def load_open_paper_trades(self, key):
        return [r for r in self.trades.values()
                if r["account_key"] == key and r["status"] == "open"]


def ids():
    n = iter(range(1, 1000))
    return lambda: f"t{next(n)}"


# ------------------------------------------------------- parity with P0 ----

PATHS = {
    "tp_ladder_then_trail": [(1, 1.2), (2, 1.6), (3, 2.1), (4, 2.6), (5, 1.7), (6, 1.5)],
    "stop": [(1, 0.9), (2, 0.7), (3, 0.6)],
    "max_hold": [(10, 1.1), (30, 1.2), (61, 1.25), (70, 2.0)],
    "never_validated": [(1, 0.98), (3, 0.97), (6, 0.95), (8, 1.4)],
    "end_of_path": [(1, 1.1), (2, 1.3)],
    "gap_through_stop": [(1, 1.05), (2, 0.40)],
}


@pytest.mark.parametrize("name", list(PATHS))
@pytest.mark.parametrize("keep", [True, False])
def test_engine_matches_simulate_exits_on_fixed_paths(name, keep):
    path = PATHS[name]
    kw = dict(keep_runner=keep, validate_within_min=5, hard_exit_min=200, contracts=3)
    a = simulate_exits(path, 1.0, PLAN, **kw)
    b = run_path(path, 1.0, PLAN, **kw)
    assert a == b


def test_engine_matches_simulate_exits_on_random_paths():
    rng = random.Random(20261221)
    for _ in range(400):
        entry = rng.uniform(0.5, 5.0)
        p, m, path = entry, 0.0, []
        for _ in range(rng.randint(1, 80)):
            m += rng.choice([0.25, 0.5, 1, 2, 5])
            p = max(0.01, p * (1 + rng.gauss(0.01, 0.12)))
            path.append((m, round(p, 4)))
        plan = ExitPlan(tp_ladder=rng.choice([[(0.5, 0.5), (1.0, 0.25)], [(0.3, 1.0)],
                                              [(0.2, 0.3), (0.6, 0.3), (1.5, 0.2)]]),
                        runner_trail_pct=rng.choice([0.2, 0.3]),
                        stop_pct=rng.choice([-0.35, -0.5]),
                        max_hold_min=rng.choice([20, 60, 120]))
        cut = rng.uniform(0, 100)
        kw = dict(keep_runner=lambda mm, c=cut: mm < c,
                  validate_within_min=rng.choice([None, 3.0, 10.0]),
                  validate_min_gain=rng.choice([0.0, 0.1]),
                  hard_exit_min=rng.choice([None, 45.0]), contracts=rng.randint(1, 5))
        assert simulate_exits(path, entry, plan, **kw) == run_path(path, entry, plan, **kw)


async def test_paper_account_matches_simulate_exits_on_the_same_premium_path():
    """The live account, fed bid updates, books what simulate_exits says on the
    bid path (exits are marked on the bid)."""
    acct = PaperAccount(None, settings=NOFEE, id_factory=ids())
    t = await acct.open(idea(), dec(), bid=1.96, ask=2.00, ts=T0, plan=PLAN,
                        session_close=CLOSE)
    assert t is not None
    bids = [1.95, 2.3, 3.1, 4.0, 4.6, 5.2, 3.5, 3.0]
    path = []
    for i, b in enumerate(bids):
        ts = T0 + timedelta(minutes=i + 1)
        await acct.on_premium(t.trade_id, ts=ts, bid=b, ask=b + 0.05, keep_runner=True)
        path.append((i + 1.0, b))
    ref = simulate_exits(path, 2.00, PLAN, keep_runner=True, validate_within_min=5.0,
                         hard_exit_min=(CLOSE - timedelta(minutes=5) - T0).total_seconds() / 60,
                         contracts=2)
    assert t.status == "closed" and t.exit_reason == "trail"
    assert t.engine.fills == ref.fills
    assert (t.realised_pct, t.realised_usd) == (ref.realised_pct, ref.realised_usd)
    assert (t.max_gain_pct, t.captured_ratio) == (ref.max_gain_pct, ref.captured_ratio)
    assert acct.cash == pytest.approx(25_000 + ref.realised_usd)


# ----------------------------------------------------------------- open ----

async def test_open_fills_at_the_ask_with_tca():
    store = FakeStore()
    acct = PaperAccount(store, id_factory=ids())
    news = T0 - timedelta(minutes=3)
    t = await acct.open(idea(), dec(), bid=1.96, ask=2.00, ts=T0 + timedelta(seconds=20),
                        plan=PLAN, session_close=CLOSE,
                        tca={"news_at": news, "detected_at": T0 - timedelta(seconds=40)},
                        event_type=EventType.EARNINGS)
    assert t.entry_premium == 2.00 and t.entry_mid == 1.98
    assert t.tca["slippage_vs_mid"] == pytest.approx(0.02 / 1.98, rel=1e-4)
    assert t.tca["news_to_fill_s"] == 200.0 and t.tca["detected_to_fill_s"] == 60.0
    assert t.tca["decided_to_fill_s"] == 20.0
    assert t.event_type == "earnings" and t.shadow is True
    assert acct.cash == pytest.approx(25_000 - 400 - 2 * 0.65)
    assert store.trades["t1"]["status"] == "open"
    assert store.accounts["path_a"]["open_trades"] == 1
    assert acct.open_count() == 1 and acct.trades_today("NVDA", date(2026, 12, 15)) == 1


@pytest.mark.parametrize("bid,ask,ts,why", [
    (1.5, 2.0, T0, "blown out"),                                    # 28 % wide
    (None, 2.0, T0, "two-sided"),
    (2.2, 2.25, T0, "chase cap"),                                   # ran past mid + 10 %
    (1.96, 2.0, T0 + timedelta(minutes=11), "expired"),
    (1.96, 2.0, CLOSE - timedelta(minutes=4), "cutoff"),
    (1.96, 2.0, datetime(2026, 12, 15, 9, 20, tzinfo=ET), "09:30"),
])
async def test_open_rejects_untradable_quotes(bid, ask, ts, why):
    acct = PaperAccount(None)
    d = dec(ts=min(ts, T0))
    assert await acct.open(idea(), d, bid=bid, ask=ask, ts=ts, plan=PLAN,
                           session_close=CLOSE) is None
    assert why in acct.last_reject


async def test_open_rejects_skipped_ideas_second_trade_and_short_cash():
    acct = PaperAccount(None, settings={"starting_cash": 300.0})
    i = idea()
    i.skip_reason = "OI"
    assert await acct.open(i, dec(), bid=1.96, ask=2.0, ts=T0, plan=PLAN,
                           session_close=CLOSE) is None
    assert "skipped" in acct.last_reject
    assert await acct.open(idea(), dec(), bid=1.96, ask=2.0, ts=T0, plan=PLAN,
                           session_close=CLOSE) is None
    assert "cash" in acct.last_reject
    acct = PaperAccount(None)
    assert await acct.open(idea(), dec(), bid=1.96, ask=2.0, ts=T0, plan=PLAN,
                           session_close=CLOSE)
    assert await acct.open(idea(), dec(), bid=1.96, ask=2.0, ts=T0, plan=PLAN,
                           session_close=CLOSE) is None
    assert "already" in acct.last_reject


async def test_premarket_idea_fills_at_the_first_0930_quote():
    acct = PaperAccount(None)
    d = dec(ts=datetime(2026, 12, 15, 8, 5, tzinfo=ET))
    first = datetime(2026, 12, 15, 9, 30, 5, tzinfo=ET)
    t = await acct.open(idea(ask=2.6, bid=2.5, premarket=True), d, bid=2.5, ask=2.6,
                        ts=first, plan=PLAN, session_close=CLOSE)
    assert t is not None and t.entry_premium == 2.6   # no chase cap vs a stale idea mid


# ---------------------------------------------------------------- exits ----

async def _opened(settings=None, plan=PLAN, close=CLOSE):
    acct = PaperAccount(None, settings={**NOFEE, **(settings or {})}, id_factory=ids())
    t = await acct.open(idea(ask=2.0, bid=1.96, contracts=4), dec(), bid=1.96, ask=2.0,
                        ts=T0, plan=plan, session_close=close)
    return acct, t


async def test_not_validated_cut():
    acct, t = await _opened()
    for i, b in enumerate([1.9, 1.92, 1.95, 1.97, 1.99, 1.98]):
        await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=i + 1), bid=b,
                              ask=b + 0.04, keep_runner=False)
    assert t.status == "closed" and t.exit_reason == "not_validated"
    assert t.realised_pct < 0


async def test_runner_cut_when_projection_is_not_trend_day():
    acct, t = await _opened()
    await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=1), bid=4.2, ask=4.3,
                          keep_runner=False)
    assert [f.reason for f in t.engine.fills] == ["tp1", "tp2", "no_runner"]
    assert t.status == "closed"


async def test_fade_hook_exits_whats_left():
    acct, t = await _opened()
    await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=1), bid=3.1, ask=3.2,
                          keep_runner=True)
    assert [f.reason for f in t.engine.fills] == ["tp1"] and t.is_open
    await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=2), bid=3.0, ask=3.1,
                          keep_runner=True, fading=True)
    assert t.exit_reason == "fade" and t.status == "closed"
    assert t.realised_pct == pytest.approx(0.5 * 0.5 + 0.5 * 0.5)


async def test_hard_exit_at_half_day_close_minus_five():
    half = datetime(2026, 12, 15, 13, 0, tzinfo=ET)
    acct, t = await _opened(plan=ExitPlan(max_hold_min=600), close=half)
    ts = datetime(2026, 12, 15, 12, 54, tzinfo=ET)
    await acct.on_premium(t.trade_id, ts=ts, bid=2.2, ask=2.25, keep_runner=True)
    assert t.is_open
    await acct.on_premium(t.trade_id, ts=ts + timedelta(minutes=1), bid=2.2, ask=2.25,
                          keep_runner=True)
    assert t.exit_reason == "hard_exit"


async def test_max_hold_per_plan():
    acct, t = await _opened(plan=ExitPlan(max_hold_min=20))
    await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=3), bid=2.1, ask=2.15,
                          keep_runner=True)
    await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=21), bid=2.3, ask=2.35,
                          keep_runner=True)
    assert t.exit_reason == "max_hold"


async def test_close_all_and_pnl_today_with_fees():
    acct = PaperAccount(None, id_factory=ids())
    t = await acct.open(idea(contracts=1), dec(), bid=1.96, ask=2.0, ts=T0, plan=PLAN,
                        session_close=CLOSE)
    await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=1), bid=2.2, ask=2.25,
                          keep_runner=True)
    day = date(2026, 12, 15)
    assert acct.pnl_today(day) == pytest.approx(20.0 - 0.65)      # marked, open fee
    out = await acct.close_all(T0 + timedelta(minutes=2), marks={t.trade_id: (2.4, 2.45)})
    assert out[0].exit_reason == "hard_exit" and t.status == "closed"
    assert t.realised_usd == pytest.approx(40.0)
    assert t.fees_usd == 1.3 and t.net_usd == pytest.approx(38.7)
    assert acct.pnl_today(day) == pytest.approx(38.7)
    assert acct.cash == pytest.approx(25_000 + 38.7)
    assert acct.realised_pnl == pytest.approx(38.7)


async def test_after_exit_updates_only_track_max_available():
    acct, t = await _opened()
    await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=1), bid=1.2, ask=1.25,
                          keep_runner=True)
    assert t.exit_reason == "stop"
    await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=9), bid=5.0, ask=5.1,
                          keep_runner=True)
    assert len(t.engine.fills) == 1 and t.max_gain_pct == 0.0
    assert t.max_available_pct == pytest.approx(1.5)


async def test_vertical_net_quote_trade():
    acct = PaperAccount(None, settings=NOFEE, id_factory=ids())
    i = idea(ask=1.50, bid=1.40, legs=2)
    i.play_type, i.max_spread_pct = "debit_call_vertical", 0.20
    t = await acct.open(i, dec(), bid=1.40, ask=1.50, ts=T0, plan=PLAN, session_close=CLOSE)
    assert t is not None and len(t.legs) == 2
    assert acct.cash == pytest.approx(25_000 - 300)


# ---------------------------------------------------------- persistence ----

async def test_restart_restores_open_trade_and_continues_identically():
    store = FakeStore()
    a1 = PaperAccount(store, settings=NOFEE, id_factory=ids())
    t = await a1.open(idea(), dec(), bid=1.96, ask=2.0, ts=T0, plan=PLAN, session_close=CLOSE)
    seq = [2.2, 3.1, 4.1, 4.4, 3.0]
    await a1.on_premium(t.trade_id, ts=T0 + timedelta(minutes=1), bid=seq[0], ask=9,
                        keep_runner=True)
    await a1.on_premium(t.trade_id, ts=T0 + timedelta(minutes=2), bid=seq[1], ask=9,
                        keep_runner=True)          # tp1 → persisted
    a2 = PaperAccount(store, settings=NOFEE)
    await a2.load()
    t2 = a2.get(t.trade_id)
    assert isinstance(t2, PaperTrade) and t2.is_open
    assert [f.reason for f in t2.engine.fills] == ["tp1"]
    assert a2.cash == pytest.approx(a1.cash)
    for k, b in enumerate(seq[2:], start=3):
        for acct in (a1, a2):
            await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=k), bid=b, ask=9,
                                  keep_runner=True)
    assert t2.engine.fills == t.engine.fills and t2.realised_usd == t.realised_usd
    assert store.trades[t.trade_id]["status"] == "closed"
    assert store.trades[t.trade_id]["exit_state"]["left"] <= 1e-9


async def test_premium_path_writes_are_throttled_and_store_failure_counted():
    store = FakeStore()
    acct = PaperAccount(store, id_factory=ids())
    t = await acct.open(idea(), dec(), bid=1.96, ask=2.0, ts=T0, plan=PLAN, session_close=CLOSE)
    w0 = store.writes
    for s in range(1, 60, 5):
        await acct.on_premium(t.trade_id, ts=T0 + timedelta(seconds=s), bid=2.0, ask=2.04,
                              keep_runner=True)
    assert store.writes == w0                      # throttled: nothing within 60 s of the last write
    await acct.on_premium(t.trade_id, ts=T0 + timedelta(seconds=61), bid=2.0, ask=2.04,
                          keep_runner=True)
    assert store.writes == w0 + 1
    assert len(store.trades[t.trade_id]["premium_path"]) == 13
    bad = PaperAccount(FakeStore(fail=True))
    await bad.open(idea(), dec(), bid=1.96, ask=2.0, ts=T0, plan=PLAN, session_close=CLOSE)
    assert bad.store_errors == 2


def test_engine_state_round_trip():
    e = ExitEngine(2.0, PLAN, 5.0, 0.0, 300.0, 2)
    e.step(1, 3.1)
    e2 = ExitEngine.from_state(e.to_state(), 2.0, PLAN, 2)
    assert (e2.filled, e2.left, e2.best, e2.fills, e2.last) == (
        e.filled, e.left, e.best, e.fills, e.last)
