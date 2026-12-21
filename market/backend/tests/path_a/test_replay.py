"""Lab replay (spec §5A latency budget, §13 P0): no lookahead, lag, hits, false fires."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from datetime import timedelta

import pytest

from app.path_a.contracts import Bar, EventType, GoldenCase
from app.path_a.detector import DetectorParams
from app.path_a.lab import replay as R
from tests.path_a.test_tape import et, mk_bars


def _day(move_at=60, n=150, pct=0.6, k=6, vm=6.0, seed=3):
    """Regular session from 09:30 with one impulse starting at bar `move_at`."""
    mv = {i: (pct, vm) for i in range(move_at, move_at + k)}
    return mk_bars(et(2026, 12, 18, 9, 30), n, moves=mv, seed=seed)


def _case(cid="c1", move_start=None, direction="up", peak_min=10, session="regular"):
    return GoldenCase(case_id=cid, ticker="XYZ", move_start=move_start or et(2026, 12, 18, 10, 30),
                      session=session, direction=direction, move_pct=3.0, knowable=[],
                      fwd_ret_pct={}, peak_min=peak_min, giveback_pct=None,
                      character="impulse", event_type=EventType.EARNINGS)


def _file(bars, **kw):
    return {"case_id": "c1", "ticker": "XYZ", "tz": "America/New_York", "interval": "1min",
            "bars": [{"ts": b.ts.isoformat(), "open": b.open, "high": b.high, "low": b.low,
                      "close": b.close, "volume": b.volume} for b in bars], **kw}


def test_no_lookahead_prefix_equals_full():
    bars = _day()
    full = R.replay_bars("XYZ", bars)
    for cut in (61, 63, 70, 100):
        part = R.replay_bars("XYZ", bars[:cut])
        assert part == [b for b in full if b.ts <= bars[cut - 1].ts + timedelta(minutes=1)]


def test_future_bars_cannot_change_past_fires():
    bars = _day()
    base = R.replay_bars("XYZ", bars)
    assert base
    first = base[0]
    k = next(i for i, b in enumerate(bars) if b.ts + timedelta(minutes=1) == first.ts)
    poisoned = bars[: k + 1] + [replace(b, close=b.close * 3, high=b.high * 3, volume=10**8)
                                for b in bars[k + 1:]]
    assert R.replay_bars("XYZ", poisoned)[0] == first


def test_detection_lag_and_hit():
    bars = _day(move_at=60)                                     # impulse starts 10:30
    r = R.replay_case(_case(), bar_file=_file(bars))
    assert r.hit and r.breakout.direction == "up"
    assert 60 <= r.detect_lag_s <= 180                          # bar close + a bar or two
    assert r.features is r.breakout.features
    assert r.false_fires == 0 and r.quiet_minutes == pytest.approx(57)


def test_quiet_day_has_no_false_fires():
    bars = mk_bars(et(2026, 12, 18, 9, 30), 390, seed=11)
    r = R.replay_case(_case(direction="none"), bar_file=_file(bars))
    assert r.false_fires == 0 and not r.hit and r.quiet_minutes == 390


def test_score_case_buckets():
    bars = _day()
    c = _case(peak_min=10)
    bo = R.replay_bars("XYZ", bars)[0]
    early = replace(bo, ts=c.move_start - timedelta(minutes=20))
    edge = replace(bo, ts=c.move_start - timedelta(minutes=2))   # inside pre_tol → counts
    wrong = replace(bo, direction="down", ts=c.move_start + timedelta(minutes=1))
    late = replace(bo, ts=c.move_start + timedelta(minutes=40))
    r = R.score_case(c, bars, [early, wrong, edge, late])
    assert (r.false_fires, r.wrong_dir_fires, r.late_fires) == (1, 1, 1)
    assert r.hit and r.detect_lag_s == -120
    miss = R.score_case(c, bars, [late])
    assert not miss.hit and miss.detect_lag_s is None


def test_replay_case_intervals_and_prev_close():
    bars = _day()
    assert R.replay_case(_case(), bar_file=_file(bars, interval="30min")) is None
    assert R.replay_case(_case(), bar_file=_file(bars, interval="5min"),
                         intervals=("1min",)) is None
    assert R.replay_case(_case(), bar_file={"interval": "1min", "bars": []}) is None
    pm = mk_bars(et(2026, 12, 18, 7, 0), 90, base=100.0, vol=500,
                 moves={i: (1.0, 20.0) for i in range(60, 65)})
    c = _case(move_start=et(2026, 12, 18, 8, 0), session="premarket")
    hit = R.replay_case(c, bar_file=_file(pm, prev_close=100.0))
    assert hit.hit and hit.breakout.session == "premarket"
    # a prior close far away = a gap at first sight: one day-move fire at 07:02, never repeated
    far = R.replay_case(c, bar_file=_file(pm, prev_close=90.0))
    assert far.false_fires == 1 and far.breakouts[0].ts == et(2026, 12, 18, 7, 2)
    assert all(b.ts <= et(2026, 12, 18, 7, 2) or b.ts >= c.move_start for b in far.breakouts)


def test_profile_from_file():
    p = R.profile_from_file({"baseline_vol": {"10:00": 1200}, "baseline_n_days": 7})
    assert p.volume["10:00"] == 1200.0 and p.n_days == 7
    assert R.profile_from_file({}) is None
    q = R.profile_from_file({"baseline_absret": {"10:00": 0.2}})
    assert q.absret["10:00"] == 0.2 and q.volume_over(["10:00"]) is None


def test_run_golden_summary():
    hit_bars = _day(move_at=60)
    miss_bars = _day(move_at=60, vm=1.0)                        # no volume → no fire
    quiet = mk_bars(et(2026, 12, 18, 9, 30), 120, seed=5)
    cases = [_case("a"), _case("b"), _case("q", direction="none"), _case("skip"), _case("nf")]
    files = {"a": _file(hit_bars), "b": _file(miss_bars), "q": _file(quiet),
             "skip": _file(hit_bars, interval="30min")}
    s = R.run_golden(cases, bar_files=files)
    assert (s.n_cases, s.n_replayed, s.n_skipped) == (5, 3, 2)
    assert s.hit_rate == pytest.approx(0.5)
    assert s.median_lag_s == s.p95_lag_s == s.results[0].detect_lag_s
    assert s.false_fires == 0 and s.false_fires_per_quiet_hour == 0.0
    assert s.by_session["regular"]["n"] == 2


def test_tick_path_detects_with_signed_flow():
    bars = _day(move_at=60, n=75)
    ticks = R.ticks_from_bars(bars)
    assert ticks == R.ticks_from_bars(bars)                     # deterministic
    bos = R.replay_trades("XYZ", ticks, step_s=10)
    assert bos and bos[0].direction == "up"
    lag = (bos[0].ts - et(2026, 12, 18, 10, 30)).total_seconds()
    bar_lag = (R.replay_bars("XYZ", bars)[0].ts - et(2026, 12, 18, 10, 30)).total_seconds()
    assert 0 < lag <= bar_lag                                   # never later than the bar close
    assert bos[0].features.buy_sell_imbalance > 0.3


def test_tick_path_no_lookahead():
    ticks = R.ticks_from_bars(_day(move_at=60, n=75))
    full = R.replay_trades("XYZ", ticks, step_s=15)
    cut = ticks[: len(ticks) * 7 // 10]
    part = R.replay_trades("XYZ", cut, step_s=15)
    assert part == [b for b in full if b.ts <= cut[-1].ts + timedelta(seconds=15)]


def test_format_summary_mentions_the_numbers():
    s = R.run_golden([_case()], bar_files={"c1": _file(_day())})
    txt = R.format_summary(s)
    assert "hits 1/1" in txt and "c1" in txt and "quiet fires 0.00/h" in txt


def test_coarse_5min_case_replays_separately():
    """Older golden cases have 5-min bars: same rule, lag quantised, kept out of the headline."""
    m5 = [Bar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close, volume=b.volume)
          for b in mk_bars(et(2026, 12, 18, 9, 30), 30, vol=5000,
                           moves={12: (1.5, 4.0), 13: (1.5, 4.0)})]
    ts5 = [b.ts.replace(hour=9, minute=30) + timedelta(minutes=5 * i) for i, b in enumerate(m5)]
    m5 = [replace(b, ts=t) for b, t in zip(m5, ts5)]           # 09:30, 09:35, …
    c = _case(move_start=et(2026, 12, 18, 10, 30))             # bar 12 starts 10:30
    r = R.replay_case(c, bar_file=_file(m5, interval="5min"))
    assert r.interval == "5min" and r.hit and r.detect_lag_s == 300
    assert r.quiet_minutes == 55                                # 11 bars × 5 min before 10:27
    s = R.summarise([r])
    assert s.hit_rate is None and s.by_interval["5min"]["hits"] == 1   # headline = 1-min only


def _neg(cid="n1", move_start=None):
    c = _case(cid, move_start=move_start)
    return replace(c, source="negative", notes="trigger_dir=up")


def test_negative_case_scoring_and_precision():
    bars = _day(move_at=60)                                     # a burst at 10:30 that we fire on
    neg = R.replay_case(_neg(), bar_file=_file(bars))
    assert neg.negative and neg.neg_fired and not neg.hit and neg.detect_lag_s is None
    quiet = R.replay_case(_neg("n2"), bar_file=_file(mk_bars(et(2026, 12, 18, 9, 30), 150, seed=9)))
    assert quiet.negative and not quiet.neg_fired
    pos = R.replay_case(_case("p1"), bar_file=_file(bars))
    s = R.summarise([pos, neg, quiet])
    assert (s.n_neg, s.neg_fires) == (2, 1) and s.neg_fire_rate == 0.5
    assert s.hit_rate == 1.0 and s.precision == pytest.approx(0.5)   # 1 hit ÷ (1 hit + 1 neg fire)
    assert s.by_interval["1min"]["n"] == 1 and s.by_interval["1min"]["n_neg"] == 2


def test_time_split_never_puts_a_date_on_both_sides():
    days = [et(2026, 11, d, 10, 0) for d in (2, 2, 3, 4, 5, 5, 6)]
    cases = [_case(f"c{i}", move_start=t) for i, t in enumerate(days)] + [_neg("n", days[-1])]
    cut = R.time_split_date(cases, frac=2 / 3)                  # 5 dates → first 3 in sample
    assert cut == date(2026, 11, 5)
    ins, out = R.split_cases(cases, cut)
    assert {R.case_date(c) for c in ins}.isdisjoint({R.case_date(c) for c in out})
    assert len(ins) == 4 and len(out) == 4 and any(R.is_negative(c) for c in out)
    with pytest.raises(ValueError):
        R.time_split_date(cases[:2])
    assert R.HELD_OUT_FROM == date(2026, 12, 2)                 # fixed; research uses the same cut


def test_move_left_at_the_fire():
    bars = _day(move_at=60, pct=0.6, k=6)                       # +3.6 % from 10:30 to 10:36
    r = R.replay_case(_case(peak_min=10), bar_file=_file(bars))
    assert r.hit and 0.0 < r.move_left < 1.0                    # some of the move was still ahead
    assert r.fwd_to_peak_pct > 0 and r.fwd_30m_pct is not None
    s = R.summarise([r])
    assert s.median_move_left == r.move_left
    d = s.by_interval["1min"]
    assert {"median_move_left", "median_fwd_to_peak_pct", "median_fwd_30m_pct", "late_fires",
            "wrong_dir_fires", "false_fires_per_quiet_hour"} <= set(d)
    # a fire at the very top leaves nothing; a fire at the start leaves the whole move
    peak_ts = bars[66].ts
    left, to_peak, _ = R.tradeable_left(bars, peak_ts, bars[60].ts, bars[70].ts, "up", 1)
    assert left <= 0.05 and to_peak < 0.1
    left0, _, _ = R.tradeable_left(bars, bars[60].ts, bars[60].ts, bars[70].ts, "up", 1)
    assert left0 > 0.95


def test_format_summary_leads_with_negatives_and_labels_precision():
    s = R.run_golden([_case(), _neg("n1")], bar_files={"c1": _file(_day()), "n1": _file(_day())})
    txt = R.format_summary(s)
    first = txt.splitlines()[1]
    assert first.index("negatives fired") < first.index("hits") and "set-mix, not live" in first
    assert "move left at fire" in first and "late" in first and "wrong-dir" in first
