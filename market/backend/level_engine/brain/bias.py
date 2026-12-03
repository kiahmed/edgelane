"""Combined market bias — what Matrix's bias chip shows in levels mode.

docs/open_items.md › Levels Engine "Combined bias re-architecture". The legacy
0DTE chip was walls-only: score = side of spot vs the put wall × strength ×
reach, ±45, flipping on every cross of the wall (it read "mild bullish" ~20×
in the 2026-11-25 sell-off). This blends weighted votes, each in [−1, +1]
(+ = bullish), into one score in [−100, +100]:

  vote        weight  source
  levels       0.35   the manager's call (up +, down −, range / wait 0) × its confidence
  premium      0.25   pull score of the up target's calls − the down target's puts
                      (brain/premium.py); a fade counts against its side
  skew         0.10   −tanh(put-skew drift / PREMIUM_SKEW_SCALE_PTS) (rising put skew = bearish)
  structure    0.15   ½·tanh((spot − session TWAP) / ¼EM) + ½·tanh(30-min drift / ¼EM)
                      — lower highs / failed pops show up as spot under its average
                      and a negative drift (TWAP: the session's time-weighted
                      average price; no underlying volume in the feed for a VWAP)
  dex          0.05   −sign(net DEX) (dealer hedging flow, as the derivatives agent)
  wall         0.10   the put-wall magnet: sign(wall − spot) × reach, DAMPED — zero
                      inside a dead band of BUFFER_PTS around the wall, so a cross of
                      the wall can't flip it (the old chip's failure)

Net GEX does not vote a direction; it scales conviction: negative (amplifying)
gamma ×1.15, positive (pinning) ×0.85.

Label: the legacy bands (app.bias_engine.score_to_bias_label, read-only), with
hysteresis — the label changes only when the score is BIAS_HYSTERESIS points
past the band edge it would cross. Confidence: high if |score| ≥ 50 and the
levels vote agrees in sign, medium if |score| ≥ 25, else low.

Pure apart from the label memory (one per brain / trading day).
"""
from __future__ import annotations

import math

from app.bias_engine import _reach, score_to_bias_label

WEIGHTS = {"levels": 0.35, "premium": 0.25, "skew": 0.10, "structure": 0.15,
           "dex": 0.05, "wall": 0.10}
DRIFT_MIN = 30.0


def _f(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _sign(x: float) -> int:
    return 1 if x > 0 else -1 if x < 0 else 0


class CombinedBias:
    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.label: str | None = None

    def _structure(self, ctx, board) -> tuple[float, str]:
        tape = board.tape
        if len(tape) < 3:
            return 0.0, "too little tape"
        spot = float(ctx.spot)
        em = _f((ctx.feed or {}).get("expected_move")) or spot * 0.005
        scale = max(em / 4.0, 1e-6)
        # time-weighted average of the session tape
        num = den = 0.0
        for (t0, s0), (t1, _) in zip(tape, tape[1:]):
            dt = (t1 - t0).total_seconds()
            num += s0 * dt
            den += dt
        twap = num / den if den > 0 else spot
        cut = ctx.ts.timestamp() - DRIFT_MIN * 60.0
        past = next((s for t, s in tape if t.timestamp() >= cut), tape[0][1])
        v = 0.5 * math.tanh((spot - twap) / scale) + 0.5 * math.tanh((spot - past) / scale)
        return v, f"spot {spot - twap:+.1f} vs session avg, {spot - past:+.1f} over {DRIFT_MIN:g} min"

    def _premium(self, ctx, premium) -> tuple[float, str]:
        sc = ctx.scenario
        parts, why = [], []
        for tgt, side, sgn in ((sc.up_target, "call", 1), (sc.down_target, "put", -1)):
            if tgt is None:
                continue
            k = premium._strike_for(tgt, side)
            s = premium.score(k, side) if k is not None else None
            if s and s["score"] is not None:
                parts.append(sgn * s["score"])
                why.append(f"{tgt.name} {side}s {s['label']}")
        if not parts:
            return 0.0, "no target strikes"
        return max(-1.0, min(1.0, sum(parts))), ", ".join(why)

    def compute(self, ctx, board, premium, call: str, conf: float) -> dict:
        cfg, spot = self.cfg, float(ctx.spot)
        bias = (ctx.feed or {}).get("bias") or {}
        facts = bias.get("_facts") or {}
        votes: dict[str, tuple[float, str]] = {}
        lv = {"up": 1.0, "down": -1.0}.get(call, 0.0) * float(conf or 0.0)
        votes["levels"] = (lv, f"call {call} ({conf:.2f})")
        votes["premium"] = self._premium(ctx, premium)
        sk = premium.skew
        if sk is not None:
            z = -math.tanh(sk["drift_pts"] / max(cfg.premium_skew_scale_pts, 1e-6))
            votes["skew"] = (z, f"put skew drift {sk['drift_pts']:+.1f} pts")
        else:
            votes["skew"] = (0.0, "no skew yet")
        votes["structure"] = self._structure(ctx, board)
        dex = _f(facts.get("net_dex"))
        votes["dex"] = ((-_sign(dex)) if dex else 0.0, f"net DEX {'+' if (dex or 0) > 0 else '−' if dex else '0'}")
        pw = _f(bias.get("put_wall_strike"))
        if pw is not None and abs(pw - spot) > float(cfg.buffer_pts):
            w = _sign(pw - spot) * _reach(abs(pw - spot) / spot)
            votes["wall"] = (w, f"put wall {pw:g} {'above' if pw > spot else 'below'}")
        else:
            votes["wall"] = (0.0, "at the put wall (dead band)" if pw is not None else "no put wall")

        raw = sum(WEIGHTS[k] * v for k, (v, _) in votes.items()) / sum(WEIGHTS.values())
        gex = _f(bias.get("net_gex")) if bias.get("net_gex") is not None else _f(facts.get("net_gex"))
        mult = 1.15 if (gex is not None and gex < 0) else 0.85 if (gex is not None and gex > 0) else 1.0
        score = round(max(-100.0, min(100.0, 100.0 * raw * mult)), 1)

        label = score_to_bias_label(score)
        if self.label is not None and label != self.label:
            h = float(getattr(cfg, "bias_hysteresis", 0.0) or 0.0)
            if score_to_bias_label(score - h) == self.label or score_to_bias_label(score + h) == self.label:
                label = self.label
        self.label = label

        agree = _sign(lv) == _sign(score) and lv != 0
        confidence = ("high" if abs(score) >= 50 and agree else
                      "medium" if abs(score) >= 25 else "low")
        ranked = sorted(votes.items(), key=lambda kv: -abs(WEIGHTS[kv[0]] * kv[1][0]))
        reason = "; ".join(f"{k}: {why}" for k, (v, why) in ranked[:3] if v)
        return {"bias_label": label, "directional_score": score, "confidence": confidence,
                "reason": reason or "no directional evidence",
                "votes": {k: {"vote": round(v, 4), "weight": WEIGHTS[k], "why": why}
                          for k, (v, why) in votes.items()},
                "gex_mult": mult}
