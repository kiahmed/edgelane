"""DuckDB moves for the Simmer container split (docs/simmer_path_a_spec.md §12.5).

Runs inside the image while BOTH backend containers are stopped (DuckDB allows
one writing process per file):

  python tools/simmer_engine_db.py check      cutover pre-check: refuse if already split
  python tools/simmer_engine_db.py lease-check deploy pre-check: lease table (0054) and paper quotes (0062) applied
  python tools/simmer_engine_db.py seed       cutover: copy the backend's file to
                                              Simmer's own file (a stale one is retired)
  python tools/simmer_engine_db.py trim-core  once split: empty the backend's stale simmer_* rows
  python tools/simmer_engine_db.py retire     failed cutover: retire the seeded file
  python tools/simmer_engine_db.py copy-back  rollback: put Simmer's tables back into
                                              the backend's file, then retire Simmer's
                                              file so a later cutover copies afresh

The file names come from the same config code the containers use (role core vs
simmer), so they can never disagree with what the containers open.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

# `python tools/simmer_engine_db.py` puts tools/ on sys.path, not the backend
# root that holds `app/` — add it.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PREFIX = "simmer_"


def db_paths() -> tuple[Path, Path]:
    """(backend file, Simmer file) for the configured environment."""
    from app.config import load_settings
    saved = os.environ.get("EDGELANE_ROLE")
    try:
        os.environ["EDGELANE_ROLE"] = "core"
        core = load_settings().db_path_expanded
        os.environ["EDGELANE_ROLE"] = "simmer"
        simmer = load_settings().db_path_expanded
    finally:
        if saved is None:
            os.environ.pop("EDGELANE_ROLE", None)
        else:
            os.environ["EDGELANE_ROLE"] = saved
    if core == simmer:
        raise SystemExit("role switch did not change the DuckDB path")
    return core, simmer


def _with_wal(p: Path) -> list[Path]:
    return [p, p.with_name(p.name + ".wal")]


def marker(simmer: Path) -> Path:
    """Present from the seed until a rollback or failed-cutover cleanup: Simmer's
    file is the LIVE one — even while its container is stopped."""
    return simmer.with_name(simmer.name + ".split")


def _retire(simmer: Path, tag: str, now: datetime | None = None) -> bool:
    """Rename Simmer's file (+ WAL) out of the way; True if there was one."""
    stamp = (now or datetime.now()).strftime("%Y%m%d%H%M")
    marker(simmer).unlink(missing_ok=True)
    found = False
    for p in _with_wal(simmer):
        if p.exists():
            p.rename(p.with_name(f"{p.name}.{tag}-{stamp}"))
            found = True
    return found


def seed(core: Path, simmer: Path, now: datetime | None = None) -> str:
    """Copy the backend's file to Simmer's file. Only called while NOT split (the
    cutover refuses otherwise), so the backend's file is the live one and any
    Simmer file left on disk is stale: it is retired, never reused."""
    if marker(simmer).exists():
        raise SystemExit(f"{simmer.name} is LIVE (split marker present) — Simmer is split but its "
                         "container is down. Start it: make simmer-engine-start. To undo the split: "
                         "make simmer-engine-rollback. Refusing to re-seed over live data.")
    note = " (stale file retired)" if _retire(simmer, "stale", now) else ""
    if not core.exists():
        marker(simmer).write_text((now or datetime.now()).isoformat())
        return f"none   {core.name} missing — the engine starts with an empty file{note}"
    for s, d in zip(_with_wal(core), _with_wal(simmer)):
        if s.exists():
            shutil.copy2(s, d)
    marker(simmer).write_text((now or datetime.now()).isoformat())
    return f"copied {core.name} -> {simmer.name} ({simmer.stat().st_size // 1024} KB){note}"


def retire(simmer: Path, now: datetime | None = None) -> str:
    """After a failed cutover: the backend runs Simmer again, so the seeded file
    is already going stale."""
    return f"retired {simmer.name}" if _retire(simmer, "stale", now) else f"none   {simmer.name} missing"


def _migrate(core: Path) -> None:
    """Bring the backend's file to this image's schema first (the engine may run
    newer code than the backend did), exactly as the backend does on boot."""
    from app.db import Database
    db = Database(core)
    db.connect()
    db.close()


def copy_back(core: Path, simmer: Path, now: datetime | None = None, migrate: bool = True) -> str:
    """Replace every simmer_* table in the backend's file with Simmer's copy (one
    transaction, shared columns only), move each id sequence past the copied ids,
    then retire Simmer's file so a later cutover copies afresh."""
    import duckdb
    if not simmer.exists():
        marker(simmer).unlink(missing_ok=True)
        return f"none   {simmer.name} missing — nothing to copy back"
    if migrate:
        _migrate(core)
    con = duckdb.connect(str(core))
    try:
        con.execute(f"ATTACH '{simmer}' AS s (READ_ONLY)")
        def tables(catalog: str) -> set[str]:
            return {r[0] for r in con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_catalog = ? AND table_name LIKE ?", [catalog, PREFIX + "%"]).fetchall()}
        def columns(catalog: str, table: str) -> dict[str, str | None]:
            return {r[0]: r[1] for r in con.execute(
                "SELECT column_name, column_default FROM information_schema.columns "
                "WHERE table_catalog = ? AND table_name = ? ORDER BY ordinal_position",
                [catalog, table]).fetchall()}
        main_db = con.execute("SELECT current_database()").fetchone()[0]
        todo = sorted(tables("s") & tables(main_db))
        con.execute("BEGIN")
        rows = 0
        for t in todo:
            mine = columns(main_db, t)
            shared = [c for c in mine if c in columns("s", t)]
            cols = ", ".join(f'"{c}"' for c in shared)
            con.execute(f'DELETE FROM main."{t}"')
            con.execute(f'INSERT INTO main."{t}" ({cols}) SELECT {cols} FROM s."{t}"')
            rows += con.execute(f'SELECT count(*) FROM main."{t}"').fetchone()[0]
            # An id column fed by a sequence: advance the sequence past the copied
            # ids, or the next insert reuses one (the ids came from Simmer's file).
            for col, default in mine.items():
                m = re.search(r"nextval\('([^']+)'", default or "")
                if m and col in shared:
                    top = con.execute(f'SELECT coalesce(max("{col}"), 0) FROM main."{t}"').fetchone()[0]
                    cur = con.execute(f"SELECT nextval('{m.group(1)}')").fetchone()[0]
                    if top >= cur:
                        con.execute(f"SELECT max(nextval('{m.group(1)}')) FROM range(?)", [int(top - cur + 1)])
        con.execute("COMMIT")
        con.execute("DETACH s")
        con.execute("CHECKPOINT")
    finally:
        con.close()
    _retire(simmer, "rolledback", now)
    return f"copied back {len(todo)} tables ({rows} rows) -> {core.name}; {simmer.name} retired"


def trim_core(core: Path, simmer: Path) -> str:
    """Once split, the backend's simmer_* rows are a frozen pre-cutover copy that
    nothing reads: empty them. Tables stay (the shared schema recreates them on
    boot anyway; rollback copies Simmer's rows back into them). Refuses unless the
    split marker says Simmer's own file is the live one."""
    import duckdb
    if not marker(simmer).exists() or not simmer.exists():
        raise SystemExit(f"not split ({marker(simmer).name} missing) — refusing to empty the backend's Simmer tables")
    if not core.exists():
        return f"none   {core.name} missing"
    con = duckdb.connect(str(core))
    try:
        main_db = con.execute("SELECT current_database()").fetchone()[0]
        todo = sorted(r[0] for r in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_catalog = ? "
            "AND table_type = 'BASE TABLE' AND table_name LIKE ?", [main_db, PREFIX + "%"]).fetchall())
        con.execute("BEGIN")
        rows = 0
        for t in todo:
            rows += con.execute(f'SELECT count(*) FROM main."{t}"').fetchone()[0]
            con.execute(f'DELETE FROM main."{t}"')
        con.execute("COMMIT")
        con.execute("CHECKPOINT")
    finally:
        con.close()
    return f"emptied {len(todo)} simmer_* tables ({rows} stale rows) in {core.name}"


def main(argv: list[str]) -> int:
    def check(c, s):
        if marker(s).exists():
            raise SystemExit(f"{s.name} is LIVE (split marker present) — Simmer is already split. "
                             "Its container is down: make simmer-engine-start. To undo: make simmer-engine-rollback")
        return "ok     not split"
    def lease(c, s):
        # Simmer runs only while it holds its lease (migration 0054); without the
        # table no process holds it and Simmer stops. Probe a separate row.
        import asyncio
        from app import supabase_admin
        async def probe():
            ok = await supabase_admin.acquire_simmer_lease("simmer:probe", "deploy-check", 5)
            await supabase_admin.release_simmer_lease("simmer:probe", "deploy-check")
            # Every paper open / close writes these; without them none of them lands.
            quotes = await supabase_admin.select_many(
                "simmer_paper_trades", "entry_bid,entry_ask,exit_bid,exit_ask", limit=1)
            return ok, quotes is not None
        lease_ok, quotes_ok = asyncio.run(probe())
        if not lease_ok:
            raise SystemExit("Simmer lease table unreachable — apply migration 0054 first (make db-push)")
        if not quotes_ok:
            raise SystemExit("paper trades have no bid / ask columns — apply migration 0062 first (make db-push)")
        return "ok     simmer lease table and paper quote columns reachable"
    actions = {"check": check, "lease-check": lease, "trim-core": lambda c, s: trim_core(c, s), "seed": lambda c, s: seed(c, s), "retire": lambda c, s: retire(s),
               "copy-back": lambda c, s: copy_back(c, s)}
    if len(argv) != 2 or argv[1] not in actions:
        print(__doc__)
        return 2
    core, simmer = db_paths()
    print("  " + actions[argv[1]](core, simmer))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
