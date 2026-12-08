"""A call whose best structure scores "do not trade" shows no pick (never a
forced trade that contradicts its own verdict); the call and grid still show."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

from ._brain_sim import CFG, Sim, drift, reclaim_upper


def _strategy(label):
    def pick(ctx, call, up_t, dn_t, inv):
        return {"pick_id": f"p-{call}", "strategy": "bull_call", "name": "Bull Call",
                "spread_type": "debit", "net_premium": 2.0, "composite_score": 31.0,
                "composite_verdict": {"label": label},
                "legs": [{"strike": 7025.0, "side": "call", "long_short": 1}],
                "strategies": {"bull_call": {"best": {"strategy": "bull_call"}}}}

    def reprice(p, contracts):
        return 2.0
    return pick, reprice


def test_do_not_trade_means_no_pick_but_the_call_and_grid_stay():
    s = Sim(strategy=_strategy("do not trade"))
    s.run(drift(7010.0, 10))
    reclaim_upper(s, hold_sec=300)
    d = s.last.decision
    assert d["call"] == "up" and d["pick"] is None and s.last.pick is None
    assert d["no_trade"] == {"strategy": "bull_call", "name": "Bull Call", "composite": 31.0,
                             "verdict": "do not trade"}
    assert d["strategies"]                                   # what was considered still shows
    assert not s.mem.rows["legs"] or all(l.get("pick") is None for l in s.mem.rows["legs"])


def test_a_tradeable_best_is_still_the_pick():
    s = Sim(strategy=_strategy("marginal"))
    s.run(drift(7010.0, 10))
    reclaim_upper(s, hold_sec=300)
    assert s.last.decision["pick"]["pick_id"] == "p-up" and s.last.decision["no_trade"] is None


def test_switch_off_restores_the_old_behaviour():
    s = Sim(cfg=replace(CFG, no_trade_on_skip=False), strategy=_strategy("do not trade"))
    s.run(drift(7010.0, 10))
    reclaim_upper(s, hold_sec=300)
    assert s.last.decision["pick"] is not None


def test_level_view_keeps_the_grid_on_no_trade(monkeypatch):
    from app import level_pick, level_view
    dec = {"call": "up", "pick": None, "strategies": {"bull_call": {"best": {}}},
           "no_trade": {"strategy": "bull_call", "verdict": "do not trade"}, "status": "ok"}

    async def fetch(settings, sym, **k):
        return dec
    monkeypatch.setattr(level_pick, "fetch_decision", fetch)
    out = asyncio.run(level_view.level_snapshot(SimpleNamespace(matrix_decision_source="levels"),
                                                {"symbol": "SPX", "bias": {}}))
    assert out["engine_pick"] is None and out["strategies"] == {"bull_call": {"best": {}}}
    assert out["level_decision"]["no_trade"]["verdict"] == "do not trade"
    dec2 = {**dec, "no_trade": None}
    monkeypatch.setattr(level_pick, "fetch_decision", lambda *a, **k: asyncio.sleep(0, dec2))
    out2 = asyncio.run(level_view.level_snapshot(SimpleNamespace(matrix_decision_source="levels"),
                                                 {"symbol": "SPX", "bias": {}}))
    assert out2["strategies"] == {}
