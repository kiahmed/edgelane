"""Grading (spec §10): go/watch calls and paper trades at +15/+30/+60/close."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.path_a.contracts import Bar, Decision, ExitPlan
from app.path_a.grade import (
    due_horizons, grade_move, grade_signal, grade_trade, ref_price_at, signal_id,
    summarize, write_grades,
)
from app.path_a.paper import PaperAccount
from app.path_a.plays import OptionLeg, PlayIdea
from tests.path_a.fake_book import FakeBook, users

ET = ZoneInfo("America/New_York")
T0 = datetime(2026, 12, 15, 10, 0, tzinfo=ET)
CLOSE = datetime(2026, 12, 15, 16, 0, tzinfo=ET)


def bars_from(closes, start=T0 - timedelta(minutes=5), wick=0.1):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append(Bar(start + timedelta(minutes=i), prev, max(prev, c) + wick,
                       min(prev, c) - wick, c, 1000))
        prev = c
    return out


def ramp(n_before=5, total=400, peak_at=20, peak=104.0, end=102.0):
    """Flat at 100 for n_before bars, up to `peak` by minute `peak_at`, then
    drifting to `end` by the close."""
    xs = [100.0] * n_before
    for m in range(1, total + 1):
        if m <= peak_at:
            xs.append(100 + (peak - 100) * m / peak_at)
        else:
            xs.append(peak + (end - peak) * min(1.0, (m - peak_at) / 120))
    return xs


def dec(direction="up", state="go", move=4.0) -> Decision:
    return Decision("NVDA", T0, state, direction, 80, "impulse", move, 30, [], "decide-v1")


def test_due_horizons_and_capping():
    assert due_horizons(T0, T0 + timedelta(minutes=14)) == []
    assert due_horizons(T0, T0 + timedelta(minutes=15)) == ["15m"]
    assert due_horizons(T0, T0 + timedelta(minutes=61), done=["15m"]) == ["30m", "60m"]
    assert due_horizons(T0, CLOSE) == ["15m", "30m", "60m", "close"]
    late = datetime(2026, 12, 15, 15, 50, tzinfo=ET)
    assert due_horizons(late, CLOSE) == ["15m", "30m", "60m", "close"]   # capped at close
    half = datetime(2026, 12, 15, 13, 0, tzinfo=ET)
    assert "close" in due_horizons(T0, half, close_ts=half)


def test_ref_price_uses_only_bars_ended_by_t0():
    bars = bars_from([100.0, 100.5, 101.0, 101.5, 102.0, 150.0])
    assert ref_price_at(bars, T0) == 102.0          # the 09:59 bar; 10:00 bar ignored
    assert ref_price_at(bars_from([100, 101], start=T0 + timedelta(minutes=2)), T0) == 100


def test_up_call_graded_right_with_mfe_mae_size_and_time_to_move():
    bars = bars_from(ramp())
    rows = grade_signal(dec(), bars, now=CLOSE + timedelta(minutes=1), close_ts=CLOSE)
    by = {r["horizon"]: r for r in rows}
    assert set(by) == {"15m", "30m", "60m", "close"}
    r15 = by["15m"]
    assert r15["direction_right"] is True
    assert r15["move_pct"] == pytest.approx(3.0, abs=0.01)
    assert r15["size_ratio"] == pytest.approx(0.75, abs=0.01)
    assert r15["time_to_move_min"] == pytest.approx(10.0, abs=1.0)   # +2 % ≈ minute 10
    assert r15["mfe_pct"] > r15["move_pct"] and r15["mae_pct"] <= 0
    assert by["60m"]["mfe_pct"] == pytest.approx(4.1, abs=0.01)     # peak + wick
    assert by["close"]["move_pct"] == pytest.approx(2.0, abs=0.01)
    assert r15["subject_kind"] == "signal" and r15["subject_id"] == signal_id(dec())
    assert r15["detail"]["ref_price"] == 100.0 and r15["detail"]["shadow"] is True


def test_down_call_on_an_up_move_is_wrong_and_mfe_mae_flip():
    bars = bars_from(ramp())
    r = grade_signal(dec("down"), bars, now=T0 + timedelta(minutes=30))
    r15 = {x["horizon"]: x for x in r}["15m"]
    assert r15["direction_right"] is False and r15["size_ratio"] < 0
    assert r15["mae_pct"] < -2.5 and r15["mfe_pct"] >= 0
    assert r15["time_to_move_min"] is None


def test_flat_move_is_not_right_and_quiet_is_not_graded():
    bars = bars_from([100.0] * 80, wick=0.01)
    r = grade_signal(dec(), bars, now=T0 + timedelta(minutes=16))
    assert r[0]["direction_right"] is False
    assert grade_signal(dec(state="quiet"), bars, now=CLOSE) == []
    w = grade_signal(dec(direction="none", state="watch"), bars, now=T0 + timedelta(minutes=16))
    assert w[0]["direction_right"] is None and w[0]["size_ratio"] is None


def test_no_bars_gives_a_no_data_row_not_a_crash():
    r = grade_signal(dec(), [], now=T0 + timedelta(minutes=16), ref_price=100.0)
    assert r[0]["move_pct"] is None and r[0]["detail"]["no_data"] is True


def test_no_look_ahead_bars_after_the_horizon_are_ignored():
    xs = [100.0] * 5 + [100.0] * 15 + [130.0] * 5
    g = grade_move("up", 4.0, bars_from(xs, wick=0.0), T0, T0 + timedelta(minutes=15), 100.0)
    assert g["mfe_pct"] == 0.0 and g["move_pct"] == 0.0


async def test_trade_grade_from_a_paper_trade():
    acct = PaperAccount(None, settings={"fee_per_contract_usd": 0.0},
                        users_for=users("u1"), book=FakeBook())
    i = PlayIdea(ticker="NVDA", play_type="long_call", direction="up",
                 legs=[OptionLeg("X", 100.0, "call", "2026-12-18", "buy", 1.96, 2.0)],
                 bid=1.96, ask=2.0, mid=1.98, contracts=2, max_spread_pct=0.1)
    t = await acct.open(i, dec(), bid=1.96, ask=2.0, ts=T0, plan=ExitPlan(),
                        session_close=CLOSE)
    for k, b in enumerate([2.4, 3.1, 4.2, 3.6, 2.8], start=1):
        await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=k), bid=b,
                              ask=b + 0.05, keep_runner=True)
    assert t.status == "closed"
    await acct.on_premium(t.trade_id, ts=T0 + timedelta(minutes=20), bid=6.0, ask=6.1,
                          keep_runner=True)
    bars = bars_from(ramp())
    rows = grade_trade(t, bars, now=T0 + timedelta(minutes=61))
    by = {r["horizon"]: r for r in rows}
    assert set(by) == {"15m", "30m", "60m"}
    r = by["15m"]
    assert r["subject_kind"] == "trade" and r["subject_id"] == t.trade_id
    assert r["realised_pct"] == t.realised_pct and r["captured_ratio"] == t.captured_ratio
    assert r["slippage_vs_mid"] == pytest.approx(0.02 / 1.98, rel=1e-3)
    assert r["direction_right"] is True
    assert r["detail"]["premium_mfe_pct"] == pytest.approx(1.1)
    assert r["detail"]["premium_ret_pct"] == pytest.approx(0.4)     # last held mark, 2.8
    assert r["detail"]["max_available_pct"] == pytest.approx(2.0)
    assert r["detail"]["captured_vs_available"] == pytest.approx(t.realised_pct / 2.0, abs=1e-3)
    # the same from the persisted row
    rows2 = grade_trade(t.to_row(), bars, now=T0 + timedelta(minutes=61))
    assert [x["move_pct"] for x in rows2] == [x["move_pct"] for x in rows]


def test_summarize_track_record():
    bars = bars_from(ramp())
    rows = (grade_signal(dec("up"), bars, now=CLOSE)
            + grade_signal(dec("down"), bars, now=CLOSE, subject_id="b"))
    s = summarize(rows, "15m")
    assert s["n"] == 2 and s["hit_rate"] == 0.5


async def test_write_grades_through_the_store():
    class S:
        rows = None

        async def insert_grades(self, rows):
            S.rows = rows
            return True
    rows = grade_signal(dec(), bars_from(ramp()), now=T0 + timedelta(minutes=16))
    assert await write_grades(S(), rows) and S.rows == rows
    assert await write_grades(None, rows) is False
    assert await write_grades(S(), []) is True
