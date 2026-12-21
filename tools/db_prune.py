#!/usr/bin/env python3
"""make db-prune — keep the databases lean (and Supabase under the free tier).

    make db-prune                         dry run: what every engine would delete,
                                          plus Supabase usage vs the free-tier cap
    make db-prune ENGINE=legacy DAYS=N    delete the legacy Matrix engine's rows older
                                          than N days
    make db-prune ENGINE=legacy ALL=1     …all of them (its whole accuracy / regime /
                                          daily-rollup history — engine mode starts empty)
    make db-prune ENGINE=levels           apply the level-engine retention policy
                                          (level_engine/retention.py) + replay rows
    make db-prune ENGINE=simmer DAYS=30   trim Simmer's time-series tables (DAYS required)
    SKIP=table,table   leave those tables alone        DRY=1   preview with an ENGINE

Stores:
  * legacy / simmer → the backend's DuckDB. DuckDB allows one writer process, so
    the delete runs INSIDE the backend: `docker exec <backend> curl
    127.0.0.1/internal/prune` (token + loopback-only route).
  * levels → Supabase Postgres via the Management API (deploy/.env, same as
    `supa`). Live tables follow the engine's own retention policy; replay rows
    (lvl_replay.*) older than REPLAY_RETAIN_DAYS go too.

Secrets (the internal token, the Supabase token) are read from config files and
never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "market" / "backend"))

import supabase_admin as sa                                   # noqa: E402
from level_engine import retention                            # noqa: E402

MARKET_CONFIG = ROOT / "edgelane_market.config"
LEVELS_CONFIG = ROOT / "market" / "backend" / "level_engine" / "facades_levels_engine.config"
BACKEND_CONTAINER = "edgelane-backend"
SIMMER_CONTAINER = "facades-simmer-engine"
BACKEND_PORT = 8789
FREE_TIER_MB = 500
REPLAY_RETAIN_DAYS = 7
REPLAY_TABLES = ("level_state", "evidence", "beliefs", "picks", "legs", "day_summary")
ENGINES = ("legacy", "levels", "simmer")


def _kv(path: Path) -> dict:
    out = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                out[k.strip().upper()] = v.split(" #")[0].strip().strip('"').strip("'")
    return out


def today_et() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


# ---- DuckDB (legacy / simmer), inside the backend ---------------------------
def _duckdb_container(engine: str) -> str:
    """The container that owns the engine's DuckDB file: Simmer's own container
    once split (deploy/.env EDGELANE_BACKEND_ROLE=core — docs/simmer_path_a_spec.md
    §12.5), else the backend. Split but the engine down → fail, never prune the
    backend's frozen copy instead."""
    if engine != "simmer":
        return BACKEND_CONTAINER
    r = subprocess.run(["bash", "-c", ". ops/simmer_lib.sh; simmer_container deploy/.env"],
                       cwd=ROOT, capture_output=True, text=True)
    name = (r.stdout or "").strip() or BACKEND_CONTAINER
    if name == SIMMER_CONTAINER:
        up = subprocess.run(["docker", "ps", "-q", "-f", f"name=^{SIMMER_CONTAINER}$"],
                            capture_output=True, text=True).stdout.strip()
        if not up:
            raise SystemExit(f"ERROR Simmer is split but {SIMMER_CONTAINER} is not running — "
                             "start it (make simmer-engine-start) and prune again")
    return name


def prune_duckdb(engine: str, days: int | None, skip: list[str], dry: bool,
                 all_rows: bool = False) -> dict:
    token = _kv(MARKET_CONFIG).get("INTERNAL_FEED_TOKEN", "")
    if not token:
        raise SystemExit("ERROR INTERNAL_FEED_TOKEN is not set in edgelane_market.config")
    body = json.dumps({"engine": engine, "days": days, "skip": skip, "dry": dry,
                       "all": all_rows})
    # The token travels in the environment (`-e NAME` copies it from ours), so it
    # never appears in argv / `ps`, and is never echoed.
    cmd = ["docker", "exec", "-i", "-e", "PRUNE_TOKEN", _duckdb_container(engine), "sh", "-c",
           f'curl -s -m 300 -X POST -H "Content-Type: application/json" '
           f'-H "X-Internal-Token: $PRUNE_TOKEN" --data-binary @- '
           f'http://127.0.0.1:{BACKEND_PORT}/internal/prune']
    r = subprocess.run(cmd, input=body, capture_output=True, text=True,
                       env={**os.environ, "PRUNE_TOKEN": token})
    if r.returncode != 0:
        raise SystemExit(f"ERROR docker exec failed ({r.returncode}): {r.stderr.strip()[:300]}")
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        raise SystemExit(f"ERROR unexpected backend reply: {r.stdout[:300]}")
    if "tables" not in data:
        raise SystemExit(f"ERROR backend refused: {json.dumps(data)[:300]}")
    return data


# ---- Supabase (levels) -------------------------------------------------------
def _supa():
    env = sa.load_env(sa.ENV_FILE)
    ref = env.get("SUPABASE_PROJECT_REF") or env.get("SUPABASE_URL", "").split("//")[-1].split(".")[0]
    tok = env.get("SUPABASE_ACCESS_TOKEN", "")
    if not ref or not tok:
        raise SystemExit("ERROR set SUPABASE_PROJECT_REF and SUPABASE_ACCESS_TOKEN in deploy/.env")
    return lambda sql: sa.run_sql(ref, tok, sql)


def prune_levels(days: int | None, skip: list[str], dry: bool) -> dict:
    sql = _supa()
    keep = int(_kv(LEVELS_CONFIG).get("REPLAY_KEEP_DAYS") or 10)
    td = today_et()
    out: dict = {"tables": {}}
    for table, count_sql, delete_sql in retention.statements(td, keep, days, tuple(skip)):
        n = int((sql(count_sql) or [{}])[0].get("n") or 0)
        out["tables"][table] = n
        if n and not dry:
            sql(delete_sql)
    cut = f"current_date - {int(REPLAY_RETAIN_DAYS)}"
    for t in REPLAY_TABLES:
        name = f"lvl_replay.{t}"
        if name in skip:
            continue
        n = int((sql(f"select count(*) as n from {name} where trade_date < {cut}") or [{}])[0].get("n") or 0)
        out["tables"][name] = n
        if n and not dry:
            sql(f"delete from {name} where trade_date < {cut}")
    if "lvl_replay.runs" not in skip:
        w = f"created_at < now() - interval '{int(REPLAY_RETAIN_DAYS)} days'"
        n = int((sql(f"select count(*) as n from lvl_replay.runs where {w}") or [{}])[0].get("n") or 0)
        out["tables"]["lvl_replay.runs"] = n
        if n and not dry:
            sql(f"delete from lvl_replay.runs where {w}")
    out["keep_tick_days"] = keep
    return out


def supabase_usage() -> dict:
    sql = _supa()
    total = sql("select round(pg_database_size(current_database()) / 1e6, 1) as mb")
    top = sql("select relname as t, round(pg_total_relation_size(relid) / 1e6, 1) as mb "
              "from pg_stat_user_tables order by pg_total_relation_size(relid) desc limit 8")
    return {"mb": float((total or [{}])[0].get("mb") or 0), "top": top or []}


# ---- report -------------------------------------------------------------------
def _print(engine: str, res: dict, dry: bool) -> None:
    verb = "would delete" if dry else "deleted"
    rows = res.get("tables") or {}
    total = sum(rows.values())
    print(f"\n[{engine}] {verb} {total:,} rows")
    for t, n in rows.items():
        print(f"  {t:34} {n:>10,}")
    if "file_mb_before" in res:
        print(f"  DuckDB file: {res['file_mb_before']} MB → {res['file_mb_after']} MB"
              + ("" if dry else "  (freed space is reused by DuckDB even if the file doesn't shrink)"))
    if res.get("compact_on_restart"):
        print("  → restart the backend (make deploy-be-restart) to shrink the file; "
              "it compacts once on start (~1 s)")
    if "keep_tick_days" in res:
        print(f"  lvl_ticks kept for the last {res['keep_tick_days']} trading days (REPLAY_KEEP_DAYS)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--engine", choices=ENGINES)
    ap.add_argument("--days", type=int)
    ap.add_argument("--skip", default="")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--all", action="store_true", help="legacy with no DAYS: delete every row")
    a = ap.parse_args(argv)
    skip = [s.strip() for s in a.skip.split(",") if s.strip()]
    dry = a.dry or a.engine is None          # a bare run never deletes
    engines = [a.engine] if a.engine else list(ENGINES)
    if a.days is not None and a.days < 0:
        raise SystemExit("ERROR DAYS must be >= 0")
    print("DRY RUN — nothing deleted" if dry else f"PRUNING {', '.join(engines)}")
    for e in engines:
        if e == "simmer" and a.days is None:
            print("\n[simmer] skipped — needs DAYS=N (its tables are live data)")
            continue
        if e == "legacy" and a.days is None and not dry:
            if not a.all:
                raise SystemExit("ERROR ENGINE=legacy with no DAYS deletes ALL legacy history "
                                 "(engine-mode accuracy, regime, daily rollups). Pass DAYS=N, "
                                 "or ALL=1 to confirm.")
            print("\n[legacy] deleting ALL legacy history — engine mode would start empty")
        if e == "levels":
            _print(e, prune_levels(a.days, skip, dry), dry)
        else:
            _print(e, prune_duckdb(e, a.days, skip, dry, all_rows=a.all), dry)
    u = supabase_usage()
    pct = 100.0 * u["mb"] / FREE_TIER_MB
    print(f"\nSupabase: {u['mb']} MB of {FREE_TIER_MB} MB free tier ({pct:.0f}%)")
    for r in u["top"]:
        print(f"  {r.get('t', ''):34} {r.get('mb')} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
