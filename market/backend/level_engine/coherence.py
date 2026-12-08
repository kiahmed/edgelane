"""Coherence checks — is a decision internally consistent with itself and with
price? Used by the scenario-matrix tests (synthetic tapes) and by
`make levels-scorecard CHECK=1` (every tick of every recorded day).

A decision fails a check when:
  calls     there are levels but the engine shows no call (wait / done) —
            ALWAYS_CALL: the engine always gives its best read (allowed: the
            one tick a thesis breaks with nothing else to call, "invalidated";
            outside the map before price turns back, "watching_back")
  verdict   it shows a pick its own scorer marked "do not trade"
  family    the pick's structure contradicts the call (a bearish structure on
            an up call, a directional single on a range call, …)
  levels    the pick isn't struck at the call's CURRENT levels: a directional
            vertical's short / fly's body away from the target, a range
            condor's shorts away from the bounds, a range fly's body outside
            them (the 2026-12-08 stale-condor bug)
  otm       a directional long leg in the money at the tick it is shown
  target    a directional call whose target is behind spot
Each finding is (check, message). Pure: no I/O.
"""
from __future__ import annotations

BULL = {"bull_call", "long_call", "call_butterfly", "straddle", "strangle"}
BEAR = {"bear_put", "long_put", "put_butterfly", "straddle", "strangle"}
RANGE = {"iron_condor", "call_butterfly", "put_butterfly"}
FAMILY = {"up": BULL, "down": BEAR, "range": RANGE}


def _legs(pick: dict) -> list[tuple[float, str, int]]:
    out = []
    for lg in pick.get("legs") or []:
        try:
            out.append((float(lg["strike"]), str(lg.get("side")), int(lg.get("long_short") or 0)))
        except (KeyError, TypeError, ValueError):
            pass
    return out


def check(decision: dict, spot: float, has_levels: bool, cfg) -> list[tuple[str, str]]:
    d = decision or {}
    call, pick = d.get("call"), d.get("pick")
    tol = float(getattr(cfg, "strike_step", 5.0)) + 0.01
    out: list[tuple[str, str]] = []
    if getattr(cfg, "always_call", False) and has_levels and call in ("wait", "done") \
            and d.get("status") not in ("session_close", "invalidated", "watching_back"):
        out.append(("calls", f"levels exist but the call is {call} ({d.get('status')})"))
    if not pick:
        return out
    strat = pick.get("strategy")
    if str((pick.get("composite_verdict") or {}).get("label")) == "do not trade":
        out.append(("verdict", f"{strat} shown although scored do not trade"))
    fam = FAMILY.get(call)
    if fam is not None and strat not in fam:
        out.append(("family", f"{strat} on a {call} call"))
    tgt = (d.get("target_level") or {}).get("price")
    inv = (d.get("invalidation_level") or {}).get("price")
    legs = _legs(pick)
    shorts = sorted(k for k, _, ls in legs if ls < 0)
    if call in ("up", "down") and tgt is not None:
        sg = 1 if call == "up" else -1
        if sg * (float(tgt) - spot) < -float(getattr(cfg, "hit_tol_pts", 5.0)):
            out.append(("target", f"{call} target {tgt} is behind spot {spot:.2f}"))
        if strat in ("bull_call", "bear_put", "call_butterfly", "put_butterfly") and shorts:
            body = shorts[0] if strat in ("bull_call", "bear_put") else shorts[len(shorts) // 2]
            if abs(body - float(tgt)) > tol:
                out.append(("levels", f"{strat} body {body:g} not at target {tgt}"))
        for k, side, ls in legs:
            if ls > 0 and strat in ("bull_call", "bear_put", "long_call", "long_put"):
                if (side == "call" and k < spot - 1e-9) or (side == "put" and k > spot + 1e-9):
                    out.append(("otm", f"{strat} long {k:g}{side[0].upper()} in the money at {spot:.2f}"))
    if call == "range" and tgt is not None and inv is not None:
        hi, lo = max(float(tgt), float(inv)), min(float(tgt), float(inv))
        if strat == "iron_condor" and len(shorts) == 2:
            if abs(shorts[0] - lo) > tol or abs(shorts[1] - hi) > tol:
                out.append(("levels", f"condor shorts {shorts} not at bounds {lo:g}/{hi:g}"))
        if strat in ("call_butterfly", "put_butterfly") and shorts:
            body = shorts[len(shorts) // 2]
            if not lo - tol <= body <= hi + tol:
                out.append(("levels", f"{strat} body {body:g} outside the range {lo:g}–{hi:g}"))
    return out
