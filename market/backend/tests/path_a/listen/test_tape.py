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
    # a new surge 2 min later is inside the pause, and too soon for a second look
    series["TSLA"] = surge_series() + bars_flat(T0 + timedelta(minutes=26), 1, px=101.0) + \
        [bar(T0 + timedelta(minutes=27), 103.0, 9000)]
    clock.t = T0 + timedelta(minutes=28, seconds=5)
    await p.poll_cycle(emit, 60)
    assert len(got) == 1
    assert p.bars("TSLA") and p.last_price("TSLA") == 103.0
    assert clock.slept and max(clock.slept) < 60       # requests spread, not burst


# ------------------------- the pause re-check (spec §18.34, owner 2026-12-29) ---
def growing(first_close=101.0, later_close=101.6, later_vol=9000, gap=4, mid_px=None):
    """A first surge at minute 25, quiet bars, then a second surge ``gap`` minutes later."""
    mid = bars_flat(T0 + timedelta(minutes=26), gap - 1, px=first_close if mid_px is None else mid_px)
    return surge_series(last_close=first_close) + mid + \
        [bar(T0 + timedelta(minutes=25 + gap), later_close, later_vol)]


async def run_two(series, *, settings=None, at=None):
    clock = Clock(T0 + timedelta(minutes=26, seconds=5))
    calls = []

    async def fetch(sym, day):
        return series[0]
    kw = {"settings": settings} if settings is not None else {}
    p = TapePoller(fetch, clock=clock, sleep=clock.sleep,
                   monotonic=lambda: clock().timestamp(), **kw)
    p.set_targets(Targets(symbols=frozenset({"SPCX"})))
    got = []

    async def emit(item):
        got.append(item)
    series[0] = series[1][:26]
    await p.poll_cycle(emit, 60)                       # the first item, minute 25
    series[0] = series[1]
    clock.t = at or (series[1][-1].ts + timedelta(minutes=1, seconds=5))
    await p.poll_cycle(emit, 60)
    return p, got, clock, series


async def test_a_move_that_keeps_growing_gets_one_second_look_inside_the_pause():
    full = growing()                                   # +0.59 % further, 4 min later
    p, got, clock, series = await run_two([None, full])
    assert len(got) == 2
    second = got[1]
    assert second.meta["recheck_of"] == got[0].item_key and second.meta["since_first_min"] == 4
    assert second.meta["grown_pct"] == pytest.approx(0.594, abs=0.001)
    assert second.headline.endswith("— still rising, +0.6% since 10:25")
    assert second.meta["direction"] == "up" and second.item_key != got[0].item_key
    # one per pause: a third surge still inside it is silent, and the pause was not restarted
    more = full + bars_flat(T0 + timedelta(minutes=30), 3, px=101.6) + \
        [bar(T0 + timedelta(minutes=33), 102.6, 9000)]
    series[0] = more
    clock.t = T0 + timedelta(minutes=34, seconds=5)
    await p.poll_cycle(lambda it: _collect(got, it), 60)
    assert len(got) == 2
    # … and 15 minutes after the FIRST item a new one is an ordinary first item again
    late = more + bars_flat(T0 + timedelta(minutes=34), 6, px=102.6) + \
        [bar(T0 + timedelta(minutes=40), 103.8, 9000)]
    series[0] = late
    clock.t = T0 + timedelta(minutes=41, seconds=5)
    await p.poll_cycle(lambda it: _collect(got, it), 60)
    assert len(got) == 3 and "recheck_of" not in got[2].meta and "still" not in got[2].headline


async def _collect(got, it):
    got.append(it)


@pytest.mark.parametrize("kw, why", [
    ({"later_close": 101.3, "mid_px": 100.8}, "a surge, but not move_min_pct beyond the first item's close"),
    ({"gap": 2}, "its bar began under 3 minutes after the first item's"),
    ({"later_close": 100.4, "mid_px": 101.0}, "the surge points the other way"),
    ({"later_vol": 1500}, "not a surge by the volume test"),
])
async def test_no_second_look_when(kw, why):
    _, got, _, _ = await run_two([None, growing(**kw)])
    assert len(got) == 1, why


async def test_a_falling_move_is_measured_the_way_it_falls_and_the_switch_turns_it_off():
    down = growing(first_close=99.0, later_close=98.4)
    _, got, _, _ = await run_two([None, down])
    assert len(got) == 2 and got[1].meta["grown_pct"] == pytest.approx(0.606, abs=0.001)
    assert got[1].headline.endswith("— still falling, -0.6% since 10:25")
    from dataclasses import replace
    off = replace(DEFAULTS, pause_recheck=False)
    _, got, _, _ = await run_two([None, growing()], settings=lambda: off)
    assert len(got) == 1


def test_the_pause_recheck_switch_is_on_by_default_and_off_on_anything_but_a_bool():
    from app.path_a.listen.settings import parse
    assert DEFAULTS.pause_recheck is True
    s, warn = parse({"enabled": True, "pause_recheck": False})
    assert s.pause_recheck is False and not warn
    s, warn = parse({"enabled": True, "pause_recheck": "yes"})
    assert s.pause_recheck is False and any("pause_recheck: not a bool" in w for w in warn)


def test_pause_recheck_is_pure_and_never_raises():
    from app.path_a.listen.listeners.tape import pause_recheck
    assert pause_recheck(None, {}, DEFAULTS) is None
    assert pause_recheck({"rechecked": False}, {"bar": None}, DEFAULTS) is None     # broken input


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


# -------- reads that keep failing are "down" (review 2026-12-29: was always "up") ---
def test_read_watch_marks_down_after_three_minutes_and_up_on_one_good_read():
    from app.path_a.listen.listeners.base import READS_DOWN_AFTER_S, Health, ReadWatch
    t = [0.0]
    w, h = ReadWatch(lambda: t[0]), Health()
    w.mark(h)
    assert h.state == "up" and w.failing_s() is None
    w.failed("ReadTimeout")
    t[0] = READS_DOWN_AFTER_S - 1
    w.failed("ConnectError")                           # later failures do not restart the count
    w.mark(h)
    assert h.state == "up"                             # one bad read is not an outage
    t[0] = READS_DOWN_AFTER_S + 5
    w.mark(h)
    assert h.state == "down" and h.detail == "no read has succeeded for 3 min (ConnectError)"
    w.ok()                                             # cleared at once, not at the next mark
    assert h.state == "up" and h.detail == ""
    # ONE failed read is never an outage, however long ago it was (a slow pace: the
    # next mark can be ten minutes later, and every read since has worked or not run)
    w.failed("ReadTimeout")
    t[0] += 10 * READS_DOWN_AFTER_S
    w.mark(h)
    assert h.state == "up"
    w.failed("ReadTimeout")                            # the second in a row
    w.mark(h)
    assert h.state == "down"
    w.ok()
    assert h.state == "up"
    # a rate-limit pause shows "down"; it is not "up" again until a read succeeds
    w.failed("429")
    h.set("down", "rate-limited — backing off 30s")
    w.mark(h)
    assert h.state == "down" and "rate-limited" in h.detail
    w.rest()                                           # it stopped polling: nothing is failing
    w.mark(h)
    assert h.state == "up"


async def test_a_price_outage_turns_the_volume_watch_down_and_a_budget_skip_does_not():
    from app.path_a.listen.budget import BudgetSkipped
    from app.path_a.listen.listeners.base import READS_DOWN_AFTER_S
    clock = Clock(T0)
    mono = [0.0]
    box = {"raise": ConnectionError("down")}

    async def fetch(sym, day):
        if box["raise"] is not None:
            raise box["raise"]
        return bars_flat(T0 - timedelta(minutes=30), 30)
    p = TapePoller(fetch, clock=clock, sleep=clock.sleep, monotonic=lambda: mono[0])
    p.set_targets(Targets(symbols=frozenset({"TSLA"})))

    async def emit(item):
        pass
    await p.poll_cycle(emit, 60)
    p._reads.mark(p._health)
    assert p.health()["state"] == "up"                 # the first failure: not yet
    mono[0] = READS_DOWN_AFTER_S + 1
    await p.poll_cycle(emit, 60)
    p._reads.mark(p._health)
    assert p.health()["state"] == "down" and "ConnectionError" in p.health()["detail"]
    box["raise"] = BudgetSkipped("tape")               # skipped under load: neither way
    await p.poll_cycle(emit, 60)
    p._reads.mark(p._health)
    assert p.health()["state"] == "down"
    box["raise"] = None
    await p.poll_cycle(emit, 60)
    p._reads.mark(p._health)
    assert p.health()["state"] == "up"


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
