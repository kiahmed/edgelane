"""Tradier's option row → the contract shape the math layer uses.

Shared by both backend images: imports nothing from either product.
"""
from __future__ import annotations

from typing import Any


def _normalize_tradier_contract(o: dict) -> dict:
    """Tradier raw option shape -> internal contract shape consumed by the
    dealer-exposure aggregator and strategy engine."""
    g = o.get("greeks") or {}

    def f(v: Any, default: float = 0.0) -> float:
        if v is None or v == "":
            return default
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    def i(v: Any, default: int = 0) -> int:
        if v is None or v == "":
            return default
        try:
            return int(v)
        except (TypeError, ValueError):
            try:
                return int(float(v))
            except (TypeError, ValueError):
                return default

    return {
        "symbol": o.get("symbol"),
        "strike": f(o.get("strike")),
        "side": "call" if (o.get("option_type") or "").lower() == "call" else "put",
        "expiration": o.get("expiration_date"),
        "delta": f(g.get("delta")),
        "gamma": f(g.get("gamma")),
        "theta": f(g.get("theta")),
        "vega":  f(g.get("vega")),
        "iv":    f(g.get("mid_iv") or g.get("smv_vol")),
        "open_interest": i(o.get("open_interest")),
        "volume":        i(o.get("volume")),
        "bid":  f(o.get("bid")),
        "ask":  f(o.get("ask")),
        "last": f(o.get("last")),
        # Simmer: `last_volume` + `trade_date` turn repeated chain polls into a
        # poll-sampled quote-rule tape. `trade_date` is the dedup key -- without
        # it the same print is counted once per poll. Cheap to carry, and the
        # only way to sign premium flow without a websocket subscription.
        "last_volume": i(o.get("last_volume")),
        "trade_date":  o.get("trade_date"),
        "bid_size":    i(o.get("bidsize")),
        "ask_size":    i(o.get("asksize")),
    }
