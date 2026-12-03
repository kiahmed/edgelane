"""Level-engine retention — one policy, two callers (docs/open_items.md › Levels Engine).

  * the engine itself (tick.py), after the day summary is written at the close
    and once on boot for any day it missed — no cron job;
  * `make db-prune ENGINE=levels` (tools/db_prune.py), on demand.

Policy (everything is per `trade_date`, the ET trading day):

  lvl_ticks                       keep the last REPLAY_KEEP_DAYS trading days —
                                  the replay / scorecard source (the compact
                                  chain per tick also rebuilds the per-strike
                                  premium tracker, so nothing else is needed)
  lvl_evidence, lvl_beliefs,      keep TODAY only: restart restores from them,
  lvl_level_state                 and replay regenerates any past day
  lvl_picks, lvl_legs,            kept (small; grading history / stats). Only an
  lvl_day_summary                 explicit `DAYS=N` on db-prune trims them
  lvl_levels, lvl_level_audit     never deleted here (tiny; replay of a kept day
                                  needs its levels, and a trigger refuses past-date
                                  writes anyway)

Pure: builds the statements; callers execute them (PgStore with the engine's
rw role, or the Supabase Management API in the tool). Every value is a date or
an int — no caller text reaches the SQL.
"""
from __future__ import annotations

from datetime import date, timedelta

TODAY_ONLY = ("lvl_evidence", "lvl_beliefs", "lvl_level_state")
HISTORY = ("lvl_picks", "lvl_legs", "lvl_day_summary")
TICKS = "lvl_ticks"


def _d(x: date) -> str:
    return f"date '{date.fromisoformat(str(x)).isoformat()}'"


def ticks_cutoff_sql(keep_days: int) -> str:
    """trade_date below which lvl_ticks rows go: the oldest of the newest
    `keep_days` distinct trading days. NULL (deletes nothing) when fewer exist."""
    n = max(int(keep_days), 1)
    return (f"(select min(d) from (select distinct trade_date d from {TICKS} "
            f"order by d desc limit {n}) k)")


def statements(today: date, keep_tick_days: int, history_days: int | None = None,
               skip: tuple = ()) -> list[tuple[str, str, str]]:
    """[(table, count_sql, delete_sql)] for the live tables, in a safe order."""
    out = []
    for t in TODAY_ONLY:
        if t not in skip:
            w = f"trade_date < {_d(today)}"
            out.append((t, f"select count(*) as n from {t} where {w}", f"delete from {t} where {w}"))
    if TICKS not in skip:
        w = f"trade_date < {ticks_cutoff_sql(keep_tick_days)}"
        out.append((TICKS, f"select count(*) as n from {TICKS} where {w}",
                    f"delete from {TICKS} where {w}"))
    if history_days is not None:
        cut = today - timedelta(days=max(int(history_days), 0))
        for t in HISTORY:
            if t not in skip:
                w = f"trade_date < {_d(cut)}"
                out.append((t, f"select count(*) as n from {t} where {w}",
                            f"delete from {t} where {w}"))
    return out
