"""End-to-end scenario matrix on PRODUCTION settings (LevelConfig() defaults:
always-call, thesis lock, outside-the-map way back, open wait off, 5-pt
tolerance / invalidation, tight box) with the REAL strategy agent.

Every tick of every scenario must pass level_engine.coherence (a call while
levels exist; the pick's family matches the call; strikes at the call's
CURRENT levels; no ITM long legs; no do-not-trade pick; target ahead of
spot). Trend scenarios must also be CALLED within a bounded time — the
engine's job is a true real-time read, not a late one.

Levels: W 6980 · L 7000 · U 7020 · Y 7040 (20 pts apart). Ticks: 20 s.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from level_engine import coherence
from level_engine.config import LevelConfig

from ._brain_sim import Sim, drift

PROD = replace(LevelConfig(), stats_daily=False)


def _sim():
    return Sim(cfg=PROD, strategy="auto")             # the real strategy agent


def _coherent(s) -> list[str]:
    bad = []
    for ctx, out in zip(s.ctxs, s.outs):
        if out is None:
            continue
        for c, msg in coherence.check(out.decision, float(ctx.spot), bool(ctx.clusters), PROD):
            bad.append(f"{ctx.ts:%H:%M:%S} {c}: {msg}")
    return bad


def _calls(s, last_min: float) -> set[str]:
    n = int(last_min * 60 // PROD.tick_sec)
    return {o.decision["call"] for o in s.outs[-n:] if o is not None}


def zigzag(center, amp, n):
    """Chop: price swings ±amp across `center`, ~2 min per leg (1 pt / tick) —
    a real chop, not an 8-pt knife every 20 s."""
    out, x, step = [], center - amp, 1.0
    for _ in range(n):
        out.append(round(x, 2))
        x += step
        if x >= center + amp or x <= center - amp:
            step = -step
    return out


# ---- the matrix ---------------------------------------------------------------
def trend_up(s):
    s.run(drift(7005.0, 30))
    s.ramp(7005, 7035, 1200)
    s.stay(7036, 600)


def trend_down(s):
    s.run(drift(7015.0, 30))
    s.ramp(7015, 6985, 1200)
    s.stay(6984, 600)


def halfway_stall(s):
    s.run(drift(7004.0, 30))
    s.ramp(7004, 7010, 300)
    s.run(drift(7010.0, 90))


def halfway_stall_revert(s):
    halfway_stall(s)
    s.ramp(7010, 7001, 300)
    s.stay(7001, 300)


def halfway_stall_flies(s):
    halfway_stall(s)
    s.ramp(7010, 7033, 400)
    s.stay(7033, 660)


def chop_at_level(s):
    s.run(drift(7012.0, 15))
    s.run(zigzag(7020.0, 4.0, 90))


def chop_then_breakout(s):
    chop_at_level(s)
    s.ramp(7022, 7036, 300)
    s.stay(7036, 660)


def knife_up(s):
    s.run(drift(7014.0, 30))
    s.run([7015, 7016, 7027, 7028])            # 11-pt jump through U in one tick
    s.stay(7028, 660)


def below_map_and_back(s):
    s.run(drift(6990.0, 30))
    s.ramp(6990, 6962, 420)
    s.stay(6962, 300)
    s.ramp(6962, 6979, 900)


def below_map_keeps_falling(s):
    s.run(drift(6990.0, 30))
    s.ramp(6990, 6940, 1500)


def premium_against_price(s):
    s.run(drift(7005.0, 30))
    for k in (7000.0, 6995.0, 6990.0):
        s.flow[(k, "put")] = (0.002, 60, "ask")
    s.ramp(7005, 7016, 900)


def range_bounds_move(s):
    """The 2026-12-08 bug shape: a range around L, then price climbs and the
    range re-forms around U — the structure must follow the new bounds."""
    s.run(drift(7002.0, 15))
    s.run(zigzag(7000.0, 4.0, 60))
    s.ramp(7004, 7019, 600)
    s.run(zigzag(7020.0, 4.0, 60))


SCENARIOS = [trend_up, trend_down, halfway_stall, halfway_stall_revert, halfway_stall_flies,
             chop_at_level, chop_then_breakout, knife_up, below_map_and_back,
             below_map_keeps_falling, premium_against_price, range_bounds_move]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda f: f.__name__)
def test_every_tick_is_coherent(scenario):
    s = _sim()
    scenario(s)
    bad = _coherent(s)
    assert not bad, "\n".join(bad[:10])


# ---- timeliness: the read follows the market -----------------------------------
def test_trend_up_is_called_up():
    s = _sim()
    trend_up(s)
    assert "up" in _calls(s, 10)


def test_trend_down_is_called_down():
    s = _sim()
    trend_down(s)
    assert "down" in _calls(s, 10)


def test_stall_then_breakout_turns_up():
    s = _sim()
    halfway_stall_flies(s)
    assert "up" in _calls(s, 8)


def test_chop_then_breakout_leaves_the_range():
    s = _sim()
    chop_then_breakout(s)
    assert "up" in _calls(s, 8)


def test_knife_through_a_level_is_called_quickly():
    s = _sim()
    knife_up(s)
    assert "up" in _calls(s, 8)


def test_below_the_map_the_way_back_is_called():
    s = _sim()
    below_map_and_back(s)
    assert "up" in _calls(s, 10)


def test_there_is_always_a_call_while_levels_exist():
    for scenario in SCENARIOS:
        s = _sim()
        scenario(s)
        waits = [o.decision["status"] for o in s.outs[1:]
                 if o is not None and o.decision["call"] in ("wait", "done")
                 and o.decision["status"] not in ("invalidated", "session_close", "watching_back")]
        assert not waits, f"{scenario.__name__}: {waits[:5]}"


def test_chop_at_a_level_reads_range():
    s = _sim()
    chop_at_level(s)
    assert s.last.decision["call"] == "range"


def test_a_stall_that_reverts_is_not_called_up():
    s = _sim()
    halfway_stall_revert(s)
    assert s.last.decision["call"] != "up"


def test_a_continuous_fall_below_the_map_is_not_guessed_back_up():
    s = _sim()
    below_map_keeps_falling(s)
    assert s.last.decision["call"] == "wait" and s.last.decision["status"] == "watching_back"


def test_the_range_follows_its_new_bounds():
    s = _sim()
    range_bounds_move(s)
    d = s.last.decision
    assert d["call"] == "range"
    names = {(d.get("target_level") or {}).get("name"), (d.get("invalidation_level") or {}).get("name")}
    assert names & {"U", "Y", "L"} and "W" not in names


def range_then_slow_grind_up(s):
    """The 2026-12-08 bug, exactly: a range (iron condor) forms in chop around L,
    then price grinds up level-to-level for 20 min without chopping."""
    s.run(drift(7002.0, 15))
    s.run(zigzag(7000.0, 4.0, 60))             # chop around L → range
    s.ramp(7003, 7018, 1200)                   # slow grind toward U, 20 min


def test_a_range_left_by_a_slow_grind_is_not_held():
    s = _sim()
    range_then_slow_grind_up(s)
    assert "range" in {o.decision["call"] for o in s.outs[:140]}, "precondition: a range first"
    assert s.last.decision["call"] == "up", s.last.decision["status"]
    p = s.last.decision.get("pick") or {}
    assert p.get("strategy") != "iron_condor"
    assert not _coherent(s)
