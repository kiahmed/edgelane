"""Levels mode: Matrix's bias chip shows the level engine's COMBINED bias; the
walls / GEX / DEX stay as the legacy data service computed them."""
from __future__ import annotations

import copy
from types import SimpleNamespace

from app import level_view

from .conftest import decision_with_grid, fake_decision, spx_snapshot

COMBINED = {"bias_label": "mild_bearish", "directional_score": -38.5, "confidence": "medium",
            "reason": "levels: call down (0.80); structure: spot −6.0 vs session avg",
            "votes": {"levels": {"vote": -0.8, "weight": 0.35, "why": "call down"}}}
PREMIUM = {"levels": [{"name": "L", "label": "pull", "side": "put", "score": 0.6}],
           "skew": {"drift_pts": 1.2}}


def _levels():
    return SimpleNamespace(matrix_decision_source="levels")


def _snap():
    s = spx_snapshot()
    s["bias"] = {"bias_label": "mild_bullish", "directional_score": 45.0, "confidence": "low",
                 "put_wall_strike": 7000.0, "call_wall_strike": 7100.0, "net_gex": 1.0}
    return s


async def test_chip_shows_the_combined_bias_over_legacy_walls(monkeypatch):
    d = decision_with_grid()
    d["bias"], d["premium"] = COMBINED, PREMIUM
    fake_decision(monkeypatch, d)
    snap = _snap()
    before = copy.deepcopy(snap)
    out = await level_view.level_snapshot(_levels(), snap)
    b = out["bias"]
    assert (b["bias_label"], b["directional_score"], b["confidence"]) == \
        ("mild_bearish", -38.5, "medium")
    assert b["_bias_source"] == "levels" and b["_bias_reason"].startswith("levels:")
    assert b["put_wall_strike"] == 7000.0   # data kept
    assert out["bias_legacy"] == snap["bias"]
    assert out["level_decision"]["premium"] == PREMIUM
    assert snap == before                                                        # never mutated


async def test_no_combined_bias_keeps_the_snapshot_bias(monkeypatch):
    fake_decision(monkeypatch, decision_with_grid())
    snap = _snap()
    out = await level_view.level_snapshot(_levels(), snap)
    assert out["bias"] == snap["bias"] and "bias_legacy" not in out
