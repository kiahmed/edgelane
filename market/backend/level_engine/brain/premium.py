"""[2b] Per-strike premium tracker — is a level's strike PULLING or FADING?

docs/open_items.md › Levels Engine. Replaces the watchers' old `premium_build`
(one strike's raw mid vs a frozen baseline): a raw mid rises just because price
moves toward the strike (delta) and falls with time (theta), so it measured
price, not demand.

Per tick, from the tick's own chain (lvl_ticks.chain — every contract in the
level window, already persisted; nothing new is stored and no Tradier call is
made), for each contract in the window:

  iv drift     IV now − the contract's first IV of the session (vol points).
               Rising IV = buyers lifting it (bid / pull); falling = supply (fade).
  excess $     Σ vega · ΔIV · 100 — the part of the premium move that is not
               delta (price) or theta (time); the demand component, in $/point.
  signed vol   new volume since the previous tick (volume is cumulative
               intraday), split buy/sell by where the last print sits in the
               bid–ask: at/above ask = buy, at/below bid = sell, between = pro rata.

Blended per strike (no 5/15/30 windows, no UI timeframe picker): each part is
half session-cumulative, half recency-weighted (an EMA with the engine's
EVIDENCE_HALF_LIFE_MIN), then

  score = 0.35·tanh(iv_drift / PREMIUM_IV_SCALE_PTS)
        + 0.35·flow           (buy − sell) / (buy + sell)
        + 0.30·tanh(excess / (PREMIUM_EXCESS_SCALE · mid))      ∈ [−1, 1]

Per level: the strike on the level's side of spot (calls for a level above,
puts below) at the level's listed strike. score ≥ +PREMIUM_PULL_MIN → "pull",
≤ −PREMIUM_PULL_MIN → "fade", else "neutral".

Skew: put IV − call IV at equal distance from spot (± half the expected move,
snapped to listed strikes), and its drift since the session's first reading.
A rising put skew is demand for downside protection (bearish).

Evidence (posted in EVERY pass — the manager applies only the last pass run):
  strike_pull  up / down   premium_max · score of the call's up_target (calls) /
                           down_target (puts); a fade is a negative weight
  skew_drift   down / up   skew_max · tanh(drift / PREMIUM_SKEW_SCALE_PTS)

Memory is fixed-size per contract (previous quote + running totals), never a
time series. On a restart, warm_start replays today's lvl_ticks through the
brain, which rebuilds the tracker exactly; replay gets it for free.
"""
from __future__ import annotations

import math
from datetime import datetime

from .board import WEIGHTS, Evidence, clip

AGENT = "premium"
MAX_GAP_SEC = 300.0       # a longer gap between quotes resets the step (no fake flow)


def _f(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


class _Strike:
    __slots__ = ("prev", "iv0", "excess", "buy", "sell", "ema_excess", "ema_signed",
                 "ema_gross", "last_ts")

    def __init__(self) -> None:
        self.prev: dict | None = None      # {mid, iv, vol, ts}
        self.iv0: float | None = None
        self.excess = 0.0                  # session Σ vega·ΔIV·100
        self.buy = self.sell = 0.0         # session signed volume
        self.ema_excess = 0.0
        self.ema_signed = 0.0
        self.ema_gross = 0.0
        self.last_ts: datetime | None = None


class PremiumTracker:
    """One per trading day (the brain resets it with the board)."""

    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.k: dict[tuple[float, str], _Strike] = {}
        self.skew0: float | None = None
        self.skew: dict | None = None
        self.view: dict = {}

    # ---- per tick: update the running totals ----
    def observe(self, ctx) -> None:
        contracts = (ctx.feed or {}).get("contracts") or []
        hl = max(float(getattr(self.cfg, "evidence_half_life_min", 15.0)), 1e-6) * 60.0
        for c in contracts:
            if not isinstance(c, dict) or c.get("side") not in ("call", "put"):
                continue
            k = _f(c.get("strike"))
            if k is None:
                continue
            st = self.k.setdefault((k, c["side"]), _Strike())
            bid, ask, last = _f(c.get("bid")), _f(c.get("ask")), _f(c.get("last"))
            mid = _f(c.get("mid"))
            if mid is None and bid is not None and ask is not None:
                mid = (bid + ask) / 2.0
            iv, vol, vega = _f(c.get("iv")), _f(c.get("volume")), _f(c.get("vega"))
            iv = iv if iv is not None and iv > 0 else None
            if st.iv0 is None and iv is not None:
                st.iv0 = iv
            p = st.prev
            if p is not None:
                dt = (ctx.ts - p["ts"]).total_seconds()
                if 0 < dt <= MAX_GAP_SEC:
                    lam = 0.5 ** (dt / hl)
                    st.ema_excess *= lam
                    st.ema_signed *= lam
                    st.ema_gross *= lam
                    if iv is not None and p["iv"] is not None and vega is not None:
                        x = vega * (iv - p["iv"]) * 100.0
                        st.excess += x
                        st.ema_excess += x
                    if vol is not None and p["vol"] is not None and vol > p["vol"]:
                        dv = vol - p["vol"]
                        share = 0.5
                        if last is not None and bid is not None and ask is not None and ask > bid:
                            share = clip((last - bid) / (ask - bid), 0.0, 1.0)
                        b, s = dv * share, dv * (1.0 - share)
                        st.buy += b
                        st.sell += s
                        st.ema_signed += b - s
                        st.ema_gross += dv
            st.prev = {"mid": mid, "iv": iv, "vol": vol, "ts": ctx.ts}
            st.last_ts = ctx.ts
        self._skew(ctx, contracts)
        self.view = self._levels(ctx)

    def _skew(self, ctx, contracts) -> None:
        spot = float(ctx.spot)
        em = _f((ctx.feed or {}).get("expected_move")) or spot * 0.005
        d = max(em / 2.0, 1e-6)
        ivs = {(float(c["strike"]), c["side"]): _f(c.get("iv")) for c in contracts
               if isinstance(c, dict) and _f(c.get("strike")) is not None}
        puts = [k for (k, s), v in ivs.items() if s == "put" and v and k <= spot]
        calls = [k for (k, s), v in ivs.items() if s == "call" and v and k >= spot]
        if not puts or not calls:
            return
        kp = min(puts, key=lambda k: (abs(k - (spot - d)), k))
        kc = min(calls, key=lambda k: (abs(k - (spot + d)), k))
        sk = (ivs[(kp, "put")] - ivs[(kc, "call")]) * 100.0      # vol points
        if self.skew0 is None:
            self.skew0 = sk
        self.skew = {"put_strike": kp, "call_strike": kc, "skew_pts": round(sk, 4),
                     "drift_pts": round(sk - self.skew0, 4)}

    # ---- scoring ----
    def score(self, strike: float, side: str) -> dict | None:
        st = self.k.get((float(strike), side))
        if st is None or st.prev is None:
            return None
        cfg = self.cfg
        mid = max(st.prev.get("mid") or 0.0, 0.05)
        iv_pts = ((st.prev["iv"] - st.iv0) * 100.0) if (st.prev.get("iv") and st.iv0) else 0.0
        iv_sig = math.tanh(iv_pts / max(cfg.premium_iv_scale_pts, 1e-6))
        gross = st.buy + st.sell
        flow_sess = (st.buy - st.sell) / gross if gross > 0 else 0.0
        flow_rec = st.ema_signed / st.ema_gross if st.ema_gross > 0 else 0.0
        flow = 0.5 * flow_sess + 0.5 * flow_rec
        scale = max(cfg.premium_excess_scale, 1e-6) * mid
        ex = 0.5 * math.tanh(st.excess / scale) + 0.5 * math.tanh(st.ema_excess / scale)
        s = clip(0.35 * iv_sig + 0.35 * flow + 0.30 * ex)
        thr = cfg.premium_pull_min
        return {"strike": float(strike), "side": side, "score": round(s, 4),
                "label": "pull" if s >= thr else "fade" if s <= -thr else "neutral",
                "iv_drift_pts": round(iv_pts, 4), "flow": round(flow, 4),
                "excess": round(st.excess, 4), "buy": round(st.buy, 2),
                "sell": round(st.sell, 2)}

    def _levels(self, ctx) -> dict:
        spot = float(ctx.spot)
        out = []
        for c in sorted(ctx.clusters or [], key=lambda c: c.price):
            side = "call" if c.price > spot else "put"
            k = self._strike_for(c, side)
            sc = self.score(k, side) if k is not None else None
            out.append({"level_id": c.id, "name": c.name, "price": c.price,
                        **(sc or {"strike": k, "side": side, "score": None, "label": None})})
        return {"levels": out, "skew": self.skew}

    def _strike_for(self, cluster, side: str) -> float | None:
        ks = [k for (k, s) in self.k if s == side]
        if not ks:
            return None
        target = cluster.strike if cluster.strike is not None else cluster.price
        return min(ks, key=lambda k: (abs(k - float(target)), -k))

    def close_summary(self, ctx) -> dict:
        """The one-row end-of-day read (lvl_day_summary.premium)."""
        spot = float(ctx.spot)
        calls = [(k, st) for (k, s), st in self.k.items() if s == "call" and st.prev]
        atm = min(calls, key=lambda kv: abs(kv[0] - spot), default=None)
        net = {s: round(sum(st.buy - st.sell for (k, ss), st in self.k.items() if ss == s), 2)
               for s in ("call", "put")}
        lv = [{k: l.get(k) for k in ("name", "price", "side", "strike", "score", "label")}
              for l in (self.view.get("levels") or [])]
        return {"levels": lv, "skew": self.skew,
                "atm_iv": None if atm is None else atm[1].prev.get("iv"),
                "net_call_contracts": net["call"], "net_put_contracts": net["put"]}

    # ---- per pass: evidence (window-independent, same every pass) ----
    def run(self, ctx, board, window_min: float, pass_no: int) -> list[Evidence]:
        sc, posts = ctx.scenario, []
        for scen, tgt, side in (("up", sc.up_target, "call"), ("down", sc.down_target, "put")):
            if tgt is None:
                continue
            k = self._strike_for(tgt, side)
            s = self.score(k, side) if k is not None else None
            if not s or s["label"] == "neutral":
                continue
            posts.append(Evidence(
                AGENT, scen, WEIGHTS["premium_max"] * s["score"], "strike_pull",
                {**s, "level": tgt.name, "level_price": tgt.price},
                f"{side} {s['strike']:g} ({tgt.name}) {s['label']} {s['score']:+.2f} "
                f"(IV {s['iv_drift_pts']:+.1f} pts, flow {s['flow']:+.2f})", pass_no))
        sk = self.skew
        if sk is not None:
            z = math.tanh(sk["drift_pts"] / max(self.cfg.premium_skew_scale_pts, 1e-6))
            if abs(z) >= self.cfg.premium_pull_min:
                scen = "down" if z > 0 else "up"
                posts.append(Evidence(
                    AGENT, scen, WEIGHTS["skew_max"] * abs(z), "skew_drift", dict(sk),
                    f"put skew {'rising' if z > 0 else 'falling'} {sk['drift_pts']:+.1f} pts",
                    pass_no))
        return posts
