"""Replay Friday 2026-12-18's Path B calls under market-bias rules and made-up bias
sequences (Matrix keeps no bias history, so real flips can't be replayed).

Rules: P1 = as shipped 2026-12-18 (strong bias blocks entry; any non-neutral bias closes an
against-bias trade once the stock gave back half its move for 3 min); P2 = no entry against
any bias (mild too), open trades untouched; P3 = P2 on a reading that held 15 min; P4 = P3 +
the give-back close. Scenarios: none, steady bullish / bearish, flaky (changes after 6, 3,
20 min, repeating) from 10:30. Spreads priced from the option legs' real trades (VWAP ±2/±5,
±15 fallback) — short in-and-out trades are noisy.

Run (from market/backend):  .venv/bin/python -m tests.research.bias_replay   (read-only)"""
import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from tests.research._tradier import API, headers

ET = ZoneInfo("America/New_York"); UTC = timezone.utc
BP, BC = "sell_bull_put", "sell_bear_call"
FR = "2026-12-18"


def z(d, hms):
    return datetime.fromisoformat(f"{d}T{hms}").replace(tzinfo=UTC)


# (symbol, session, call, conf, expiration, entry, exit, exit_reason, exit_call) — from the alerts
TRADES = [
    ("MU",   FR, BC, 78, "2026-12-21", z(FR,"14:32:56"), z(FR,"18:19:12"), "exit", "wait"),
  ("CRWD", FR, BP, 78, "2026-12-24", z(FR,"14:48:58"), z(FR,"14:54:47"), "exit", "wait"),
  ("MRNA", FR, BC, 83, "2026-12-24", z(FR,"14:48:58"), z(FR,"15:24:09"), "exit", "wait"),
  ("MSTR", FR, BP, 72, "2026-12-24", z(FR,"14:48:59"), z(FR,"18:48:42"), "exit", "wait"),
  ("PANW", FR, BP, 78, "2026-12-24", z(FR,"14:48:59"), z(FR,"17:40:30"), "exit", "wait"),
  ("CRWD", FR, BP, 78, "2026-12-24", z(FR,"15:24:09"), z(FR,"17:11:22"), "exit", "wait"),
  ("MRNA", FR, BP, 78, "2026-12-24", z(FR,"16:51:55"), z(FR,"17:21:04"), "exit", "wait"),
  ("MRNA", FR, BP, 78, "2026-12-24", z(FR,"18:29:21"), z(FR,"19:01:39"), "exit", "wait"),
  ("MSTR", FR, BP, 72, "2026-12-24", z(FR,"20:15:54"), z(FR,"20:28:49"), "exit", "wait"),
]

_ts, _lk = {}, {}
async def bars(c, sym, day):
    if (sym, day) not in _ts:
        r = await c.get(f"{API}/timesales", headers=headers(), params={"symbol": sym, "interval": "1min",
            "start": f"{day} 09:30", "end": f"{day} 16:00", "session_filter": "open"})
        d = ((r.json() or {}).get("series") or {}) or {}
        d = d.get("data") or []
        _ts[(sym, day)] = [d] if isinstance(d, dict) else d
    return _ts[(sym, day)]
def vwap(b, t, w):
    """Volume-weighted price of the real trades within w minutes either side of t."""
    t0 = t.astimezone(ET).replace(second=0, microsecond=0, tzinfo=None)
    xs = [x for x in b if abs((datetime.fromisoformat(x["time"]) - t0).total_seconds()) <= w * 60
          and x.get("volume")]
    v = sum(x["volume"] for x in xs)
    return round(sum(x["vwap"] * x["volume"] for x in xs) / v, 4) if v else None
def pair_at(bs, bl, t):
    """Both legs priced over the SAME window: ±2 min, widened to ±5 only if a leg didn't trade."""
    for w in (2, 5):
        s_, l_ = vwap(bs, t, w), vwap(bl, t, w)
        if s_ is not None and l_ is not None:
            return s_, l_, w
    return None, None, None
def price_at(b, t):
    p = vwap(b, t, 2)
    return p, None
def occ(sym, exp, side, k):
    return f"{sym}{exp[2:4]}{exp[5:7]}{exp[8:10]}{'P' if side=='put' else 'C'}{int(round(k*1000)):08d}"
async def strikes(c, sym, exp, side):
    if sym not in _lk:
        r = await c.get(f"{API}/options/lookup", headers=headers(), params={"underlying": sym})
        _lk[sym] = [o for root in (r.json().get("symbols") or []) for o in root.get("options", [])]
    tag = f"{sym}{exp[2:4]}{exp[5:7]}{exp[8:10]}{'P' if side=='put' else 'C'}"
    tail = f"{exp[2:4]}{exp[5:7]}{exp[8:10]}{'P' if side=='put' else 'C'}"
    return sorted({int(o[-8:]) / 1000 for o in _lk[sym] if o[-15:-8] == tail and o[:-15].rstrip("0123456789") == sym})

AGAINST = {"bullish": BC, "mild_bullish": BC, "bearish": BP, "mild_bearish": BP}
STRONG = ("bullish", "bearish")
START, CLOSE = (10, 30), (15, 55)

def mins(day=FR):
    t = datetime.fromisoformat(f"{day}T09:30").replace(tzinfo=ET)
    while (t.hour, t.minute) <= CLOSE:
        yield t; t += timedelta(minutes=1)

def scenario(name):
    """bias label per minute from 10:30 (None before)."""
    if name == "none": return lambda t: None
    if name in ("bullish", "bearish"): return lambda t: name if (t.hour, t.minute) >= START else None
    labels = {"flaky_bull": ["bullish", "neutral", "mild_bullish", "mild_bearish", "bullish", "neutral"],
              "flaky_mixed": ["bullish", "mild_bearish", "neutral", "bearish", "mild_bullish"]}[name]
    durs = [6, 3, 20]            # the user's: a change after 6 min, then 3, then 20, repeating
    seq, m, i = [], 0, 0
    while m < 400:
        seq.append((m, labels[i % len(labels)])); m += durs[i % 3]; i += 1
    def f(t):
        if (t.hour, t.minute) < START: return None
        k = (t.hour * 60 + t.minute) - (START[0] * 60 + START[1])
        return [l for s, l in seq if s <= k][-1]
    return f

def stable(raw, hold=15):
    """A label is used only after it held `hold` minutes; until then the last stable one."""
    cache = {}
    def f(t):
        if t in cache: return cache[t]
        cur = raw(t)
        prev = stable_prev = cache.get(t - timedelta(minutes=1))
        held = all(raw(t - timedelta(minutes=k)) == cur for k in range(hold))
        out = cur if held else prev
        cache[t] = out
        return out
    return f

async def main():
    async with httpx.AsyncClient(timeout=30) as c:
        syms = sorted({s for s, d, *_ in TRADES if d == FR})
        spot = {}
        for s in syms:
            b = await bars(c, s, FR)
            spot[s] = {datetime.fromisoformat(x["time"]).replace(tzinfo=ET): float(x["close"]) for x in b}
        def px(s, t):
            k = t.replace(second=0, microsecond=0)
            while k not in spot[s] and (k.hour, k.minute) > (9, 30): k -= timedelta(minutes=1)
            return spot[s].get(k)
        # engine call timeline per symbol: (start, end, call, exp)
        tl = {s: [(e.astimezone(ET), x.astimezone(ET), call, exp)
                  for (sy, d, call, conf, exp, e, x, *_ ) in TRADES if sy == s and d == FR] for s in syms}
        def engine(s, t):
            for a, b_, call, exp in tl[s]:
                if a <= t < b_: return call, a, exp
            return None, None, None
        async def price(s, exp, call, t_e, t_x):
            side = "put" if call == BP else "call"
            ks = await strikes(c, s, exp, side)
            sp = px(s, t_e)
            otm = sorted([k for k in ks if k < sp], reverse=True) if side == "put" else sorted(k for k in ks if k > sp)
            if len(otm) < 2: return None
            sh, lo = otm[0], otm[1]
            bs = await bars(c, occ(s, exp, side, sh), FR); bl = await bars(c, occ(s, exp, side, lo), FR)
            a = pair_at(bs, bl, t_e); b_ = pair_at(bs, bl, t_x)
            if a[0] is None or b_[0] is None:
                a = (vwap(bs, t_e, 15), vwap(bl, t_e, 15)); b_ = (vwap(bs, t_x, 15), vwap(bl, t_x, 15))
                if None in a or None in b_: return None
            return round(((a[0] - a[1]) - (b_[0] - b_[1])) * 100, 2)

        async def run(policy, biasf):
            trades, alerts, unpriced = [], 0, 0
            for s in syms:
                held = None        # (call, entry_t, exp, start_of_call)
                best = gb = None; side_ref = None
                for t in mins():
                    call, since, exp = engine(s, t)
                    # give-back bookkeeping for the engine's current call
                    if call and since:
                        if side_ref is None or side_ref[0] != since:
                            side_ref = (since, px(s, since)); best = side_ref[1]; gb = None
                        p = px(s, t); sign = 1 if call == BP else -1
                        best = max(best, p) if call == BP else min(best, p)
                        fav, cur = sign * (best - side_ref[1]) / side_ref[1], sign * (p - side_ref[1]) / side_ref[1]
                        if fav >= 0.005 and cur <= fav * 0.5: gb = gb or t
                        else: gb = None
                    else:
                        side_ref = None; gb = None
                    gb_ok = gb is not None and (t - gb) >= timedelta(minutes=3)
                    bias = biasf(t)
                    against = call is not None and AGAINST.get(bias) == call
                    want = call
                    if policy == "P1":          # shipped: strong blocks entry; any non-neutral closes on give-back
                        if against and gb_ok: want = None
                        elif against and bias in STRONG and not (held and held[0] == call): want = None
                    elif policy in ("P2", "P3"):  # proposal: no entry against (mild too); held untouched
                        if against and not (held and held[0] == call): want = None
                    elif policy == "P4":        # P3 + close against on give-back
                        if against and gb_ok: want = None
                        elif against and not (held and held[0] == call): want = None
                    last = (t.hour, t.minute) >= CLOSE
                    if held and (want != held[0] or last):
                        pnl = await price(s, held[2], held[0], held[1], t)
                        trades.append((s, held[0][5:], held[1].strftime("%H:%M"), t.strftime("%H:%M"), pnl))
                        unpriced += pnl is None; alerts += 1; held = None
                    if want and not held and not last:
                        held = (want, t, exp); alerts += 1
            return trades, alerts, unpriced

        print(f"{'scenario':12} {'rules':4} {'trades':>6} {'alerts':>6} {'P&L':>8}  unpriced")
        detail = {}
        for sc in ("none", "bullish", "flaky_bull", "flaky_mixed", "bearish"):
            raw = scenario(sc)
            for pol in (("P0",) if sc == "none" else ("P1", "P2", "P3", "P4")):
                bf = stable(raw) if pol in ("P3", "P4") else raw
                tr, al, un = await run(pol if pol != "P0" else "P0", bf)
                tot = round(sum(x[-1] for x in tr if x[-1] is not None), 2)
                print(f"{sc:12} {pol:4} {len(tr):6} {al:6} {tot:8}  {un}")
                detail[(sc, pol)] = tr
        for key in (("none", "P0"), ("flaky_mixed", "P1"), ("flaky_mixed", "P3")):
            print(key, detail[key])
if __name__ == "__main__":
    asyncio.run(main())
