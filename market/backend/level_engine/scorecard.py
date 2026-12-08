"""Replay scorecard — does the engine commit to where the day was heading?

    python -m level_engine.scorecard [--days N] [--config PATH]
    make levels-scorecard [DAYS=10] [CONFIG=…]

Offline only: replays the last N recorded days (lvl_ticks, kept for
REPLAY_KEEP_DAYS) through the CURRENT code and config into an in-memory sink —
nothing is written anywhere, and nothing here feeds a live decision.

It grades ALIGNMENT, not touches:

  calls     each directional leg: target reached before its invalidation
            (win) or not (loss) — the §12 grade, re-run on today's rules
  side      the day's realized direction (close vs first tick) and its
            DESTINATION — the furthest level reached on that side (within
            HIT_TOL_PTS). "on side" = share of ticks after the first
            directional call whose call pointed that way
  committed minutes from the first tick to the first directional call
  flips     up ↔ down changes (wait / range in between don't count as flips)
  aimed     whether any leg targeted the destination level

Connects with LVL_REPLAY_DB_URL (read-only on live tables), like levels-replay.
`scorecard(source, cfg, days)` works on any Store (tests use MemoryStore).
"""
from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass, field
from datetime import date

from .config import LevelConfig, load_config
from .replay import load_brain, run_replay
from .store import MemoryStore


@dataclass
class DayCard:
    trade_date: date
    ticks: int
    direction: str                  # up | down | flat
    move_pts: float
    destination: str | None         # level name
    reached: list[str] = field(default_factory=list)
    first_call_min: float | None = None
    on_side_pct: float | None = None
    flips: int = 0
    wins: int = 0
    losses: int = 0
    aimed: bool = False
    targets: list[str] = field(default_factory=list)


def recorded_days(source, n: int) -> list[date]:
    if isinstance(source, MemoryStore):
        ds = sorted({t["trade_date"] for t in source.ticks}, reverse=True)
    else:
        rows = source._q("select distinct trade_date from lvl_ticks order by trade_date desc "
                         "limit %s", (int(n),))
        ds = [r["trade_date"] for r in rows]
    return sorted(ds[:n])


def grade_day(source, cfg: LevelConfig, d: date) -> DayCard | None:
    ticks = source.list_ticks(d)
    spots = [(t["ts"], float(t["spx"])) for t in ticks if t.get("spx")]
    if len(spots) < 2:
        return None
    res = run_replay(source, cfg, d, sink=MemoryStore(), brain=load_brain(cfg))
    o, c = spots[0][1], spots[-1][1]
    hi, lo = max(s for _, s in spots), min(s for _, s in spots)
    tol = float(cfg.hit_tol_pts)
    direction = "up" if c - o > tol else "down" if o - c > tol else "flat"
    levels = [(v["name"], float(v["price"])) for v in res.final_states.values()]
    reached = sorted({n for n, p in levels if (p >= o and hi >= p - tol) or
                      (p < o and lo <= p + tol)})
    dest = None
    if direction == "up":
        ups = [(p, n) for n, p in levels if p >= o and hi >= p - tol]
        dest = max(ups)[1] if ups else None
    elif direction == "down":
        dns = [(p, n) for n, p in levels if p < o and lo <= p + tol]
        dest = min(dns)[1] if dns else None

    card = DayCard(trade_date=d, ticks=res.ticks, direction=direction, move_pts=round(c - o, 2),
                   destination=dest, reached=reached)
    calls = [(ts, call) for ts, call in res.calls]
    first = next((ts for ts, call in calls if call in ("up", "down")), None)
    if first is not None:
        card.first_call_min = round((first - spots[0][0]).total_seconds() / 60.0, 1)
        # call in force at each tick after the first commitment
        on = total = 0
        i, cur = 0, None
        for ts, _ in spots:
            while i < len(calls) and calls[i][0] <= ts:
                cur = calls[i][1]
                i += 1
            if ts < first:
                continue
            total += 1
            on += 1 if cur == direction else 0
        card.on_side_pct = round(100.0 * on / total, 1) if total and direction != "flat" else None
    last_dir = None
    for _, call in calls:
        if call in ("up", "down"):
            if last_dir is not None and call != last_dir:
                card.flips += 1
            last_dir = call
    names = {v.get("name") for v in res.final_states.values()}
    id_name = {k: v["name"] for k, v in res.final_states.items()}
    for leg in res.legs:
        if leg.get("call") not in ("up", "down"):
            continue
        card.wins += leg.get("result") == "win"
        card.losses += leg.get("result") in ("loss", "flipped", "unresolved")
        t = id_name.get(leg.get("target_level_id")) or ((leg.get("target_level") or {}).get("name")
                                                        if isinstance(leg.get("target_level"), dict) else None)
        if t:
            card.targets.append(t)
    card.aimed = dest is not None and dest in card.targets and dest in names
    return card


def check_day(source, cfg: LevelConfig, d: date) -> tuple[int, dict, dict]:
    """Every tick of `d` through the current code; level_engine.coherence on each
    decision. Returns (ticks, {check: count}, {check: first example})."""
    from collections import Counter
    from . import coherence
    from .tick import AuditLevelSource, TickRunner, feed_from_tick_row
    runner = TickRunner(cfg, MemoryStore(), brain=load_brain(cfg), today=lambda: d,
                        persist_ticks=False, persist_outputs=True,
                        level_source=AuditLevelSource(source, d))
    found, ex, n = Counter(), {}, 0
    for row in source.list_ticks(d):
        out = runner.process(feed_from_tick_row(row))
        dec = runner.latest_decision
        if out is None or dec is None:
            continue
        n += 1
        for c, msg in coherence.check(dec, float(out["spot"]), bool(runner.clusters), cfg):
            found[c] += 1
            ex.setdefault(c, f"{str(dec.get('ts'))[11:19]} {msg}")
    return n, dict(found), ex


def scorecard(source, cfg: LevelConfig, days: int) -> list[DayCard]:
    return [c for c in (grade_day(source, cfg, d) for d in recorded_days(source, days)) if c]


def print_cards(cards: list[DayCard], file=None) -> None:
    f = file or sys.stdout
    if not cards:
        print("no recorded days", file=f)
        return
    print(f"{'date':10}  {'day':>10}  {'destination':12} {'1st call':>8}  {'on side':>7}  "
          f"{'flips':>5}  {'legs W–L':>8}  aimed", file=f)
    for c in cards:
        day = f"{c.direction} {c.move_pts:+.0f}"
        fc = "—" if c.first_call_min is None else f"{c.first_call_min:.0f}m"
        side = "—" if c.on_side_pct is None else f"{c.on_side_pct:.0f}%"
        print(f"{c.trade_date}  {day:>10}  {(c.destination or '—'):12} {fc:>8}  {side:>7}  "
              f"{c.flips:>5}  {c.wins:>3}–{c.losses:<4}  {'yes' if c.aimed else 'no'}", file=f)
    w, lo = sum(c.wins for c in cards), sum(c.losses for c in cards)
    sides = [c.on_side_pct for c in cards if c.on_side_pct is not None]
    dest_days = [c for c in cards if c.destination]
    print(f"\n{len(cards)} days · legs {w}–{lo}"
          + (f" ({100.0 * w / (w + lo):.0f}% win)" if w + lo else "")
          + (f" · on side {sum(sides) / len(sides):.0f}% avg" if sides else "")
          + f" · flips {sum(c.flips for c in cards)}"
          + (f" · aimed at the destination {sum(c.aimed for c in dest_days)}/{len(dest_days)} days"
             if dest_days else ""), file=f)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="level_engine.scorecard", description=__doc__.split("\n\n")[0])
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--config", default=None)
    ap.add_argument("--check", action="store_true",
                    help="also run the coherence checks on every tick (level_engine/coherence.py)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    cfg = load_config(a.config)
    if not cfg.lvl_replay_db_url:
        print("LVL_REPLAY_DB_URL is empty — the scorecard reads recorded days with the "
              "facades_levels_engine_replay DSN.", file=sys.stderr)
        return 2
    from .store import PgStore
    source = PgStore(cfg.lvl_replay_db_url)
    try:
        print_cards(scorecard(source, cfg, max(a.days, 1)))
        if a.check:
            print("\ncoherence (every tick, current code):")
            for d in recorded_days(source, max(a.days, 1)):
                n, found, ex = check_day(source, cfg, d)
                print(f"  {d}  {n} ticks  " + (", ".join(f"{k} {v}" for k, v in found.items())
                                               or "clean"))
                for k, msg in ex.items():
                    print(f"      {k}: {msg}")
    finally:
        source.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
