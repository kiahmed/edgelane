"""Breakout detector (spec §5A step 1): thresholds, sessions, share floor, debounce."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.path_a.detector import (Detector, DetectorParams, evaluate, fires, impulse_fires,
                                 to_breakout, volume_ratio)
from app.path_a.tape import TodProfile, minute_key, snapshot_from_bars
from tests.path_a.test_tape import et, mk_bars

P = DetectorParams()


def _regular(moves, n=60, vol=1000):
    return mk_bars(et(2026, 12, 18, 9, 30), n, vol=vol, moves=moves)


def _impulse(start=55, k=5, pct=0.6, vm=6.0):
    return {i: (pct, vm) for i in range(start, start + k)}


def test_impulse_fires_on_move_and_volume():
    s = snapshot_from_bars(_regular(_impulse()))
    assert evaluate(s, "XYZ", P) == "impulse"
    bo = to_breakout(s, "xyz", "impulse")
    assert bo.ticker == "XYZ" and bo.direction == "up" and bo.session == "regular"
    assert bo.move_start == et(2026, 12, 18, 10, 25) and bo.ts == et(2026, 12, 18, 10, 30)


def test_impulse_needs_both_move_and_volume():
    assert not fires(snapshot_from_bars(_regular(_impulse(vm=1.0))), "X", P)   # price only
    vol_only = {i: (0.0, 6.0) for i in range(55, 60)}
    assert not fires(snapshot_from_bars(_regular(vol_only)), "X", P)            # volume only


def test_impulse_absolute_floor_and_param_thresholds():
    small = snapshot_from_bars(_regular(_impulse(pct=0.1)))   # 0.5 % total: z big, below floor
    assert abs(small.features.move_z) >= P.move_x
    assert not fires(small, "X", P)
    assert fires(small, "X", DetectorParams(min_move_pct=0.3))
    big = snapshot_from_bars(_regular(_impulse()))
    assert not fires(big, "X", DetectorParams(move_x=1e6))
    assert not fires(big, "X", DetectorParams(volume_y=50))


def test_impulse_down_move():
    s = snapshot_from_bars(_regular(_impulse(pct=-0.6)))
    assert evaluate(s, "X", P) == "impulse" and to_breakout(s, "X").direction == "down"


def test_open_uses_tod_baseline_or_nothing():
    pre = mk_bars(et(2026, 12, 18, 9, 0), 30, vol=50)
    reg = mk_bars(et(2026, 12, 18, 9, 30), 3, base=pre[-1].close, vol=5000,
                  moves={0: (0.5, 1), 1: (0.5, 1), 2: (0.5, 1)})
    s = snapshot_from_bars(pre + reg)
    assert s.premove_n == 0 and volume_ratio(s, P) is None
    assert not impulse_fires(s, P)                            # no baseline → no impulse
    prof = TodProfile(volume={minute_key(b.ts): 1000.0 for b in reg})
    s2 = snapshot_from_bars(pre + reg, profile=prof)
    assert volume_ratio(s2, P) == pytest.approx(s2.features.rel_volume)


def _premarket(pct_gap=0.0, moves=None, vol=500, prev=100.0, n=60):
    return mk_bars(et(2026, 12, 18, 7, 0), n, base=prev * (1 + pct_gap / 100), vol=vol,
                   moves=moves)


def test_premarket_day_move_floor_volume_and_threshold():
    mv = {i: (1.0, 20.0) for i in range(55, 60)}               # +5 %, 10k shares/min
    s = snapshot_from_bars(_premarket(moves=mv), prev_close=100.0)
    assert s.session == "premarket" and s.session_pct > 3
    assert evaluate(s, "X", P) == "day_move"
    bo = to_breakout(s, "X", "day_move")
    assert bo.session == "premarket" and bo.direction == "up"
    assert bo.move_start == et(2026, 12, 18, 7, 55)           # the first bar past 1 % from the close
    assert not fires(s, "X", DetectorParams(ext_min_shares=10**7))          # share floor
    assert not fires(s, "X", DetectorParams(min_shares_by_ticker={"X": 10**7}))
    assert fires(s, "Y", DetectorParams(min_shares_by_ticker={"X": 10**7}))
    assert not fires(s, "X", DetectorParams(day_move_pct=8.0))              # the 3–5 % knob
    assert not fires(s, "X", DetectorParams(ext_volume_multiple=50))        # Reflex's 3× pace


def test_premarket_thin_prints_never_fire():
    mv = {i: (1.0, 1.0) for i in range(55, 60)}                # +5 % on ~500 shares/min
    s = snapshot_from_bars(_premarket(moves=mv, vol=100), prev_close=100.0)
    assert s.window_shares < P.ext_min_shares and not fires(s, "X", P)


def test_day_move_must_hold():
    bars = _premarket(moves={58: (1.0, 20.0), 59: (3.5, 20.0)})     # only the last close is past 3 %
    s = snapshot_from_bars(bars, prev_close=100.0)
    assert s.session_pct > 3 and abs(s.session_pct_hold) < 3 and not fires(s, "X", P)


def test_gap_fires_once_per_day_not_every_debounce():
    bars = _premarket(pct_gap=6.0, vol=20000, n=120)
    det = Detector(DetectorParams(debounce_min=5))
    fired = [b for i in range(len(bars))
             if (b := det.step("X", snapshot_from_bars(bars[: i + 1], prev_close=100.0)))]
    assert len(fired) == 1 and fired[0].ts == et(2026, 12, 18, 7, 2)        # 2-min hold
    assert fired[0].move_start == et(2026, 12, 18, 7, 0) and fired[0].direction == "up"


def test_after_hours_measured_from_todays_close():
    reg = mk_bars(et(2026, 12, 18, 15, 30), 30, base=100.0)
    ah = mk_bars(et(2026, 12, 18, 16, 0), 30, base=reg[-1].close, vol=300,
                 moves={i: (1.0, 50.0) for i in range(25, 30)})
    s = snapshot_from_bars(reg + ah, prev_close=50.0)           # prior close ignored after 16:00
    assert s.session == "after" and 4 < s.session_pct < 6
    assert evaluate(s, "X", P) == "day_move"
    assert not fires(s, "X", DetectorParams(after_hours=False))


def test_closed_never_fires():
    bars = mk_bars(et(2026, 12, 18, 20, 0), 30, vol=10**6,
                   moves={i: (2.0, 10.0) for i in range(25, 30)})
    s = snapshot_from_bars(bars, prev_close=50.0)
    assert s.session == "closed" and evaluate(s, "X", P) is None
    with pytest.raises(ValueError):
        to_breakout(s, "X")


def _fires_over(bars, det, ticker="X", start=30):
    return [b for i in range(start, len(bars))
            if (b := det.step(ticker, snapshot_from_bars(bars[: i + 1])))]


def test_debounce_per_ticker():
    mv = {**_impulse(start=40, pct=0.4), **_impulse(start=60, pct=0.4)}   # two fresh impulses
    bars = _regular(mv, n=80)
    first = [b.ts for b in _fires_over(bars, Detector(DetectorParams(debounce_min=15)))]
    assert len(first) == 2
    assert et(2026, 12, 18, 10, 11) <= first[0] <= et(2026, 12, 18, 10, 15)
    assert et(2026, 12, 18, 10, 31) <= first[1] <= et(2026, 12, 18, 10, 35)
    long = [b.ts for b in _fires_over(bars, Detector(DetectorParams(debounce_min=30)))]
    assert long == first[:1]                                    # second impulse inside 30 min
    det = Detector(DetectorParams(debounce_min=30))
    _fires_over(bars[:46], det, "X")
    assert det.step("Y", snapshot_from_bars(bars[:45])) is not None   # independent ticker
    assert det.step("X", None) is None


def test_sustained_trend_is_one_event():
    bars = _regular(_impulse(start=40, k=25, pct=0.4), n=70)    # +10 % grind from 10:10
    fired = _fires_over(bars, Detector(DetectorParams(debounce_min=15)))
    routes = [b.ts for b in fired]
    assert len(fired) <= 2 and routes[0] <= et(2026, 12, 18, 10, 15)


def test_day_move_stale_drift_is_not_a_breakout():
    # a slow drift from the close that finally crosses 3 % 40 min after it left the 1 % band
    drift = {**{i: (0.06, 1.0) for i in range(10, 55)},          # ~ +2.7 % over 45 min …
             **{i: (0.2, 10.0) for i in range(55, 60)}}          # … then a small burst on volume
    bars = _premarket(moves=drift, vol=2000)
    s = snapshot_from_bars(bars, prev_close=100.0)
    assert s.session_pct > 3 and (s.features.ts - s.day_move_start) > timedelta(minutes=30)
    assert evaluate(s, "X", P) is None
    assert evaluate(s, "X", DetectorParams(day_move_max_age_min=None)) == "day_move"
