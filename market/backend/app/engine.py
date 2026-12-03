"""End-to-end engine: chain → dealer exposures → bias → all-8-strategy candidates.

Single entry point: `compute_engine_output(symbol, spot, chain_contracts,
chosen_expiration, chosen_dte, expected_move=None)`.

Returns one dict containing everything the UI needs to render a single poll
cycle: spot, expected_move, full bias-signals payload, per-strategy best
candidate + all width variants, an engine_pick chosen from the bias-engine
recommended strategies, and a derived predicted_direction for self-eval.

The strategy engine already fans candidates into 3 width-variants (Conservative
/ Balanced / Aggressive) per width_factor.  To honor the spec ("backend runs
BOTH 'balanced' and 'generous' widths internally, picks higher composite"),
we run the fan-out twice — once with width_factor=1.0 (balanced base) and
once with 1.4 (generous base) — merge the union, and keep the single highest-
composite candidate per strategy.  The full union is also surfaced as
`all_widths` so the UI can inspect alternative variants if desired.
"""
from __future__ import annotations

from .dealer_exposures import compute_dealer_exposures
from .bias_engine import compute_bias_signals
from .strategy_engine import generate_candidates
from .lookup_tables import STRATEGIES, WIDTH_PREFS
from .config import get_settings


ALL_STRATEGIES: list[str] = [
    "bull_put",
    "bear_call",
    "iron_condor",
    "iron_butterfly",
    "bull_call",
    "bear_put",
    "call_butterfly",
    "put_butterfly",
]


def _direction_from_bias(bias_label: str) -> str:
    if bias_label in ("bullish", "mild_bullish"):
        return "up"
    if bias_label in ("bearish", "mild_bearish"):
        return "down"
    return "flat"


def _estimate_expected_move(contracts: list[dict], spot: float) -> float:
    """Estimate expected_move from the ATM straddle (call mid + put mid at strike
    closest to spot).  Falls back to spot*0.005 (~0.5%) when no ATM strike."""
    if not contracts or not spot:
        return max(0.01, (spot or 1.0) * 0.005)
    # Group contracts by strike, find strike closest to spot
    strikes: dict[float, dict[str, dict]] = {}
    for c in contracts:
        try:
            k = float(c.get("strike") or 0)
        except (TypeError, ValueError):
            continue
        if k <= 0:
            continue
        strikes.setdefault(k, {})[(c.get("side") or "").lower()] = c
    if not strikes:
        return max(0.01, spot * 0.005)
    atm_strike = min(strikes.keys(), key=lambda k: abs(k - spot))
    sides = strikes.get(atm_strike) or {}
    call = sides.get("call") or {}
    put = sides.get("put") or {}

    def mid(c: dict) -> float:
        m = c.get("mid")
        if m is not None:
            try:
                return float(m)
            except (TypeError, ValueError):
                pass
        try:
            return (float(c.get("bid") or 0) + float(c.get("ask") or 0)) / 2
        except (TypeError, ValueError):
            return 0.0

    em = mid(call) + mid(put)
    if em <= 0:
        return max(0.01, spot * 0.005)
    return em


def compute_engine_output(
    symbol: str,
    spot: float,
    chain_contracts: list[dict],
    chosen_expiration: str,
    chosen_dte: float,
    expected_move: float | None = None,
    strike_profile=None,
) -> dict:
    """Full pipeline.  See module docstring for return shape.

    `strike_profile` (StrikeProfile | None): when supplied + enabled, debit
    verticals use the OTM-OTM smart picker instead of the legacy deep-ITM mirror.
    None keeps legacy behavior (used by parity/unit callers)."""
    settings = get_settings()
    # 1. Dealer exposures (per-strike net_gex/net_dex/net_vex/net_tex).
    # GEX leg weights by OI (default) or today's traded volume per GEX_SOURCE.
    de = compute_dealer_exposures(chain_contracts, spot, gex_weight=settings.gex_source)
    exposures_for_chosen = de.get("exposures_by_date", {}).get(chosen_expiration)
    # Some chains may not include the chosen expiration in the bucket map
    # (e.g. if all contracts had no expiration field). Fall back to first.
    if exposures_for_chosen is None:
        # try any single bucket
        buckets = de.get("exposures_by_date") or {}
        if buckets:
            exposures_for_chosen = next(iter(buckets.values()))
        else:
            exposures_for_chosen = {"by_strike": [], "totals": {}}

    # The provider browser-extension overlay (webhook-fed walls / profile /
    # flow premiums) was retired 2026-12 — no extension sends anything any more.
    # Walls come from the Tradier chain only (GEX_SOURCE weights).
    greeks_raw = {
        "key_levels": de.get("key_levels", {}) or {},
        "portfolio_totals": de.get("portfolio_totals", {}),
    }

    # 2. Bias signals (intraday provider profile for dte < 1.5; barrier scorer otherwise)
    bias = compute_bias_signals(
        symbol=symbol,
        expiration=chosen_expiration,
        spot=spot,
        greeks_raw=greeks_raw,
        exposures_for_chosen=exposures_for_chosen,
        regime_override=None,
        chosen_dte=chosen_dte,
    )

    bias["_data_source"] = "tradier_volume" if settings.gex_source == "volume" else "tradier_oi"
    bias["_score_method"] = "single_wall_magnet"

    # 3. Expected move (ATM straddle, or fallback 0.5% of spot)
    em = expected_move if expected_move is not None else _estimate_expected_move(chain_contracts, spot)

    # 4. Wall payload for strategy engine (per v4.7.59 signature)
    walls = None
    if bias.get("gex_wall_strike") is not None:
        walls = {
            "strike": bias["gex_wall_strike"],
            "strength": bias["gex_wall_strength"],
            "type": bias["gex_wall_type"],
            "net_gex": bias["net_gex"],
            "dte": chosen_dte,
        }

    recommended = set(bias.get("recommended_strategies") or [])

    # 5. Per strategy: run generate_candidates with BOTH balanced (1.0) and
    #    generous (1.4) width factors, take the union, keep the single
    #    highest-composite candidate per strategy.
    target_delta = 0.20  # JSX default; mirrors TARGET_DELTAS first entry
    width_factors = {
        "balanced": WIDTH_PREFS["balanced"]["factor"],
        "generous": WIDTH_PREFS["generous"]["factor"],
    }

    strategies_out: dict[str, dict] = {}
    for strat in ALL_STRATEGIES:
        all_variants: list[dict] = []
        for width_name, wf in width_factors.items():
            try:
                variants = generate_candidates(
                    strategy=strat,
                    contracts=chain_contracts,
                    dte=chosen_dte,
                    expected_move=em,
                    target_delta=target_delta,
                    width_factor=wf,
                    walls=walls,
                    spot=spot,
                    profile=strike_profile,
                )
            except Exception:
                variants = []
            for v in variants:
                v = dict(v)
                v["width_preset"] = width_name
                v["width_factor"] = wf
                v["strategy"] = strat
                all_variants.append(v)

        best = None
        if all_variants:
            best = max(all_variants, key=lambda c: c.get("composite_score") or 0)

        strategies_out[strat] = {
            "strategy": strat,
            "name": STRATEGIES[strat]["name"],
            "short": STRATEGIES[strat]["short"],
            "type": STRATEGIES[strat]["type"],
            "side": STRATEGIES[strat]["side"],
            "is_recommended": strat in recommended,
            "best": best,
            "all_widths": all_variants,
        }

    # 6. Engine pick: highest composite_score among RECOMMENDED strategies
    pick = None
    rec_candidates = [
        s for s in strategies_out.values()
        if s["is_recommended"] and s["best"] is not None
    ]
    if rec_candidates:
        winner = max(rec_candidates, key=lambda s: s["best"].get("composite_score") or 0)
        b = winner["best"]
        pick = {
            "strategy": winner["strategy"],
            "name": winner["name"],
            "short": winner["short"],
            "spread_type": b.get("type"),   # 'credit' | 'debit' — drives outcome eval
            "label": b.get("label"),
            "width_preset": b.get("width_preset"),
            "composite_score": b.get("composite_score"),
            "composite_verdict": b.get("composite_verdict"),
            "structure_text": b.get("structure_text"),
            "net_premium": b.get("net_premium"),
            "max_profit": b.get("max_profit"),
            "max_loss": b.get("max_loss"),
            "pop_pct": b.get("pop_pct"),
            "ev": b.get("ev"),
            "ev_adjusted": b.get("ev_adjusted"),
            "health": b.get("health"),
            "liquidity": b.get("liquidity"),
            "strikes": b.get("strikes"),
            "legs": b.get("legs"),
            "predicted_direction": _direction_from_bias(bias.get("bias_label") or "neutral"),
        }

    return {
        "symbol": symbol,
        "spot": spot,
        "expiration": chosen_expiration,
        "dte": chosen_dte,
        "expected_move": em,
        "bias": bias,
        "strategies": strategies_out,
        "engine_pick": pick,
    }
