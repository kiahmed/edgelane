"""Playbooks, pre-trade risk checks and the exits simulator (spec §5C, §8.3, §16 D4)."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.path_a.contracts import Decision, EventType, ExitPlan
from app.path_a.playbook import (
    DEFAULT_PLAYBOOKS, all_passed, check_binary_event, check_daily_loss, check_max_loss,
    check_open_trades, check_quote_size, check_spread, check_ticker_day, contracts_for,
    exit_plan_for, get_playbook, path_from_ts, play_type, pretrade_checks, risk_budget_usd,
    should_trigger, simulate_exits, size_bucket,
)

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 15, 10, 0, tzinfo=ET)


def dec(state="go", direction="up", conviction=80) -> Decision:
    return Decision("NVDA", NOW, state, direction, conviction, "impulse", 5.0, 20, [], "t")


# ----------------------------------------------------------- playbooks ----

def test_every_type_has_a_playbook_and_none_is_disabled():
    assert set(DEFAULT_PLAYBOOKS) == set(EventType)
    assert not get_playbook(EventType.NONE).enabled
    assert all(p.enabled for et, p in DEFAULT_PLAYBOOKS.items() if et != EventType.NONE)


def test_exit_plan_defaults_are_d4_with_per_type_max_hold():
    plan = exit_plan_for(EventType.EARNINGS)
    assert plan.tp_ladder == [(0.50, 0.50), (1.00, 0.25)]
    assert (plan.runner_trail_pct, plan.stop_pct) == (0.30, -0.35)
    assert plan.max_hold_min == get_playbook(EventType.EARNINGS).max_hold_min
    assert exit_plan_for(EventType.KEY_PERSON).max_hold_min < plan.max_hold_min
    base = ExitPlan()
    exit_plan_for(EventType.MNA, base).tp_ladder.append((2.0, 0.1))
    assert base.tp_ladder == [(0.50, 0.50), (1.00, 0.25)]          # base not mutated


def test_overrides_from_settings():
    pb = get_playbook(EventType.ANALYST, {EventType.ANALYST: {"min_conviction": 90}})
    assert pb.min_conviction == 90
    assert exit_plan_for(EventType.ANALYST,
                         overrides={EventType.ANALYST: {"max_hold_min": 7}}).max_hold_min == 7


@pytest.mark.parametrize("d,et,ok", [
    (dec(), EventType.EARNINGS, True),
    (dec(state="watch"), EventType.EARNINGS, False),
    (dec(direction="none"), EventType.EARNINGS, False),
    (dec(conviction=72), EventType.ANALYST, False),        # analyst floor 75
    (dec(conviction=80), EventType.NONE, False),           # no news → no chase
    (dec(conviction=79), EventType.MACRO, False),
])
def test_trigger_rule(d, et, ok):
    got, reason = should_trigger(d, et)
    assert got is ok and reason


def test_play_type_long_premium_in_the_move_direction():
    assert play_type("up") == "long_call"
    assert play_type("down") == "long_put"
    assert play_type("none") is None
    assert play_type("up", iv_rank=85) == "debit_call_vertical"
    assert play_type("down", single_spread_pct=0.2) == "debit_put_vertical"
    assert play_type("up", iv_rank=50, single_spread_pct=0.05) == "long_call"


def test_size_bucket():
    assert size_bucket(EventType.MNA, 8.0, 6.0, 2.0) == "violent"
    assert size_bucket(EventType.ANALYST, 2.0, 2.0, 3.0) == "small"
    assert size_bucket(EventType.EARNINGS, 3.0, 3.0, 3.0) == "medium"
    assert size_bucket(EventType.EARNINGS, 3.0, None, None) == "medium"   # neutral defaults


def test_risk_budget_and_contracts():
    assert risk_budget_usd("small", 500) == 250.0
    assert risk_budget_usd("violent", 500) == 500.0
    assert contracts_for(500, 1.20) == 4
    assert contracts_for(500, 6.00) == 0
    assert contracts_for(500, 0) == 0


# ------------------------------------------------------ pre-trade checks ----

def test_spread_check():
    assert check_spread(1.00, 1.08).passed
    r = check_spread(1.00, 1.40)
    assert not r.passed and "spread" in r.reason
    assert not check_spread(None, 1.0).passed
    assert not check_spread(0.0, 0.05).passed
    assert not check_spread(1.2, 1.0).passed


def test_simple_limits():
    assert check_quote_size(10, 4).passed and not check_quote_size(2, 4).passed
    assert not check_quote_size(None, 1).passed and not check_quote_size(10, 0).passed
    assert check_max_loss(1.20, 4, 500).passed            # $480
    assert not check_max_loss(1.30, 4, 500).passed        # $520
    assert check_open_trades(2, 3).passed and not check_open_trades(3, 3).passed
    assert check_ticker_day(1, 2).passed and not check_ticker_day(2, 2).passed
    assert check_daily_loss(-999, 1000).passed and not check_daily_loss(-1000, 1000).passed


def test_binary_event_check():
    fomc = (NOW + timedelta(minutes=60), "FOMC")
    assert not check_binary_event(NOW, [fomc], max_hold_min=45).passed
    assert check_binary_event(NOW, [fomc], max_hold_min=20).passed      # 20 + 30 < 60
    past = (NOW - timedelta(minutes=5), "CPI")
    assert check_binary_event(NOW, [past], max_hold_min=60).passed
    naive = (datetime(2026, 12, 15, 10, 30), "bad tz")
    assert not check_binary_event(NOW, [naive], 60).passed


def test_pretrade_checks_all_and_reasons():
    ok, fails = all_passed(pretrade_checks(
        bid=1.00, ask=1.06, ask_size=20, contracts=4, open_count=0, trades_today_ticker=0,
        pnl_today_usd=0, now=NOW, events=[], max_hold_min=60))
    assert ok and not fails
    ok, fails = all_passed(pretrade_checks(
        bid=1.00, ask=1.06, ask_size=20, contracts=4, open_count=3, trades_today_ticker=0,
        pnl_today_usd=-2000, now=NOW, events=[], max_hold_min=60))
    assert not ok and len(fails) == 2
    assert any(f.startswith("open_trades") for f in fails)
    assert any(f.startswith("daily_loss") for f in fails)


# -------------------------------------------------------- exit simulator ----

PLAN = ExitPlan()      # ½ @ +50 %, ¼ @ +100 %, runner 30 % trail, stop −35 %, 60 min


def test_spike_fills_the_ladder_then_runner_trails():
    path = [(1, 1.2), (3, 1.6), (5, 2.1), (8, 3.0), (12, 2.0), (20, 1.5)]
    r = simulate_exits(path, 1.0, PLAN, keep_runner=True)
    reasons = [f.reason for f in r.fills]
    assert reasons == ["tp1", "tp2", "trail"]
    assert [f.price for f in r.fills] == [1.5, 2.0, 2.0]   # rungs at limit; trail 3.0→2.0
    assert r.realised_pct == pytest.approx(0.5 * 0.5 + 0.25 * 1.0 + 0.25 * 1.0)
    assert r.realised_usd == pytest.approx(r.realised_pct * 100)
    assert r.max_gain_pct == pytest.approx(2.0)
    assert r.captured_ratio == pytest.approx(0.75 / 2.0)


def test_no_runner_sells_the_rest_at_once():
    path = [(2, 1.6), (4, 2.2), (10, 4.0)]
    r = simulate_exits(path, 1.0, PLAN, keep_runner=False)
    assert [f.reason for f in r.fills] == ["tp1", "tp2", "no_runner"]
    assert r.fills[-1].price == 2.2 and r.exit_minute == 4


def test_runner_callable_drops_when_projection_changes():
    path = [(2, 1.6), (4, 2.2), (6, 2.5), (9, 2.4)]
    r = simulate_exits(path, 1.0, PLAN, keep_runner=lambda m: m < 8)
    assert r.fills[-1].reason == "no_runner" and r.fills[-1].minute == 9


def test_stop_fills_at_the_observed_price():
    r = simulate_exits([(1, 0.9), (2, 0.55)], 1.0, PLAN)
    assert [f.reason for f in r.fills] == ["stop"]
    assert r.realised_pct == pytest.approx(-0.45)          # gapped through −35 %
    assert r.captured_ratio is None


def test_stop_after_first_rung():
    r = simulate_exits([(1, 1.55), (5, 0.6)], 1.0, PLAN)
    assert [f.reason for f in r.fills] == ["tp1", "stop"]
    assert r.realised_pct == pytest.approx(0.5 * 0.5 + 0.5 * -0.4)


def test_max_hold_and_end_of_path():
    r = simulate_exits([(10, 1.1), (61, 1.2), (70, 1.3)], 1.0, PLAN)
    assert r.fills[-1].reason == "max_hold" and r.fills[-1].minute == 61
    r2 = simulate_exits([(10, 1.1), (20, 1.2)], 1.0, PLAN)
    assert r2.fills[-1].reason == "end_of_path"
    assert r2.realised_pct == pytest.approx(0.2)


def test_validation_cut_and_hard_exit():
    r = simulate_exits([(1, 0.98), (3, 1.01), (5, 0.97)], 1.0, PLAN,
                       validate_within_min=5, validate_min_gain=0.05)
    assert r.fills[-1].reason == "not_validated"
    ok = simulate_exits([(1, 1.06), (5, 0.97), (6, 1.0)], 1.0, PLAN,
                        validate_within_min=5, validate_min_gain=0.05)
    assert ok.fills[-1].reason == "end_of_path"
    h = simulate_exits([(1, 1.1), (30, 1.2)], 1.0, PLAN, hard_exit_min=25)
    assert h.fills[-1].reason == "hard_exit"


def test_fractions_sum_to_one_and_contracts_scale_usd():
    path = [(1, 1.6), (2, 1.7), (3, 1.0)]
    r = simulate_exits(path, 2.0, PLAN, contracts=3)
    assert sum(f.fraction for f in r.fills) == pytest.approx(1.0)
    assert r.realised_usd == pytest.approx(r.realised_pct * 2.0 * 100 * 3)


def test_degenerate_inputs():
    assert simulate_exits([], 1.0).fills == []
    assert simulate_exits([(1, 1.0)], 0.0).realised_pct == 0.0


def test_path_from_ts():
    pts = [(NOW + timedelta(minutes=2), 1.1), (NOW - timedelta(minutes=1), 0.9),
           (NOW + timedelta(seconds=30), 1.0)]
    assert path_from_ts(NOW, pts) == [(0.5, 1.0), (2.0, 1.1)]
