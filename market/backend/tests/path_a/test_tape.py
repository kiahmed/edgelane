"""Tape engine (spec §5B): signing, imbalance, large prints, VWAP, baselines, sessions."""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.path_a.contracts import Bar, Trade
from app.path_a import tape as T

ET = ZoneInfo("America/New_York")


def et(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=ET)


def mk_bars(start: datetime, n: int, *, base: float = 100.0, vol: int = 1000,
            seed: int = 1, noise_pct: float = 0.02, moves: dict | None = None) -> list[Bar]:
    """Deterministic 1-min bars: a quiet random walk; `moves` = {i: (pct, vol_mult)}."""
    rnd = random.Random(seed)
    moves = moves or {}
    out, px = [], base
    for i in range(n):
        step, vm = moves.get(i, (rnd.uniform(-noise_pct, noise_pct), 1.0))
        o = px
        c = px * (1 + step / 100)
        hi, lo = max(o, c) * 1.0001, min(o, c) * 0.9999
        out.append(Bar(ts=start + timedelta(minutes=i), open=o, high=hi, low=lo, close=c,
                       volume=int(vol * vm * rnd.uniform(0.8, 1.2))))
        px = c
    return out


# ---------------------------------------------------------------- sessions

@pytest.mark.parametrize("hm,sess", [
    ((3, 59), "closed"), ((4, 0), "premarket"), ((9, 29), "premarket"),
    ((9, 30), "regular"), ((15, 59), "regular"), ((16, 0), "after"),
    ((19, 59), "after"), ((20, 0), "closed")])
def test_session_boundaries(hm, sess):
    assert T.session_of(et(2026, 12, 18, *hm)) == sess


def test_session_converts_from_utc_both_dst_sides():
    assert T.session_of(datetime(2026, 12, 18, 14, 30, tzinfo=timezone.utc)) == "regular"   # EST
    assert T.session_of(datetime(2026, 12, 18, 14, 29, 59, tzinfo=timezone.utc)) == "premarket"
    assert T.session_of(datetime(2026, 7, 14, 13, 30, tzinfo=timezone.utc)) == "regular"    # EDT
    assert T.session_of(datetime(2026, 7, 14, 20, 0, tzinfo=timezone.utc)) == "after"


def test_naive_datetime_refused():
    with pytest.raises(ValueError):
        T.session_of(datetime(2026, 12, 18, 10, 0))


# ---------------------------------------------------------------- signing

@pytest.mark.parametrize("price,bid,ask,want", [
    (10.02, 10.00, 10.02, 1), (10.05, 10.00, 10.02, 1),     # at / above the ask
    (10.00, 10.00, 10.02, -1), (9.98, 10.00, 10.02, -1),     # at / below the bid
    (10.01, 10.00, 10.02, 0),                                # between → tick rule
    (10.00, 10.00, 10.00, 0), (10.00, 10.01, 10.00, 0),     # locked / crossed
    (10.02, None, 10.02, 1), (10.00, 10.00, None, -1), (10.0, None, None, 0)])
def test_quote_sign(price, bid, ask, want):
    assert T.quote_sign(price, bid, ask) == want


def _tr(sec, price, size=100, bid=None, ask=None):
    return Trade(ts=et(2026, 12, 18, 10, 0) + timedelta(seconds=sec), price=price,
                 size=size, bid=bid, ask=ask)


def test_tick_rule_and_zero_tick_carry():
    ts = [_tr(0, 10.0), _tr(1, 10.1), _tr(2, 10.1), _tr(3, 10.0), _tr(4, 10.0)]
    assert T.sign_trades(ts) == [0, 1, 1, -1, -1]


def test_quote_rule_beats_tick_rule():
    # an up-tick that prints at the bid is a sell; between quotes falls back to the tick
    ts = [_tr(0, 10.0), _tr(1, 10.1, bid=10.1, ask=10.2), _tr(2, 10.15, bid=10.1, ask=10.2)]
    assert T.sign_trades(ts) == [0, -1, 1]


def test_imbalance_and_delta():
    ts = [_tr(0, 10.0, 100, ask=10.0), _tr(1, 9.9, 300, bid=9.9), _tr(2, 9.95, 100)]
    s = T.sign_trades(ts)
    assert s == [1, -1, 1]
    assert T.imbalance(ts, s) == pytest.approx((100 - 300 + 100) / 500)
    assert T.cum_delta(ts, s) == -100
    assert T.imbalance([], []) == 0.0
    # unsigned prints dilute, never add
    assert T.imbalance([_tr(0, 10, 100), _tr(1, 10, 100)], [1, 0]) == pytest.approx(0.5)


def test_large_prints_relative_to_own_distribution():
    sizes = [100] * 95 + [1000] * 5
    thr = T.large_print_threshold(sizes, q=0.95)
    assert thr == pytest.approx(145)                         # interpolated p95
    win = [_tr(0, 10, 100), _tr(1, 10, 1000), _tr(2, 10, 900)]
    assert T.large_print_share(win, thr) == pytest.approx(1900 / 2000)
    assert T.large_print_share(win, T.large_print_threshold([100] * 50)) == pytest.approx(1900 / 2000)
    assert T.large_print_threshold([100] * 5) is None        # too few prints to say
    assert T.large_print_share(win, None) == 0.0
    # a big name's 'large' is bigger: same prints, different reference
    assert T.large_print_share(win, T.large_print_threshold([5000] * 50)) == 0.0


def test_vwap():
    bars = [Bar(et(2026, 12, 18, 10, 0), 10, 11, 9, 10, 100),
            Bar(et(2026, 12, 18, 10, 1), 10, 12, 10, 11, 300, vwap=11.5)]
    assert T.vwap_bars(bars) == pytest.approx((10 * 100 + 11.5 * 300) / 400)
    assert T.vwap_trades([_tr(0, 10, 100), _tr(1, 12, 100)]) == pytest.approx(11)
    assert T.vwap_bars([]) is None


# ---------------------------------------------------------------- baselines

def test_tod_profile_median_and_like_for_like():
    days = [mk_bars(et(2026, 12, d, 9, 30), 60, vol=v, seed=d) for d, v in
            [(14, 1000), (15, 2000), (16, 3000)]]
    p = T.build_tod_profile(days)
    assert p.n_days == 3
    assert 1600 <= p.volume["10:00"] <= 2400
    assert set(p.absret) >= {"09:30", "10:00"}
    assert p.volume_over(["10:00", "10:01"]) == pytest.approx(p.volume["10:00"] + p.volume["10:01"])
    assert p.volume_over(["03:00"]) is None


def test_fallback_normal_floor_and_rms():
    prm = T.TapeParams(normal_floor_pct=0.05, min_fallback_bars=10)
    assert T.fallback_normal_pct([100.0] * 5, 5, prm) == 0.05          # too little history
    closes = [100 * (1.001 if i % 2 else 1.0) for i in range(30)]       # ±0.1 % per minute
    assert T.fallback_normal_pct(closes, 4, prm) == pytest.approx(0.1 * 2, rel=0.05)


def test_reference_close():
    prior = mk_bars(et(2026, 12, 17, 15, 50), 10, base=50)
    today = mk_bars(et(2026, 12, 18, 7, 0), 5, base=55)
    # pre-market: the prior session's regular close from the bars beats the given one
    assert T.reference_close(prior + today, today[-1].ts, prev_close=1.0) == prior[-1].close
    assert T.reference_close(today, today[-1].ts, prev_close=49.0) == 49.0
    # after hours: today's 16:00 close
    reg = mk_bars(et(2026, 12, 18, 15, 55), 5, base=60)
    ah = mk_bars(et(2026, 12, 18, 16, 0), 5, base=63)
    assert T.reference_close(reg + ah, ah[-1].ts + timedelta(minutes=1), 49.0) == reg[-1].close


# ---------------------------------------------------------------- snapshots

def test_bars_snapshot_leaves_flow_neutral_and_falls_back():
    bars = mk_bars(et(2026, 12, 18, 9, 30), 60)
    s = T.snapshot_from_bars(bars)
    f = s.features
    assert not s.from_trades
    assert (f.buy_sell_imbalance, f.cum_delta, f.large_print_share) == (0.0, 0.0, 0.0)
    assert f.ts == bars[-1].ts + timedelta(minutes=1)        # known at the bar's close
    assert not s.has_tod_volume and f.rel_volume == f.rel_volume_premove
    assert s.premove_n == 30


def test_bars_snapshot_move_and_profile():
    moves = {i: (1.0, 5.0) for i in range(55, 60)}
    bars = mk_bars(et(2026, 12, 18, 9, 30), 60, moves=moves)
    prof = T.TodProfile(volume={T.minute_key(b.ts): 1000.0 for b in bars})
    s = T.snapshot_from_bars(bars, profile=prof)
    f = s.features
    assert f.ret_pct == pytest.approx(5.1, abs=0.1)
    assert f.move_z > 10 and s.direction == "up"
    assert s.has_tod_volume and 4 < f.rel_volume < 6 and 4 < f.rel_volume_premove < 6
    assert s.move_start == bars[55].ts
    assert f.vwap_distance_pct > 0
    down = mk_bars(et(2026, 12, 18, 9, 30), 60, moves={i: (-1.0, 5.0) for i in range(55, 60)})
    assert T.snapshot_from_bars(down).features.move_z < -10


def test_window_and_premove_never_straddle_the_open():
    pre = mk_bars(et(2026, 12, 18, 9, 0), 30, base=100, vol=100)
    reg = mk_bars(et(2026, 12, 18, 9, 30), 2, base=103, vol=5000)
    s = T.snapshot_from_bars(pre + reg)
    assert s.session == "regular"
    assert s.ref_price == reg[0].open                       # not a premarket price
    assert s.premove_n == 0 and s.features.rel_volume_premove == 0.0
    sp = T.snapshot_from_bars(pre)
    assert sp.session == "premarket" and sp.premove_n == 25


def test_trades_snapshot_ignores_future_and_signs():
    t0 = et(2026, 12, 18, 10, 0)
    pre = [Trade(t0 + timedelta(seconds=10 * k), 10.0, 100, 9.99, 10.01) for k in range(150)]
    w0 = t0 + timedelta(minutes=25)
    win = [Trade(w0 + timedelta(seconds=5 * k + 1), 10.0 + 0.01 * k, 1000 if k % 5 == 0 else 100,
                 9.99 + 0.01 * k, 10.0 + 0.01 * k) for k in range(60)]
    now = w0 + timedelta(minutes=5)
    future = [Trade(now + timedelta(seconds=1), 5.0, 10**6, 4.99, 5.01)]
    s = T.snapshot_from_trades(pre + win + future, now)
    f = s.features
    assert s.from_trades and s.last_price == win[-1].price
    assert f.buy_sell_imbalance == pytest.approx(1.0)        # every window print lifted the ask
    assert f.cum_delta == sum(t.size for t in win)
    assert f.large_print_share == pytest.approx(12 * 1000 / (12 * 1000 + 48 * 100))  # the 1,000s
    assert f.ret_pct > 0 and f.move_z > 0
    assert f.rel_volume_premove > 5
    assert f.session_ret_pct == pytest.approx(s.session_pct)
    assert T.snapshot_from_trades(pre + win + future, now) == s  # deterministic


def test_bars_from_trades_and_ticks_roundtrip():
    t0 = et(2026, 12, 18, 10, 0)
    ts = [_tr(0, 10.0, 100), _tr(30, 10.2, 100), _tr(61, 10.1, 50)]
    bs = T.bars_from_trades(ts)
    assert len(bs) == 2 and bs[0].ts == t0 and bs[0].close == 10.2 and bs[1].volume == 50


def test_tape_features_convenience():
    bars = mk_bars(et(2026, 12, 18, 9, 30), 40)
    assert T.tape_features(bars=bars).ts == bars[-1].ts + timedelta(minutes=1)
    assert T.tape_features() is None


def test_profile_absret_is_the_move_z_denominator():
    bars = mk_bars(et(2026, 12, 18, 9, 30), 60, moves={i: (0.2, 1.0) for i in range(55, 60)})
    key = T.minute_key(bars[-1].ts)
    s = T.snapshot_from_bars(bars, profile=T.TodProfile(absret={key: 0.5}, n_days=5))
    assert s.normal_move_pct == 0.5
    assert s.features.move_z == pytest.approx(s.features.ret_pct / 0.5)
    floored = T.snapshot_from_bars(bars, profile=T.TodProfile(absret={key: 0.0}, n_days=5))
    assert floored.normal_move_pct == T.TapeParams().normal_floor_pct
    # one or two prior days are too noisy to call 'normal' → same-day fallback
    thin = T.snapshot_from_bars(bars, profile=T.TodProfile(absret={key: 0.5}, n_days=1))
    assert thin.normal_move_pct != 0.5


def test_profile_normal_is_smoothed_over_neighbouring_minutes():
    p = T.TodProfile(absret={"10:00": 0.1, "10:01": 0.2, "10:02": 9.0, "10:03": 0.3,
                             "10:04": 0.2}, n_days=5)
    assert p.normal_at("10:02", T.TapeParams()) == pytest.approx(0.2)   # the spike is ignored
    assert p.normal_at("12:00", T.TapeParams()) is None


def test_hold_and_day_move_start():
    assert T.hold_pct([104.0, 103.5, 105.0], 100.0) == pytest.approx(3.5)
    assert T.hold_pct([-1 + 100.0, 101.0], 100.0) == 0.0               # straddles the ref
    assert T.hold_pct([96.0, 97.0], 100.0) == pytest.approx(-3.0)
    bars = mk_bars(et(2026, 12, 18, 9, 30), 40, base=100.0,
                   moves={i: (0.8, 3.0) for i in range(30, 40)})
    s = T.snapshot_from_bars(bars, prev_close=100.0)
    assert s.session_pct > 3 and s.session_pct_hold > 3
    assert s.features.session_ret_pct == s.session_pct          # % vs the reference close
    assert s.day_move_start == bars[31].ts          # bar after the last close within 1 % (bar 30, +0.8 %)
    gap = mk_bars(et(2026, 12, 18, 4, 0), 10, base=106.0)
    g = T.snapshot_from_bars(gap, prev_close=100.0)
    assert g.day_move_start == gap[0].ts             # a gap: the session's first bar


def test_sector_return_same_window_no_future():
    bars = mk_bars(et(2026, 12, 18, 9, 30), 40)
    sec = mk_bars(et(2026, 12, 18, 9, 30), 45, moves={i: (0.5, 1.0) for i in range(35, 45)})
    s = T.snapshot_from_bars(bars, sector_bars=sec)             # sector bars after 10:10 ignored
    assert s.features.sector_ret_pct == pytest.approx(
        T.pct(sec[39].close, sec[35].open))
