"""Does Nasdaq-100 breadth (share of members up vs yesterday's close — RelativeQs's
`equal_weight_pct`) work as a market-direction filter for the RQ overnight movers?

Rebuilds breadth from Tradier prices (RQ keeps no intraday history), then for every RQ
mover-day: call = the gap direction; enter at START or later once the filter isn't
against the call (bull ≥60% up, bear ≤40%, else neutral); hold to 15:55. Scored by the
stock's own move (win = closed on the call's side of the entry). Filters: none, QQQ
price direction (≈ size-weighted member move), breadth, size-weighted breadth.

Run (from market/backend):  .venv/bin/python -m tests.research.breadth_filter
Read-only: Simmer's simmer_overnight rows + Tradier. Prices cached in tests/research/.cache.
Members/weights: RQ's app/data/qqq_holdings.json (RQ_HOLDINGS to override the path) and
the member list in .cache/ndx.txt (fetched from Nasdaq's public list if missing)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import httpx

from app import supabase_admin
from tests.research._tradier import cached, daily, env_path, last_at, save, series, CACHE_DIR

HOLDINGS = env_path("RQ_HOLDINGS", "/mnt/c/soljet_dev/RelativeQs/backend/app/data/qqq_holdings.json")
FIRST_DAY, LAST_DAY, FINE_FROM = "2026-11-02", "2026-12-18", "2026-11-20"
HI, LO = 0.60, 0.40


def members() -> list[str]:
    p = CACHE_DIR / "ndx.txt"
    if not p.exists():
        r = httpx.get("https://api.nasdaq.com/api/quote/list-type/nasdaq100", timeout=20,
                      headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        CACHE_DIR.mkdir(exist_ok=True)
        p.write_text("\n".join(x["symbol"] for x in r.json()["data"]["data"]["rows"]))
    return p.read_text().split()


async def load() -> dict:
    data = cached("breadth_prices.pkl")
    if data:
        return data
    rows = await supabase_admin.select_many(
        "simmer_overnight", "symbol,session_date,dir,gap",
        {"session_date": f"gte.{FIRST_DAY}"}, order="session_date.asc", limit=2000)
    syms = sorted(set(members()) | {r["symbol"] for r in rows})
    async with httpx.AsyncClient(timeout=60) as c:
        async def one(sym):
            return sym, (await series(c, sym, "5min", FIRST_DAY, LAST_DAY),
                         await series(c, sym, "1min", FINE_FROM, LAST_DAY),
                         await daily(c, sym, "2026-10-26", LAST_DAY))
        px = dict(await asyncio.gather(*[one(s) for s in syms]))
    data = {"rows": rows, "px": px}
    save("breadth_prices.pkl", data)
    return data


def clock(step: int, start: str = "09:30", end: str = "15:55"):
    t = datetime.strptime(start, "%H:%M")
    while t.strftime("%H:%M") <= end:
        yield t.strftime("%H:%M")
        t += timedelta(minutes=step)


def label(x: float) -> str:
    return "bull" if x >= HI else "bear" if x <= LO else "neutral"


def build(px: dict, days: list[str], weights: dict) -> dict:
    """{(step, day): {"HH:MM": (breadth, size-weighted breadth, size-weighted move)}}"""
    ms = members()
    out = {}
    for step in (3, 5):
        for d in [x for x in days if step == 5 or x >= FINE_FROM]:
            fine = 1 if step == 3 else 0
            pcs = {m: px[m][2][max(k for k in px[m][2] if k < d)] for m in ms
                   if m in px and any(k < d for k in px[m][2])}
            pts = {}
            for t in clock(step):
                up = n = 0
                wu = wn = wr = 0.0
                for m, pc in pcs.items():
                    p = last_at(px[m][fine].get(d, {}), t)
                    if p is None:
                        continue
                    w = weights.get(m, 0.0)
                    n += 1; wn += w; wr += w * (p / pc - 1)
                    if p > pc:
                        up += 1; wu += w
                if n >= 80:
                    pts[t] = (up / n, wu / wn if wn else 0.5, wr / wn if wn else 0.0)
            if len(pts) > 10:
                out[(step, d)] = pts
    return out


def run(rows, px, br, step, sig, hold, start, day_ok=None):
    """→ (trades, wins, avg move %, skipped, label changes per day)"""
    moves, skipped, changes = [], 0, []
    for r in rows:
        d = r["session_date"]
        pts = br.get((step, d))
        if not pts or (day_ok and not day_ok(d)):
            continue
        bars = px.get(r["symbol"], ({}, {}, {}))[1 if step == 3 else 0].get(d, {})
        close = last_at(bars, "15:55")
        if not bars or close is None:
            continue
        sg = 1 if r["dir"] == "up" else -1
        stable = cand = since = None
        n_changes, entry = 0, None
        for t in clock(step):
            if t not in pts:
                continue
            b, cw, mv = pts[t]
            lab = {"none": "neutral", "breadth": label(b), "sizew": label(cw),
                   "qqq": "bull" if mv > 0.002 else "bear" if mv < -0.002 else "neutral"}[sig]
            if lab != cand:
                cand, since = lab, t
            age = (datetime.strptime(t, "%H:%M") - datetime.strptime(since, "%H:%M")).seconds / 60
            if stable is None:
                stable = lab                                 # the first reading counts at once
            elif lab != stable and age >= hold:
                stable = lab
                n_changes += 1
            if t < start or t > "15:00":
                continue
            if not ((stable == "bear" and sg > 0) or (stable == "bull" and sg < 0)):
                entry = last_at(bars, t)
                break
        changes.append(n_changes)
        if not entry:
            skipped += 1
            continue
        moves.append(sg * (close / entry - 1))
    n = len(moves)
    return (n, sum(m > 0 for m in moves), 100 * sum(moves) / n if n else 0.0, skipped,
            sum(changes) / len(changes) if changes else 0.0)


def main() -> None:
    data = asyncio.run(load())
    rows, px = data["rows"], data["px"]
    weights = json.load(open(HOLDINGS))["weights"]
    days = sorted({r["session_date"] for r in rows})
    br = build(px, days, weights)
    print(f"RQ mover sessions {len(days)} ({days[0]} → {days[-1]}), name-days {len(rows)}")
    for start in ("09:30", "10:00", "10:30"):
        print(f"\n== entry from {start}, held to 15:55 ==")
        print(f"{'samples':>7} {'days':8} {'filter':8} {'hold':>4} {'trades':>6} {'win%':>5} "
              f"{'avg move':>8} {'skipped':>7} {'changes/day':>11}")
        for step, period in ((5, "all"), (3, "Nov20+"), (5, "Nov20+")):
            ok = (lambda d: d >= FINE_FROM) if period == "Nov20+" else None
            for sig in ("none", "qqq", "breadth", "sizew"):
                for hold in ((0,) if sig == "none" else (0, 15)):
                    n, w, avg, sk, ch = run(rows, px, br, step, sig, hold, start, ok)
                    print(f"{step:>7} {period:8} {sig:8} {hold:>4} {n:6} {100 * w / max(n, 1):5.0f} "
                          f"{avg:+7.2f}% {sk:7} {ch:11.1f}")


if __name__ == "__main__":
    main()
