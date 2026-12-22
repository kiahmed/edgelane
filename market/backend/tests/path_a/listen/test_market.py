"""OptionsWatch + the options confirm rule (spec §18.5 step 5)."""
from __future__ import annotations

from datetime import date, timedelta

from app.path_a.listen.market import (
    OptionsWatch, is_regular_hours, near_strikes, options_confirms, pick_expiration,
    snap_from_chain)
from app.path_a.listen.models import Targets
from tests.path_a.listen.fakes_analyst import Clock, et, snap

T0 = et(2026, 12, 22, 10, 0)
TODAY = date(2026, 12, 22)


def test_pick_expiration_rule():
    assert pick_expiration(["2026-12-22", "2026-12-23", "2027-01-15"], TODAY) == "2026-12-23"
    assert pick_expiration(["2026-12-22", "2027-01-15"], TODAY) == "2026-12-22"   # 0DTE only ≤ 7
    assert pick_expiration(["2027-01-15", "2027-02-19"], TODAY) == "2027-01-15"
    assert pick_expiration(["junk", "2026-12-01"], TODAY) is None


def test_near_strikes():
    assert near_strikes([95, 97.5, 100, 102.5, 105, 110], 101) == [97.5, 100, 102.5, 105]
    assert near_strikes([100, 105], 101) == [100, 105]


def test_snap_from_chain_filters_bad_quotes():
    rows = [{"option_type": "call", "strike": k, "bid": 1, "ask": 1.2, "volume": 10,
             "symbol": f"C{k}"} for k in (95, 100, 105, 110)]
    rows += [{"option_type": "put", "strike": 100, "bid": 2, "ask": 1}]          # crossed
    rows += [{"option_type": "put", "strike": 105, "bid": None, "ask": 1}]       # no bid
    s = snap_from_chain("TSLA", T0, 101, "2026-12-23", rows)
    assert [l.strike for l in s.calls] == [95, 100, 105, 110] and s.puts == ()
    assert snap_from_chain("TSLA", T0, 101, "2026-12-23", []) is None


def test_options_confirms_up_ok_and_fails():
    base = snap("TSLA", T0, 100, call_mid=2.0, call_vol=100, put_vol=100)
    now = snap("TSLA", T0 + timedelta(minutes=2), 100, call_mid=2.4, call_vol=500, put_vol=150)
    ok, why, data = options_confirms(base, now, "up")
    assert ok and data["side"] == "calls" and data["mid_change_pct"] == 20.0
    assert data["side_vol_delta"] == 1600 and data["opp_vol_delta"] == 200
    ok, why, _ = options_confirms(base, now, "down")
    assert not ok and "puts mid" in why
    small = snap("TSLA", T0 + timedelta(minutes=2), 100, call_mid=2.1, call_vol=500)
    assert options_confirms(base, small, "up")[0] is False
    flat_vol = snap("TSLA", T0 + timedelta(minutes=2), 100, call_mid=2.4, call_vol=150,
                    put_vol=150)
    ok, why, _ = options_confirms(base, flat_vol, "up")
    assert not ok and "volume" in why


def test_options_confirms_edge_cases():
    base = snap("TSLA", T0, 100)
    assert options_confirms(None, base, "up")[1] == "no option snapshot"
    assert options_confirms(base, base, "none")[0] is False
    other = snap("TSLA", T0 + timedelta(minutes=2), 100, exp="2026-12-31")
    assert "expiration changed" in options_confirms(base, other, "up")[1]
    # baseline from yesterday: today's volume counts in full
    y = snap("TSLA", T0 - timedelta(days=1), 100, call_mid=2.0, call_vol=9999, put_vol=9999)
    now = snap("TSLA", T0, 100, call_mid=2.5, call_vol=400, put_vol=100)
    ok, _, data = options_confirms(y, now, "up")
    assert ok and data["side_vol_delta"] == 1600


def test_regular_hours():
    assert is_regular_hours(et(2026, 12, 22, 9, 30))
    assert not is_regular_hours(et(2026, 12, 22, 9, 29))
    assert not is_regular_hours(et(2026, 12, 22, 16, 0))
    assert not is_regular_hours(et(2026, 12, 26, 11, 0))


class Client:
    def __init__(self):
        self.calls = []

    async def stock_quotes(self, syms):
        self.calls.append("quote")
        return {"TSLA": {"last": 101.0}}

    async def option_expirations(self, sym):
        self.calls.append("exp")
        return ["2026-12-22", "2026-12-23"]

    async def options_chain(self, sym, exp, greeks=True):
        self.calls.append(("chain", exp, greeks))
        return [{"option_type": t, "strike": k, "bid": 1, "ask": 1.1, "volume": 3,
                 "symbol": f"{t}{k}"} for t in ("call", "put") for k in (99, 100, 102, 103)]


async def test_snapshot_and_baselines():
    clock = Clock(T0)
    c = Client()
    w = OptionsWatch(c, clock=clock, sleep=clock.sleep, monotonic=lambda: clock().timestamp())
    s = await w.snapshot("tsla")
    assert s.expiration == "2026-12-23" and s.spot == 101.0
    assert [l.strike for l in s.calls] == [99, 100, 102, 103]
    assert ("chain", "2026-12-23", False) in c.calls
    w.set_targets(Targets(symbols=frozenset({"TSLA"})))
    assert await w.baseline_cycle(600) == 1
    assert w.baseline("TSLA", T0 + timedelta(seconds=1)) is not None
    assert w.baseline("TSLA", T0) is None                 # strictly before
    for i in range(10):
        clock.t = T0 + timedelta(minutes=10 * (i + 1))
        await w.baseline_cycle(600)
    assert len(w._snaps["TSLA"]) == 6


async def test_baseline_cycle_off_hours_and_errors():
    clock = Clock(et(2026, 12, 22, 8, 0))
    w = OptionsWatch(Client(), clock=clock, sleep=clock.sleep)
    w.set_targets(Targets(symbols=frozenset({"TSLA"})))
    assert await w.baseline_cycle(600) == 0               # 07:00–09:30: none

    class Bad(Client):
        async def stock_quotes(self, syms):
            raise RuntimeError("down")
    w2 = OptionsWatch(Bad(), clock=Clock(T0))
    assert await w2.snapshot("TSLA") is None and w2.health()["errors"] == 1
