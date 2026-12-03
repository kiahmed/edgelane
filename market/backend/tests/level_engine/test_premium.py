"""brain/premium.py — the per-strike premium tracker (pull vs fade, skew)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from level_engine.brain.premium import PremiumTracker
from level_engine.config import LevelConfig

from ._brain_sim import cl

CFG = LevelConfig()
T0 = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
Y, L = cl(7040.0, "Y"), cl(7000.0, "L")


def _c(k, side, iv, vol, last_at="mid", bid=2.0, ask=2.2, vega=0.1):
    last = {"ask": ask, "bid": bid, "mid": (bid + ask) / 2}[last_at]
    return {"strike": k, "side": side, "bid": bid, "ask": ask, "mid": (bid + ask) / 2,
            "last": last, "iv": iv, "volume": vol, "vega": vega}


def _ctx(i, contracts, spot=7020.0, step=20):
    sc = SimpleNamespace(up_target=Y, down_target=L)
    return SimpleNamespace(ts=T0 + timedelta(seconds=step * i), spot=spot, clusters=[L, Y],
                           scenario=sc, feed={"contracts": contracts, "expected_move": 30.0})


def _run(tr, n, fn, step=20):
    for i in range(n):
        tr.observe(_ctx(i, fn(i), step=step))


def test_bought_strike_pulls_and_posts_up():
    tr = PremiumTracker(CFG)
    _run(tr, 30, lambda i: [_c(7040.0, "call", 0.15 + 0.001 * i, 100 + 50 * i, "ask")])
    s = tr.score(7040.0, "call")
    assert s["label"] == "pull" and s["score"] > 0.5 and s["flow"] == 1.0
    lv = {l["name"]: l for l in tr.view["levels"]}
    assert lv["Y"]["label"] == "pull" and lv["Y"]["side"] == "call"
    posts = tr.run(_ctx(30, []), None, 30, 0)
    assert [(e.kind, e.scenario) for e in posts] == [("strike_pull", "up")] and posts[0].weight > 0


def test_sold_strike_fades_with_a_negative_weight():
    tr = PremiumTracker(CFG)
    _run(tr, 30, lambda i: [_c(7040.0, "call", 0.15 - 0.001 * i, 100 + 50 * i, "bid")])
    s = tr.score(7040.0, "call")
    assert s["label"] == "fade" and s["score"] < -0.5
    posts = tr.run(_ctx(30, []), None, 30, 0)
    assert posts and posts[0].weight < 0


def test_price_move_alone_is_not_demand():
    """Mid rising with flat IV and no new volume (a delta move) scores neutral —
    the old raw-mid premium_build would have called it 'building'."""
    tr = PremiumTracker(CFG)
    _run(tr, 30, lambda i: [_c(7040.0, "call", 0.15, 100, bid=2.0 + 0.1 * i, ask=2.2 + 0.1 * i)])
    assert tr.score(7040.0, "call")["label"] == "neutral"


def test_a_long_gap_never_counts_as_flow():
    tr = PremiumTracker(CFG)
    tr.observe(_ctx(0, [_c(7040.0, "call", 0.15, 100, "ask")]))
    tr.observe(_ctx(1, [_c(7040.0, "call", 0.15, 5000, "ask")], step=600))   # 10-min gap
    s = tr.score(7040.0, "call")
    assert s["buy"] == 0 and s["sell"] == 0


def test_put_skew_drift_posts_down():
    tr = PremiumTracker(CFG)

    def chain(i):
        return [_c(7005.0, "put", 0.15 + 0.002 * i, 100), _c(7035.0, "call", 0.15, 100)]
    _run(tr, 20, chain)
    assert tr.skew["drift_pts"] > 0
    kinds = {(e.kind, e.scenario) for e in tr.run(_ctx(20, []), None, 30, 0)}
    assert ("skew_drift", "down") in kinds


def test_memory_is_fixed_size_per_contract():
    tr = PremiumTracker(CFG)
    _run(tr, 500, lambda i: [_c(7040.0, "call", 0.15, 100 + i)])
    assert len(tr.k) == 1           # one running state, not a 500-row series
