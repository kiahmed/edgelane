"""Golden set labelling + storage (spec §7.4). Synthetic bars only — no network."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.path_a.contracts import Bar, EventType, GoldenCase, NewsItem, Source
from app.path_a.lab import golden as G

ET = G.ET


def at(h, m, day=18, month=12):
    return datetime(2026, month, day, h, m, tzinfo=ET)


def series(start: datetime, closes, step=1, vol=1000):
    """Bars whose open is the previous close (first open = first close)."""
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append(Bar(ts=start + timedelta(minutes=i * step), open=o, high=max(o, c),
                       low=min(o, c), close=c, volume=vol))
        prev = c
    return out


# ── move detection ───────────────────────────────────────────────────────────

def test_gap_move_starts_after_last_near_bar():
    closes = [100.1] * 10 + [101.5, 103.2, 104.0]          # 04:00 … 04:12
    mv = G.find_gap_move(series(at(4, 0), closes), prev_close=100.0)
    assert mv is not None and mv.kind == "gap" and mv.direction == "up"
    assert mv.move_start == at(4, 10)                      # bar after the last near bar
    assert mv.anchor_price == pytest.approx(100.1)
    assert mv.start_price == pytest.approx(100.1)          # open of the 04:10 bar
    assert mv.cross_ts == at(4, 11)


def test_gap_already_in_place_at_first_print_anchors_on_prev_close():
    mv = G.find_gap_move(series(at(4, 0), [105.0, 105.2, 105.1]), prev_close=100.0)
    assert mv.move_start == at(4, 0)
    assert mv.anchor_price == 100.0 and mv.start_price == 105.0


def test_gap_move_down():
    mv = G.find_gap_move(series(at(9, 30), [99.8, 99.5, 98.0, 96.5]), prev_close=100.0)
    assert mv.direction == "down" and mv.move_start == at(9, 32)


def test_premarket_drift_has_no_build_limit():
    closes = [100.0 - 0.02 * i for i in range(200)]       # −4 % drifting in from 04:00
    mv = G.find_gap_move(series(at(4, 0), closes), prev_close=100.0)
    assert mv is not None and mv.direction == "down"
    assert G.session_of(mv.cross_ts) == "premarket"


def test_slow_grind_is_not_a_gap_move():
    closes = [100.0 + 0.02 * i for i in range(200)]       # +4 % over 200 min
    assert G.find_gap_move(series(at(9, 30), closes), prev_close=100.0) is None


def test_no_move_below_threshold():
    assert G.find_gap_move(series(at(9, 30), [100, 101, 102, 102.5]), prev_close=100.0) is None


def test_scan_window_respected():
    bars = series(at(15, 50), [100.0] * 10 + [104.0] * 5)  # crosses at 16:00
    assert G.find_gap_move(bars, 100.0, scan_to=at(16, 0)) is None
    assert G.find_gap_move(bars, 100.0, scan_from=at(16, 0)).move_start == at(16, 0)


def test_intraday_move_from_window_low():
    mv = G.find_intraday_move(series(at(11, 0), [102.0, 101.0, 100.0, 100.5, 101.5, 103.2]))
    assert mv.kind == "intraday" and mv.direction == "up"
    assert mv.anchor_price == 100.0 and mv.move_start == at(11, 3)
    assert mv.cross_ts == at(11, 5)


def test_intraday_lookback_limits_anchor():
    closes = [100.0] + [102.0] * 70 + [103.5]
    assert G.find_intraday_move(series(at(10, 0), closes), lookback_min=60) is None


# ── labels ───────────────────────────────────────────────────────────────────

def test_price_at_uses_bar_end():
    bars = series(at(10, 0), [1.0, 2.0, 3.0])
    assert G.price_at(bars, at(10, 0), 1) is None
    assert G.price_at(bars, at(10, 1), 1) == 1.0          # 10:00 bar ended at 10:01
    assert G.price_at(bars, at(10, 2), 1) == 2.0


def _impulse_bars():
    # 09:30 at 100; +5 % peak at 09:40; back to 101 by 10:20; flat to the close.
    closes = [100.0] + [100.0 + 0.5 * i for i in range(1, 11)]
    closes += [105.0 - 0.1 * i for i in range(1, 41)]
    closes += [101.0] * (390 - len(closes))
    return series(at(9, 30), closes)


def test_label_impulse():
    mv = G.Move(move_start=at(9, 31), direction="up", anchor_price=100.0, start_price=100.0,
                cross_ts=at(9, 36), kind="gap")
    lab = G.label_move(_impulse_bars(), mv, close_ts=at(16, 0))
    assert lab.move_pct == pytest.approx(5.0)
    assert lab.peak_min == 9                               # the 09:40 bar
    assert lab.fwd_ret_pct["15m"] == pytest.approx(4.5)    # close of 09:45 bar = 104.5
    assert lab.fwd_ret_pct["close"] == pytest.approx(1.0)
    # give-back at 09:41 + 30 → close of the 10:10 bar = 102 → 3 of 5 = 60 %
    assert lab.giveback_pct == pytest.approx(60.0)
    assert lab.retained == pytest.approx(0.2)
    assert lab.character == "impulse"


def test_label_trend_day():
    closes = [100.0] + [100.0 + 0.3 * i for i in range(1, 390)]
    mv = G.Move(at(9, 31), "up", 100.0, 100.0, at(9, 40), "gap")
    lab = G.label_move(series(at(9, 30), closes), mv, close_ts=at(16, 0))
    assert lab.giveback_pct < 0                            # kept going past the window peak
    assert lab.retained > 1
    assert lab.character == "trend_day"


def test_label_down_move_signs():
    closes = [100.0] + [100.0 - 0.5 * i for i in range(1, 9)] + [96.0] * 380
    mv = G.Move(at(9, 31), "down", 100.0, 100.0, at(9, 36), "gap")
    lab = G.label_move(series(at(9, 30), closes), mv, close_ts=at(16, 0))
    assert lab.move_pct == pytest.approx(4.0)
    assert lab.fwd_ret_pct["60m"] == pytest.approx(-4.0)
    assert lab.giveback_pct == pytest.approx(0.0)
    assert lab.character == "trend_day"


def test_giveback_none_when_bars_end_early():
    mv = G.Move(at(9, 31), "up", 100.0, 100.0, at(9, 32), "gap")
    lab = G.label_move(series(at(9, 30), [100.0, 102.0, 104.0, 104.0]), mv, close_ts=at(16, 0))
    assert lab.giveback_pct is None


def test_after_hours_move_closes_next_session():
    day1 = series(at(16, 0, day=17), [100.0, 104.0, 105.0] + [105.0] * 60)
    day2 = series(at(9, 30, day=18), [103.0] * 390)
    bars = day1 + day2
    mv = G.find_gap_move(bars, 100.0, scan_from=at(16, 0, day=17), scan_to=at(16, 0))
    assert G.session_of(mv.move_start) == "after"
    lab = G.label_move(bars, mv, close_ts=at(16, 0), interval_min=1)
    assert lab.fwd_ret_pct["close"] == pytest.approx(3.0)


def test_label_on_5min_bars():
    closes = [100.0, 102.0, 104.0, 104.5, 103.0] + [102.0] * 80
    bars = series(at(9, 30), closes, step=5)
    mv = G.find_gap_move(bars, 100.0)
    lab = G.label_move(bars, mv, close_ts=at(16, 0), interval_min=5)
    assert mv.move_start == at(9, 35)
    assert mv.start_price == 100.0
    assert lab.fwd_ret_pct["15m"] == pytest.approx(4.5)   # 09:45 bar ends 09:50 → 104.5


@pytest.mark.parametrize("move,ret,gb,pk,want", [
    (5, 0.95, 10, 5, "trend_day"),
    (5, 0.95, None, 5, "trend_day"),
    (5, 0.95, 50, 5, "impulse"),
    (5, 0.3, 10, 20, "impulse"),
    (5, 0.3, 10, 45, "unclear"),
    (5, 0.7, 20, 10, "unclear"),
    (5, None, 20, 10, "unclear"),
])
def test_character_rule(move, ret, gb, pk, want):
    assert G.classify_character(move, ret, gb, pk) == want


def test_regime_and_session():
    assert G.regime_from_return(0.5) == "up"
    assert G.regime_from_return(-0.41) == "down"
    assert G.regime_from_return(0.1) == "none"
    assert G.regime_from_return(None) is None
    assert G.session_of(at(9, 29)) == "premarket"
    assert G.session_of(at(9, 30)) == "regular"
    assert G.session_of(at(16, 0)) == "after"


def test_regime_at_uses_only_bars_before_move_start():
    prev_close_ts = at(16, 0, day=17)
    qqq = series(at(4, 0), [500.0, 501.0, 503.0]) + series(at(10, 0), [490.0])  # later crash
    assert G.regime_at(qqq, 500.0, prev_close_ts, at(4, 3)) == "up"        # 503 = +0.6 %
    assert G.regime_at(qqq, 500.0, prev_close_ts, at(4, 2)) == "none"      # 501 = +0.2 %
    assert G.regime_at(qqq, 500.0, prev_close_ts, at(11, 0)) == "down"


def test_regime_at_flat_when_no_print_since_close():
    qqq = series(at(15, 58, day=17), [500.0, 510.0])       # last bar is the close itself
    assert G.regime_at(qqq, 510.0, at(16, 0, day=17), at(4, 0)) == "none"
    assert G.regime_at([], 510.0, at(16, 0, day=17), at(4, 0)) is None


def test_infer_interval_and_baseline():
    assert G.infer_interval_min(series(at(9, 30), [1, 2, 3], step=5)) == 5
    d1 = series(at(9, 30), [1, 1], vol=10)
    d2 = series(at(9, 30, day=17), [1, 1], vol=30)
    d3 = series(at(9, 30, day=16), [1, 1], vol=20)
    assert G.baseline_volume([d1, d2, d3]) == {"09:30": 20, "09:31": 20}


# ── storage + no look-ahead ──────────────────────────────────────────────────

def _news(ts, headline="NVDA beats estimates"):
    return NewsItem(ticker="NVDA", event_type=EventType.EARNINGS, headline=headline,
                    published_at=ts, direction="up", relevance=1.0, novelty=1.0,
                    credibility=0.8, sources=[Source(url="https://x.test/a", publisher="wire",
                                                     published_at=ts, quote=headline,
                                                     verified=True)], origin="golden")


def _case(knowable, ms=None):
    ms = ms or at(7, 42)
    return GoldenCase(case_id=G.make_case_id("NVDA", ms), ticker="NVDA", move_start=ms,
                      session="premarket", direction="up", move_pct=4.2, knowable=knowable,
                      fwd_ret_pct={"15m": 1.0, "30m": 1.5, "60m": 0.5, "close": -0.2},
                      peak_min=12, giveback_pct=55.0, character="impulse",
                      event_type=EventType.EARNINGS, regime="up", source="scan",
                      notes="kind=gap; prev_close=100.0; anchor=100.0; start=102.0")


def test_jsonl_round_trip(tmp_path):
    c = _case([_news(at(7, 0))])
    p = tmp_path / "g.jsonl"
    assert G.save_cases([c], p) == 1
    (back,) = G.load_cases(p)
    assert back == c
    assert back.move_start.utcoffset() == timedelta(hours=-5)
    assert back.event_type is EventType.EARNINGS
    assert back.knowable[0].event_type is EventType.EARNINGS
    assert back.knowable[0].sources[0].verified is True
    line = p.read_text().strip()
    assert '"event_type":"earnings"' in line and "-05:00" in line


def test_round_trip_converts_other_zones_to_et(tmp_path):
    utc_ms = at(7, 42).astimezone(timezone.utc)
    p = tmp_path / "g.jsonl"
    G.save_cases([_case([], ms=utc_ms)], p)
    (back,) = G.load_cases(p)
    assert back.move_start == utc_ms and back.move_start.tzinfo == ET


def test_save_orders_deterministically(tmp_path):
    p = tmp_path / "g.jsonl"
    G.save_cases([_case([], ms=at(8, 0)), _case([], ms=at(7, 0))], p)
    assert [c.move_start for c in G.load_cases(p)] == [at(7, 0), at(8, 0)]


@pytest.mark.parametrize("ts", [at(7, 42), at(7, 43), None])
def test_no_lookahead_rule_rejects(ts, tmp_path):
    c = _case([_news(ts)])
    with pytest.raises(ValueError):
        G.validate_case(c)
    with pytest.raises(ValueError):
        G.save_cases([c], tmp_path / "g.jsonl")
    assert not (tmp_path / "g.jsonl").exists()


def test_no_lookahead_rejects_naive():
    with pytest.raises(ValueError):
        G.validate_case(_case([_news(datetime(2026, 12, 18, 7, 0))]))


def test_knowable_before_filters():
    items = [_news(at(7, 0)), _news(at(7, 42)), _news(at(8, 0)), _news(None)]
    assert [n.published_at for n in G.knowable_before(items, at(7, 42))] == [at(7, 0)]


def test_bar_file_is_gzipped_and_plain_json_still_reads(tmp_path):
    import gzip
    import json
    bars = series(at(9, 30), [100.0, 101.0])
    (tmp_path / "OLD-1.json").write_text(json.dumps(
        {"case_id": "OLD-1", "interval": "1min", "bars": [G.bar_to_dict(b) for b in bars]}))
    assert [b.close for b in G.load_bars("OLD-1", tmp_path)] == [100.0, 101.0]
    p = G.save_bar_file("OLD-1", "X", bars, "1min", bars_dir=tmp_path)
    assert p.name == "OLD-1.json.gz" and not (tmp_path / "OLD-1.json").exists()
    assert json.loads(gzip.decompress(p.read_bytes()))["case_id"] == "OLD-1"
    first = p.read_bytes()
    G.save_bar_file("OLD-1", "X", bars, "1min", bars_dir=tmp_path)
    assert p.read_bytes() == first                       # deterministic (mtime=0)
    with pytest.raises(FileNotFoundError):
        G.load_bar_file("MISSING", tmp_path)


def test_bar_file_round_trip(tmp_path):
    bars = series(at(9, 30), [100.0, 101.23456, 102.0])
    G.save_bar_file("NVDA-20261218-0930", "NVDA", bars, "1min",
                    {"prev_close": 99.0, "baseline_vol": {"09:30": 5}}, bars_dir=tmp_path)
    d = G.load_bar_file("NVDA-20261218-0930", tmp_path)
    assert d["interval"] == "1min" and d["prev_close"] == 99.0 and d["tz"] == "America/New_York"
    back = G.load_bars("NVDA-20261218-0930", tmp_path)
    assert [b.ts for b in back] == [b.ts for b in bars]
    assert back[1].close == pytest.approx(101.2346)


def test_case_prices_and_held_fraction():
    c = _case([])
    assert G.case_prices(c) == {"prev_close": 100.0, "anchor": 100.0, "start": 102.0}
    # 60m: 102 × 1.005 = 102.51 → 2.51 % of a 4.2 % move
    assert G.held_fraction(c, "60m") == pytest.approx(2.51 / 4.2, abs=1e-3)
    assert G.held_fraction(c, "1d") is None


def test_case_id_is_deterministic():
    assert G.make_case_id("nvda", at(7, 5)) == "NVDA-20261218-0705"


# ── the committed golden file itself (skipped until built) ───────────────────

def test_golden_v1_file_obeys_no_lookahead():
    if not G.GOLDEN_V1.exists():
        pytest.skip("golden_v1.jsonl not built")
    cases = G.load_cases()
    assert cases
    ids = set()
    for c in cases:
        G.validate_case(c)
        assert c.case_id not in ids
        ids.add(c.case_id)
        assert all(n.published_at < c.move_start for n in c.knowable)
        assert G.bar_file_path(c.case_id) is not None
        assert c.direction in ("up", "down") and c.move_pct > 0


def test_overnight_and_weekend_bars_dropped():
    bars = (series(at(19, 58, day=14), [1.0, 1.0, 1.0, 1.0])       # 19:58 … 20:01 Monday
            + series(at(21, 0, day=13), [1.0]))                       # Sunday evening
    kept = G.extended_hours_only(bars)
    assert [b.ts for b in kept] == [at(19, 58, day=14), at(19, 59, day=14)]
    assert G.in_extended_hours(at(4, 0)) and not G.in_extended_hours(at(3, 59))


# ── negative cases (false breakouts) ─────────────────────────────────────────

def _quiet_then(tail_closes, tail_vol, pre=70):
    """70 quiet 1-min bars at 100 (volume 1000), then the tail."""
    bars = series(at(10, 0), [100.0] * pre, vol=1000)
    t0 = bars[-1].ts + timedelta(minutes=1)
    tail = series(t0, tail_closes, vol=tail_vol)
    return bars + [Bar(ts=tail[0].ts, open=100.0, high=max(100.0, tail[0].close),
                       low=min(100.0, tail[0].close), close=tail[0].close,
                       volume=tail_vol)] + tail[1:]


def test_false_breakout_found_when_it_fizzles():
    pop = [100.0 + 0.17 * i for i in range(1, 11)]      # +1.7 % in 10 min
    fade = [101.7 - 0.1 * i for i in range(1, 61)]                   # drifts back
    bars = _quiet_then(pop + fade, tail_vol=5000)
    mv = G.find_false_breakout(bars, interval_min=1)
    assert mv is not None and mv.kind == "trigger" and mv.direction == "up"
    # +1.53 % already at 11:18 vs the 11:09 open (window 11:09 … 11:18)
    assert mv.move_start == at(11, 9) and mv.cross_ts == at(11, 18)
    lab = G.label_move(bars, mv, close_ts=at(16, 0))
    assert lab.move_pct < G.THRESHOLD_PCT
    assert G.actual_direction(lab.fwd_ret_pct) == "down"            # ended below the start


def test_real_move_is_not_a_negative():
    pop = [100.0 + 0.17 * i for i in range(1, 11)]
    run = [101.7 + 0.1 * i for i in range(1, 31)]                    # → 104.7: a 3 %+ move
    assert G.find_false_breakout(_quiet_then(pop + run, tail_vol=5000), interval_min=1) is None


def test_no_trigger_without_volume():
    pop = [100.0 + 0.17 * i for i in range(1, 11)] + [101.0] * 30
    assert G.find_false_breakout(_quiet_then(pop, tail_vol=1000), interval_min=1) is None


def test_trigger_uses_time_of_day_baseline():
    pop = [100.0 + 0.17 * i for i in range(1, 11)] + [101.0] * 30
    bars = _quiet_then(pop, tail_vol=5000)
    heavy = {f"{h:02d}:{m:02d}": 10_000 for h in range(10, 12) for m in range(60)}
    assert G.find_false_breakout(bars, interval_min=1, baseline_vol=heavy) is None
    light = {k: 1000 for k in heavy}
    assert G.find_false_breakout(bars, interval_min=1, baseline_vol=light) is not None


def test_actual_direction_band():
    assert G.actual_direction({"60m": 0.4}) == "none"
    assert G.actual_direction({"60m": -0.6}) == "down"
    assert G.actual_direction({}) == "none"


def test_trigger_direction_and_held_fraction_for_negative():
    c = _case([])
    c.notes = "negative; trigger_dir=up; kind=trigger; prev_close=100; anchor=100; start=100"
    c.direction = "down"
    c.fwd_ret_pct = {"60m": -0.5}
    c.move_pct = 2.0
    assert G.trigger_direction(c) == "up"
    assert G.held_fraction(c, "60m") == pytest.approx(-0.25)
    assert G.make_case_id("NVDA", at(7, 5), negative=True) == "NVDA-20261218-0705-N"


def test_golden_v1_neg_file_shape():
    if not G.GOLDEN_V1_NEG.exists():
        pytest.skip("golden_v1_neg.jsonl not built")
    neg = G.load_cases(G.GOLDEN_V1_NEG)
    assert neg and all(G.is_negative(c) and c.case_id.endswith("-N") for c in neg)
    for c in neg:
        G.validate_case(c)
        assert c.move_pct < G.THRESHOLD_PCT
        assert G.bar_file_path(c.case_id) is not None
    allc = G.load_golden()
    assert len(allc) == len(neg) + len(G.load_cases())
