"""TapePoller + the tape math (spec §18.2, §18.5 step 4)."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.path_a.listen.listeners.tape import (
    TapePoller, baseline_volume, detect_surge, finished_bars, stock_confirms, timesales_fetcher)
from app.path_a.listen.models import Targets
from app.path_a.listen.settings import DEFAULTS
from tests.path_a.listen.fakes_analyst import Clock, bar, bars_flat, et

T0 = et(2026, 12, 22, 10, 0)


def surge_series(n_flat: int = 25, *, last_vol: int = 5000, last_close: float = 101.0):
    bs = bars_flat(T0, n_flat)
    return bs + [bar(T0 + timedelta(minutes=n_flat), last_close, last_vol)]


def test_finished_bars_drops_the_open_minute():
    bs = bars_flat(T0, 3)
    assert len(finished_bars(bs, T0 + timedelta(minutes=2, seconds=30))) == 2
    assert len(finished_bars(bs, T0 + timedelta(minutes=3))) == 3


def test_baseline_needs_enough_bars():
    assert baseline_volume(bars_flat(T0, 4), T0 + timedelta(hours=1)) is None
    assert baseline_volume(bars_flat(T0, 30, vol=700), T0 + timedelta(hours=1)) == 700


def test_detect_surge_up_and_quiet():
    hit = detect_surge(surge_series(), 2.5, 0.4)
    assert hit and hit["direction"] == "up" and hit["rel_volume"] == 5.0
    assert detect_surge(surge_series(last_vol=1500), 2.5, 0.4) is None      # volume too small
    assert detect_surge(surge_series(last_close=100.2), 2.5, 0.4) is None   # move too small
    down = detect_surge(surge_series(last_close=99.0), 2.5, 0.4)
    assert down and down["direction"] == "down"
    assert detect_surge(bars_flat(T0, 3), 2.5, 0.4) is None


def test_stock_confirms():
    bs = bars_flat(T0, 25)
    since = T0 + timedelta(minutes=25, seconds=10)
    post = [bar(T0 + timedelta(minutes=25), 100.3, 4000), bar(T0 + timedelta(minutes=26), 100.8, 3000)]
    ok, why, data = stock_confirms(bs + post, since, "up", 2.5, 0.4)
    assert ok and data["surge_x"] == 4.0 and "move" in why
    ok, why, _ = stock_confirms(bs + post, since, "down", 2.5, 0.4)
    assert not ok and "not ≥" in why
    ok, why, _ = stock_confirms(bs, since, "up", 2.5, 0.4)
    assert not ok and why == "no bars since the item"
    ok, why, _ = stock_confirms(bars_flat(T0, 3) + post, since, "up", 2.5, 0.4)
    assert not ok and "not enough bars" in why
    assert stock_confirms(bs + post, since, "none", 2.5, 0.4)[0] is False


async def test_fetcher_builds_the_timesales_call():
    seen = {}

    class C:
        async def _get(self, path, params):
            seen.update(path=path, **params)
            return {"series": {"data": [{"time": "2026-12-22T10:00:00", "open": 1, "high": 1,
                                         "low": 1, "close": 1, "volume": 5}]}}
    bars = await timesales_fetcher(C())("TSLA", T0.date())
    assert len(bars) == 1 and seen["path"] == "markets/timesales"
    assert seen["interval"] == "1min" and seen["session_filter"] == "all"
    assert seen["start"] == "2026-12-22 04:00" and seen["end"] == "2026-12-22 20:00"
    assert await timesales_fetcher(object())("TSLA", T0.date()) == []      # mock client


def make_poller(series, clock):
    calls = []

    async def fetch(sym, day):
        calls.append(sym)
        return series.get(sym, [])
    p = TapePoller(fetch, clock=clock, sleep=clock.sleep, monotonic=lambda: clock().timestamp())
    p.set_targets(Targets(symbols=frozenset(series)))
    return p, calls


async def test_poll_cycle_emits_once_with_cooldown():
    clock = Clock(T0 + timedelta(minutes=26, seconds=5))
    series = {"TSLA": surge_series(), "AAPL": bars_flat(T0, 26)}
    p, calls = make_poller(series, clock)
    got = []

    async def emit(item):
        got.append(item)
    await p.poll_cycle(emit, 60)
    assert sorted(calls) == ["AAPL", "TSLA"]
    assert len(got) == 1 and got[0].platform == "tape" and got[0].symbols == ("TSLA",)
    assert got[0].headline.startswith("TSLA +1.0% on 5.0×")
    assert got[0].meta["direction"] == "up"
    await p.poll_cycle(emit, 60)                       # same bar → no repeat
    assert len(got) == 1
    # a new surge 5 min later is inside the cooldown
    series["TSLA"] = surge_series() + bars_flat(T0 + timedelta(minutes=26), 4, px=101.0) + \
        [bar(T0 + timedelta(minutes=30), 103.0, 9000)]
    clock.t = T0 + timedelta(minutes=31, seconds=5)
    await p.poll_cycle(emit, 60)
    assert len(got) == 1
    assert p.bars("TSLA") and p.last_price("TSLA") == 103.0
    assert clock.slept and max(clock.slept) < 60       # requests spread, not burst


async def test_quiet_window_interval_and_hours():
    clock = Clock(et(2026, 12, 22, 8, 0))
    p, _ = make_poller({}, clock)
    assert p.interval_s(clock()) == DEFAULTS.tape_quiet_poll_s
    assert p.interval_s(et(2026, 12, 22, 10, 0)) == DEFAULTS.tape_poll_s
    assert await p._active(et(2026, 12, 22, 3, 59)) is False
    assert await p._active(et(2026, 12, 22, 4, 0)) is True
    assert await p._active(et(2026, 12, 22, 20, 0)) is False
    assert await p._active(et(2026, 12, 26, 10, 0)) is False             # Saturday


async def test_calendar_holiday_is_inactive():
    class Cal:
        async def session(self, day, s):
            class S:
                trading = False
            return S()
    clock = Clock(T0)
    p = TapePoller(lambda s, d: None, calendar=Cal(), clock=clock, sleep=clock.sleep)
    assert await p._active(T0) is False


async def test_rate_limit_backs_off():
    class TradierRateLimitError(Exception):
        retry_after_sec = 30

    clock = Clock(T0)
    mono = [0.0]

    async def fetch(sym, day):
        raise TradierRateLimitError("429")
    p = TapePoller(fetch, clock=clock, sleep=clock.sleep, monotonic=lambda: mono[0])
    p.set_targets(Targets(symbols=frozenset({"A", "B", "C"})))

    async def emit(item):
        pass
    await p.poll_cycle(emit, 60)
    assert p.health()["backoff_s"] == 60.0             # max(retry-after, start backoff)
    assert p.calls == 1                                 # the rest of the cycle was skipped
    assert "429" in p.health()["detail"]


async def test_day_roll_clears_bars():
    clock = Clock(T0 + timedelta(minutes=26, seconds=5))
    p, _ = make_poller({"TSLA": bars_flat(T0, 26)}, clock)

    async def emit(item):
        pass
    await p.poll_cycle(emit, 60)
    assert p.bars("TSLA")
    clock.t = T0 + timedelta(days=1)
    p._roll_day(clock())
    assert p.bars("TSLA") == []


async def test_fetch_error_is_counted_not_raised():
    clock = Clock(T0)

    async def fetch(sym, day):
        raise ValueError("bad")
    p = TapePoller(fetch, clock=clock, sleep=clock.sleep)
    p.set_targets(Targets(symbols=frozenset({"TSLA"})))

    async def emit(item):
        pass
    await p.poll_cycle(emit, 60)
    assert p.health()["errors"] == 1


@pytest.mark.parametrize("hour,state", [(3, "up"), (12, "up")])
async def test_run_loop_survives_one_pass(hour, state):
    import asyncio
    clock = Clock(et(2026, 12, 22, hour, 0))
    p, _ = make_poller({"TSLA": bars_flat(et(2026, 12, 22, hour, 0) - timedelta(minutes=30), 30)},
                       clock)

    async def emit(item):
        pass
    task = asyncio.create_task(p.run(emit))
    for _ in range(5):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert p.health()["state"] == state
