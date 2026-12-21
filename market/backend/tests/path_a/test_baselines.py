"""Baselines a rule must beat: seeded coin flip and follow-the-regime (spec §8.1 (c))."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.path_a.contracts import Bar, EventType, GoldenCase
from app.path_a.lab.baselines import (
    BASELINES, COIN_VERSION, MOMENTUM_VERSION, REGIME_VERSION, coin_flip, follow_regime,
    run_baseline, tape_momentum,
)

ET = ZoneInfo("America/New_York")


def case(i: int, regime="up") -> GoldenCase:
    return GoldenCase(case_id=f"case-{i}", ticker="TSLA",
                      move_start=datetime(2026, 12, 15, 9, 40, tzinfo=ET), session="regular",
                      direction="up", move_pct=4.0, knowable=[], fwd_ret_pct={},
                      peak_min=None, giveback_pct=None, character="impulse",
                      event_type=EventType.OTHER, regime=regime)


def test_coin_is_reproducible_and_seeded():
    cases = [case(i) for i in range(200)]
    a = run_baseline(COIN_VERSION, cases, seed=7)
    b = run_baseline(COIN_VERSION, cases, seed=7)
    c = run_baseline(COIN_VERSION, cases, seed=8)
    assert [d.direction for d in a] == [d.direction for d in b]
    assert [d.direction for d in a] != [d.direction for d in c]
    ups = sum(d.direction == "up" for d in a)
    assert 70 < ups < 130                                  # roughly fair
    assert all(d.direction in ("up", "down") for d in a)
    d = a[0]
    assert (d.state, d.conviction, d.rule_version) == ("watch", 50, COIN_VERSION)
    assert d.reasons[0] == "case:case-0" and d.ticker == "TSLA"
    assert coin_flip(cases[0], seed=7) == d


def test_coin_same_case_same_call_regardless_of_order():
    cases = [case(i) for i in range(20)]
    fwd = {d.reasons[0]: d.direction for d in run_baseline(COIN_VERSION, cases)}
    rev = {d.reasons[0]: d.direction for d in run_baseline(COIN_VERSION, cases[::-1])}
    assert fwd == rev


@pytest.mark.parametrize("regime,direction,state", [
    ("up", "up", "watch"), ("down", "down", "watch"),
    ("none", "none", "quiet"), (None, "none", "quiet"),
])
def test_follow_regime(regime, direction, state):
    d = follow_regime(case(1, regime))
    assert (d.direction, d.state, d.rule_version) == (direction, state, REGIME_VERSION)
    assert (d.conviction == 0) is (direction == "none")
    assert d.ts == case(1).move_start


def test_registry_and_unknown():
    assert set(BASELINES) == {COIN_VERSION, REGIME_VERSION, MOMENTUM_VERSION}
    assert len(run_baseline(REGIME_VERSION, [case(1), case(2, "down")])) == 2
    with pytest.raises(KeyError):
        run_baseline("nope", [])


T0 = datetime(2026, 12, 15, 9, 30, tzinfo=ET)


def bars_from(closes, start=T0, minutes=1):
    return [Bar(start + timedelta(minutes=i * minutes), c, c, c, c, 1000)
            for i, c in enumerate(closes)]


def test_momentum_calls_the_last_n_minutes():
    bars = bars_from([100, 100, 100, 100, 100, 100, 101, 102, 103, 104, 105])
    at = T0 + timedelta(minutes=11)               # bars 0…10 completed
    d = tape_momentum(case(1), bars, at)
    assert d.direction == "up" and d.state == "watch" and d.ts == at
    assert d.rule_version == MOMENTUM_VERSION and "+5.00 %" in d.reasons[1]
    down = tape_momentum(case(1), bars_from([100, 99, 98, 97, 96, 95, 94]),
                         T0 + timedelta(minutes=7))
    assert down.direction == "down"


def test_momentum_never_reads_an_unfinished_or_future_bar():
    # flat until 09:40; the 09:40 bar (still forming at 09:40:30) and later spike up
    bars = bars_from([100] * 10 + [110, 120, 130])
    at = T0 + timedelta(minutes=10, seconds=30)
    d = tape_momentum(case(1), bars, at)
    assert d.direction == "none" and d.state == "quiet" and d.conviction == 0
    later = tape_momentum(case(1), bars, T0 + timedelta(minutes=11))
    assert later.direction == "up"                # the 09:40 bar completed at 09:41


def test_momentum_abstains_on_flat_and_missing():
    flat = tape_momentum(case(1), bars_from([100, 100.01, 100.02, 100.01, 100.02, 100.03, 100.02]),
                         T0 + timedelta(minutes=7))
    assert flat.direction == "none" and "flat" in flat.reasons[1]
    assert tape_momentum(case(1), [], T0).direction == "none"
    short = tape_momentum(case(1), bars_from([100, 101]), T0 + timedelta(minutes=2))
    assert short.direction == "none"               # no bar completed 5 min earlier


def test_momentum_lookback_setting_and_5min_bars():
    bars = bars_from([100, 100, 103], minutes=5)   # 09:30, 09:35, 09:40 (5-min bars)
    at = T0 + timedelta(minutes=15)
    assert tape_momentum(case(1), bars, at).direction == "up"
    assert tape_momentum(case(1), bars, at, {"lookback_min": 10}).direction == "up"
    assert tape_momentum(case(1), bars_from([100, 101, 101, 101, 101, 101, 101]),
                         T0 + timedelta(minutes=7), {"lookback_min": 2}).direction == "none"


def test_run_baseline_momentum_with_and_without_bars():
    cs = [case(1), case(2)]
    bars = {"case-1": bars_from([100, 100, 100, 100, 100, 100, 99])}
    at = {"case-1": T0 + timedelta(minutes=7)}
    out = run_baseline(MOMENTUM_VERSION, cs, bars=bars, at=at)
    assert [d.direction for d in out] == ["down", "none"]
    assert out[1].ts == cs[1].move_start
    assert all(d.direction == "none" for d in run_baseline(MOMENTUM_VERSION, cs))
