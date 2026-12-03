"""brain/bias.py — the combined bias behind Matrix's chip in levels mode."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from level_engine.brain.bias import CombinedBias
from level_engine.brain.board import Board
from level_engine.brain.premium import PremiumTracker

from ._brain_sim import CFG, Sim, bias, cl, drift

T0 = datetime(2026, 11, 25, 14, 40, tzinfo=timezone.utc)
U, L = cl(7020.0, "U"), cl(7000.0, "L")


def _ctx(spot, ts, b):
    return SimpleNamespace(cfg=CFG, ts=ts, spot=spot, scenario=SimpleNamespace(up_target=U, down_target=L),
                           feed={"bias": b, "expected_move": 30.0, "contracts": []})


def _tape(board, spots):
    for i, s in enumerate(spots):
        board.begin_tick(T0 + timedelta(seconds=20 * i), s)
        board.end_tick()


def test_crossing_the_put_wall_cannot_flip_the_chip():
    """The old chip read ±45 on each side of the 7000 put wall. Inside the dead
    band the wall votes nothing, so oscillating around it leaves the score put."""
    cb, prem = CombinedBias(CFG), PremiumTracker(CFG)
    b = bias(put_wall=(7000.0, "low"))
    board = Board()
    _tape(board, [7001.0, 6999.0] * 30)
    labels = set()
    for i, s in enumerate([7001.0, 6999.0] * 10):
        ctx = _ctx(s, T0 + timedelta(seconds=20 * (60 + i)), b)
        labels.add(cb.compute(ctx, board, prem, "wait", 0.4)["bias_label"])
    assert labels == {"neutral"}


def test_a_sell_off_reads_bearish():
    """2026-11-25 shape: price grinding down, a down call, puts bought below."""
    s = Sim(cfg=replace(CFG, thesis_lock=True, open_wait=True))
    s.run(drift(7030.0, 30))
    s.run([7028, 7026, 7024, 7022, 7021])
    s.tick(7017)                                    # lose U
    for k in (7000.0, 7005.0, 7010.0):
        s.flow[(k, "put")] = (0.001, 50, "ask")
    s.ramp(7017, 7006, 660)                         # U holds as resistance, grinding down
    d = s.last.decision
    assert d["call"] == "down"
    assert d["bias"]["bias_label"] in ("mild_bearish", "bearish")
    assert d["bias"]["directional_score"] < 0
    assert d["bias"]["votes"]["structure"]["vote"] < 0 and d["bias"]["votes"]["premium"]["vote"] < 0


def test_label_hysteresis():
    """Only the levels vote speaks (no tape, premium, wall, DEX, GEX):
    score = 100 · 0.35 · conf. conf 0.5143 → 18.0, 2 pts under the 20 edge."""
    prem, board = PremiumTracker(CFG), Board()
    ctx = _ctx(7000.0, T0, {"_facts": {}})
    fresh = CombinedBias(CFG).compute(ctx, board, prem, "up", 0.5143)
    assert fresh["directional_score"] == 18.0 and fresh["bias_label"] == "neutral"
    held = CombinedBias(CFG)
    held.label = "mild_bullish"
    assert held.compute(ctx, board, prem, "up", 0.5143)["bias_label"] == "mild_bullish"
    assert held.compute(ctx, board, prem, "up", 0.40)["bias_label"] == "neutral"   # 14: past 5


def test_net_gex_scales_conviction_not_direction():
    prem = PremiumTracker(CFG)
    board = Board()
    _tape(board, [7000.0 - i for i in range(60)])
    pos = CombinedBias(CFG).compute(_ctx(6940.0, T0 + timedelta(minutes=30),
                                         {"net_gex": 1e9, "_facts": {}}), board, prem, "down", 0.9)
    neg = CombinedBias(CFG).compute(_ctx(6940.0, T0 + timedelta(minutes=30),
                                         {"net_gex": -1e9, "_facts": {}}), board, prem, "down", 0.9)
    assert pos["directional_score"] < 0 and neg["directional_score"] < 0
    assert abs(neg["directional_score"]) > abs(pos["directional_score"])
