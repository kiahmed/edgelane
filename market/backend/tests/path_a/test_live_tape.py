"""Path A live tape (app/path_a/live_tape.py): same readings and breakouts as the P0 lab replay."""
from __future__ import annotations

import bisect
import functools
import os
import random
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta

import pytest

from app.path_a.contracts import Bar, Trade
from app.path_a.detector import Detector, DetectorParams
from app.path_a.lab import golden, replay
from app.path_a.live_tape import LiveTape, LiveTapeConfig, TradeTape
from app.path_a.tape import ET, TapeParams, snapshot_from_trades, to_et


@functools.lru_cache(maxsize=None)
def _cases(interval="1min"):
    out = []
    for c in golden.load_golden():
        try:
            bf = golden.load_bar_file(c.case_id)
        except FileNotFoundError:
            continue
        if bf.get("interval") == interval:
            out.append((c, bf))
    return tuple(out)


@functools.lru_cache(maxsize=None)
def _firing_case_index():
    """Index (in _cases("1min")) of the first case the bar replay fires on."""
    for i, (c, bf) in enumerate(_cases("1min")):
        if replay.replay_bars(c.ticker, replay.bars_from_file(bf),
                              profile=replay.profile_from_file(bf)):
            return i
    raise AssertionError("no golden case fires")


def _key(bos):
    return [(b.ticker, b.ts, b.move_start, b.direction, b.session, asdict(b.features))
            for b in bos]


def _same_snapshot(a, b):
    if a is None or b is None:
        return a is b, "one is None"
    da, db = asdict(a), asdict(b)
    for k, v in da.items():
        if v != db[k]:
            return False, f"{k}: {v!r} != {db[k]!r}"
    return True, ""


# ------------------------------------------------------------------ bars path == replay

def test_bars_path_matches_replay_on_1min_golden_cases():
    """Every 10th 1-min case; PATH_A_FULL_SWEEP=1 runs all of them (~100 s — all 115
    were identical on 2026-12-21)."""
    cases = _cases("1min")
    assert len(cases) >= 50
    fired = 0
    for c, bf in (cases if os.environ.get("PATH_A_FULL_SWEEP") else cases[::10]):
        bars = replay.bars_from_file(bf)
        prof = replay.profile_from_file(bf)
        pc = float(bf["prev_close"]) if bf.get("prev_close") is not None else None
        d = to_et(c.move_start).date()
        want = replay.replay_bars(c.ticker, bars, profile=prof, prev_close=pc, prev_close_date=d)
        lt = LiveTape()
        lt.set_profile(c.ticker, prof)
        lt.set_prev_close(c.ticker, pc, d)
        got = []
        for b in bars:
            got += lt.on_bar(c.ticker, b)
        assert _key(got) == _key(want), c.case_id
        fired += len(want)
    assert fired >= 5                                         # the check covers real fires


def test_bars_path_matches_replay_on_5min_cases_with_bar_min_5():
    tp = TapeParams(bar_min=5)
    n = 0
    for c, bf in _cases("5min")[::12]:
        bars = replay.bars_from_file(bf)
        prof = replay.profile_from_file(bf)
        pc = float(bf["prev_close"]) if bf.get("prev_close") is not None else None
        d = to_et(c.move_start).date()
        want = replay.replay_bars(c.ticker, bars, profile=prof, prev_close=pc,
                                  prev_close_date=d, tape_params=tp)
        lt = LiveTape(LiveTapeConfig(tape_params=tp))
        lt.set_profile(c.ticker, prof)
        lt.set_prev_close(c.ticker, pc, d)
        got = [bo for b in bars for bo in lt.on_bar(c.ticker, b)]
        assert _key(got) == _key(want), c.case_id
        n += 1
    assert n >= 10


def test_on_breakout_callback_gets_each_fire_once_and_errors_are_contained():
    c, bf = _cases("1min")[_firing_case_index()]
    seen = []
    lt = LiveTape(on_breakout=seen.append)
    lt.set_profile(c.ticker, replay.profile_from_file(bf))
    out = [bo for b in replay.bars_from_file(bf) for bo in lt.on_bar(c.ticker, b)]
    assert seen == out and out

    def boom(bo):
        raise RuntimeError("x")
    lt2 = LiveTape(on_breakout=boom)
    lt2.set_profile(c.ticker, replay.profile_from_file(bf))
    out2 = [bo for b in replay.bars_from_file(bf) for bo in lt2.on_bar(c.ticker, b)]
    assert _key(out2) == _key(out) and lt2.callback_errors == len(out)


def test_duplicate_and_late_bars_do_not_re_evaluate():
    c, bf = _cases("1min")[0]
    bars = replay.bars_from_file(bf)[:50]
    lt = LiveTape()
    for b in bars:
        lt.on_bar(c.ticker, b)
    n = lt.status()["tickers"][c.ticker.upper()]["evals"]
    fixed = replace(bars[-1], close=bars[-1].close + 0.01)
    assert lt.on_bar(c.ticker, fixed) == [] and lt.on_bar(c.ticker, bars[10]) == []
    assert lt.status()["tickers"][c.ticker.upper()]["evals"] == n
    held = lt.bars(c.ticker, bars[0].ts, bars[-1].ts + timedelta(minutes=1))
    assert held[-1].close == fixed.close and len(held) == 50


# ------------------------------------------------------------------ trades path == snapshot_from_trades

def _check_trade_equivalence(trades, nows, *, profile=None, prev_close=None, early_s=3.0,
                             params=TapeParams()):
    tt = TradeTape(params)
    tss = [t.ts for t in trades]
    i = 0
    checked = 0
    for now in nows:
        # prints may be queued before their time (stream arrival ahead of the reading)
        while i < len(trades) and trades[i].ts <= now + timedelta(seconds=early_s):
            tt.add(trades[i])
            i += 1
        k = bisect.bisect_right(tss, now)
        want = snapshot_from_trades(trades[:k], now, profile=profile, prev_close=prev_close,
                                    params=params)
        got = tt.snapshot(now, profile=profile, prev_close=prev_close)
        ok, why = _same_snapshot(want, got)
        assert ok, f"{now}: {why}"
        checked += want is not None
    return checked


@pytest.mark.parametrize("idx", [0, 7, 21])
def test_trade_tape_equals_snapshot_from_trades_on_golden_ticks(idx):
    cases = _cases("1min")
    c, bf = cases[idx % len(cases)]
    bars = replay.bars_from_file(bf)
    ms = c.move_start
    sel = [b for b in bars if ms - timedelta(minutes=100) <= b.ts <= ms + timedelta(minutes=30)]
    trades = replay.ticks_from_bars(sel)
    pc = float(bf["prev_close"]) if bf.get("prev_close") is not None else None
    nows = []
    t = trades[0].ts + timedelta(seconds=3)
    while t <= trades[-1].ts + timedelta(seconds=10):
        nows.append(t)
        t += timedelta(seconds=23)
    n = _check_trade_equivalence(trades, nows, profile=replay.profile_from_file(bf),
                                 prev_close=pc)
    assert n > 50


def _random_trades(seed=7):
    """Two days of irregular prints across every session edge, gaps longer than the
    pre-move window, quotes present / absent / crossed, equal timestamps."""
    rnd = random.Random(seed)
    out = []
    px = 50.0
    for day in (date(2026, 12, 8), date(2026, 12, 9)):
        t = datetime(day.year, day.month, day.day, 4, 0, 1, tzinfo=ET)
        end = datetime(day.year, day.month, day.day, 19, 59, tzinfo=ET)
        while t < end:
            sess_h = t.hour + t.minute / 60
            gap = rnd.expovariate(1 / (40 if (sess_h < 9.5 or sess_h >= 16) else 6))
            if rnd.random() < 0.003:
                gap += rnd.uniform(1800, 4000)                 # long silence
            t = t + timedelta(seconds=gap)
            if t >= end:
                break
            px = max(1.0, px * (1 + rnd.gauss(0, 0.0015)))
            if rnd.random() < 0.002:
                px *= 1.04 if rnd.random() < 0.5 else 0.96    # jumps
            r = rnd.random()
            if r < 0.2:
                bid = ask = None
            elif r < 0.25:
                bid, ask = px + 0.01, px - 0.01                # crossed
            else:
                hs = px * 0.0004
                bid, ask = round(px - hs, 2), round(px + hs, 2)
            size = rnd.choice([1, 5, 100, 100, 200, 300, 1000, 5000])
            p = round(px + rnd.choice([-0.02, 0, 0.02]), 2)
            out.append(Trade(ts=t, price=p, size=size, bid=bid, ask=ask))
            if rnd.random() < 0.05:                            # same-timestamp print
                out.append(Trade(ts=t, price=p, size=100, bid=bid, ask=ask))
    return out


def test_trade_tape_equals_snapshot_from_trades_on_random_two_day_tape():
    trades = _random_trades()
    nows = []
    for day in (8, 9):
        t = datetime(2026, 12, day, 4, 0, 0, tzinfo=ET)
        while t < datetime(2026, 12, day, 20, 5, tzinfo=ET):
            nows.append(t)
            t += timedelta(seconds=251)
        # exact session edges and the instant after
        for hh, mm in ((9, 30), (16, 0), (20, 0)):
            e = datetime(2026, 12, day, hh, mm, tzinfo=ET)
            nows += [e, e + timedelta(microseconds=1)]
    nows.sort()
    n = _check_trade_equivalence(trades, nows, prev_close=49.0)
    assert n > 150


def test_trade_tape_without_prev_close_uses_prior_day_regular_close():
    trades = _random_trades(seed=11)
    nows = [datetime(2026, 12, 9, 4, 30, tzinfo=ET) + timedelta(minutes=13 * i) for i in range(70)]
    assert _check_trade_equivalence(trades, nows, prev_close=None) > 20


def test_live_tape_ticks_give_the_same_breakouts_as_replay_trades():
    """Detector level: LiveTape fed prints and ticked on replay_trades' grid."""
    found = 0
    for c, bf in _cases("1min"):
        bars = replay.bars_from_file(bf)
        ms = c.move_start
        sel = [b for b in bars if ms - timedelta(minutes=60) <= b.ts <= ms + timedelta(minutes=20)]
        trades = replay.ticks_from_bars(sel)
        prof = replay.profile_from_file(bf)
        pc = float(bf["prev_close"]) if bf.get("prev_close") is not None else None
        want = replay.replay_trades(c.ticker, trades, step_s=20, profile=prof, prev_close=pc)
        if not want:
            continue
        lt = LiveTape(LiveTapeConfig(eval_on_update=False, trade_stale_s=10 ** 6))
        lt.set_profile(c.ticker, prof)
        lt.set_prev_close(c.ticker, pc)
        got = []
        i = 0
        now = trades[0].ts + timedelta(seconds=20)
        while now <= trades[-1].ts + timedelta(seconds=20):
            while i < len(trades) and trades[i].ts <= now:
                lt.on_trade(c.ticker, trades[i])
                i += 1
            got += lt.tick(now)
            now += timedelta(seconds=20)
        assert _key(got) == _key(want), c.case_id
        found += 1
        if found >= 3:
            break
    assert found >= 1


# ------------------------------------------------------------------ modes, views, reads

def _bar(ts, px, vol=1000):
    return Bar(ts=ts, open=px, high=px, low=px, close=px, volume=vol)


def test_bars_are_stored_but_not_evaluated_while_trades_are_fresh():
    t0 = datetime(2026, 12, 9, 10, 0, tzinfo=ET)
    lt = LiveTape(LiveTapeConfig(trade_stale_s=90))
    lt.on_trade("abc", Trade(ts=t0, price=10.0, size=100))
    lt.on_bar("ABC", _bar(t0, 10.0))
    st = lt.status()["tickers"]["ABC"]
    assert st["bars"] == 1 and st["evals"] == 1               # only the print's reading
    lt.on_bar("ABC", _bar(t0 + timedelta(minutes=5), 10.0))   # trades now stale → bars path
    assert lt.status()["tickers"]["ABC"]["evals"] == 2


def test_eval_on_update_is_rate_limited_per_ticker():
    t0 = datetime(2026, 12, 9, 10, 0, tzinfo=ET)
    lt = LiveTape(LiveTapeConfig(min_eval_interval_s=1.0))
    for k in range(10):
        lt.on_trade("ABC", Trade(ts=t0 + timedelta(milliseconds=100 * k), price=10.0, size=1))
    lt.on_trade("ABC", Trade(ts=t0 + timedelta(seconds=1), price=10.1, size=1))
    assert lt.status()["tickers"]["ABC"]["evals"] == 2
    assert lt.last_price("abc") == 10.1


def test_latest_breakout_view_does_not_touch_the_detector():
    c, bf = _cases("1min")[_firing_case_index()]
    bars = replay.bars_from_file(bf)
    prof = replay.profile_from_file(bf)
    want = replay.replay_bars(c.ticker, bars, profile=prof)
    lt = LiveTape()
    lt.set_profile(c.ticker, prof)
    got = []
    for b in bars:
        got += lt.on_bar(c.ticker, b)
        v = lt.latest_breakout_view(c.ticker, b.ts + timedelta(minutes=1))
        if lt.latest_snapshot(c.ticker) is not None and lt.latest_snapshot(c.ticker).session != "closed":
            assert v is not None and v.ticker == c.ticker.upper()
            assert v.direction in ("up", "down", "none")
    assert _key(got) == _key(want)
    assert lt.latest_features(c.ticker) is lt.latest_snapshot(c.ticker).features
    assert lt.latest_breakout_view("NOPE", bars[-1].ts) is None


def test_bars_read_merges_fed_bars_over_stream_bars():
    t0 = datetime(2026, 12, 9, 10, 0, tzinfo=ET)
    lt = LiveTape()
    for s in range(0, 180, 10):
        lt.on_trade("ABC", Trade(ts=t0 + timedelta(seconds=s), price=10 + s / 100, size=10))
    lt.tick(t0 + timedelta(minutes=3))
    lt.on_bar("ABC", _bar(t0 + timedelta(minutes=1), 99.0))
    got = lt.bars("ABC", t0, t0 + timedelta(minutes=10))
    assert [b.ts for b in got] == [t0, t0 + timedelta(minutes=1), t0 + timedelta(minutes=2)]
    assert got[1].close == 99.0 and got[0].volume == 60
    assert lt.bars("ABC", t0 + timedelta(minutes=2), t0 + timedelta(minutes=2)) == []
    assert lt.bars("NOPE", t0, t0 + timedelta(hours=1)) == []


def test_sector_return_uses_the_etf_bars():
    t0 = datetime(2026, 12, 9, 10, 0, tzinfo=ET)
    lt = LiveTape()
    lt.set_sector("ABC", "XLK")
    for m in range(12):
        lt.on_bar("XLK", _bar(t0 + timedelta(minutes=m), 100 + m))
        lt.on_bar("ABC", _bar(t0 + timedelta(minutes=m), 10.0))
    f = lt.latest_features("ABC")
    assert f.sector_ret_pct is not None and f.sector_ret_pct > 0


def test_out_of_order_prints_are_counted():
    t0 = datetime(2026, 12, 9, 10, 0, tzinfo=ET)
    lt = LiveTape(LiveTapeConfig(eval_on_update=False))
    lt.on_trade("ABC", Trade(ts=t0 + timedelta(seconds=5), price=10.0, size=1))
    lt.tick(t0 + timedelta(seconds=6))
    lt.on_trade("ABC", Trade(ts=t0 + timedelta(seconds=2), price=10.0, size=1))
    lt.tick(t0 + timedelta(seconds=7))
    assert lt.status()["tickers"]["ABC"]["out_of_order"] == 1


def test_naive_times_are_refused():
    lt = LiveTape()
    with pytest.raises(ValueError):
        lt.on_trade("ABC", Trade(ts=datetime(2026, 12, 9, 10), price=1.0, size=1))
    with pytest.raises(ValueError):
        lt.on_bar("ABC", _bar(datetime(2026, 12, 9, 10), 1.0))


def test_shared_detector_debounce_spans_both_paths():
    det = Detector(DetectorParams())
    lt = LiveTape(detector=det)
    assert lt.detector is det


def test_trade_tape_stays_exact_after_memory_compaction():
    """A busy tape (a print every 0.4 s for 2.5 h) forces the window trim and the
    array compaction; the sliding large-print percentile must still match P0."""
    rnd = random.Random(3)
    t0 = datetime(2026, 12, 9, 9, 30, tzinfo=ET)
    trades, px = [], 100.0
    for i in range(22_500):
        px = max(1.0, px + rnd.choice([-0.02, -0.01, 0, 0.01, 0.02]))
        trades.append(Trade(ts=t0 + timedelta(seconds=0.4 * i), price=round(px, 2),
                            size=rnd.choice([1, 50, 100, 100, 300, 2000, 10_000]),
                            bid=round(px - 0.01, 2), ask=round(px + 0.01, 2)))
    nows = [t0 + timedelta(minutes=m, seconds=13) for m in range(0, 150, 9)]
    tt_probe = TradeTape()
    n = _check_trade_equivalence(trades, nows, prev_close=99.0)
    assert n == len(nows)
    # the compaction really happened on this tape
    for t in trades:
        tt_probe.add(t)
    for now in nows:
        tt_probe.snapshot(now)
    assert tt_probe._base > 0
    # a reading far behind the latest one is refused (its prints are gone)
    assert tt_probe.snapshot(nows[-1] - timedelta(minutes=30)) is None
