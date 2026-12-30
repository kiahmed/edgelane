"""EDGELANE_ROLE — one image, two services (docs/simmer_path_a_spec.md §12.5).

`all` (default) must behave exactly as the single backend always did; `core`
and `simmer` must each run only their own loops, routes and DuckDB file.
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI

from app import config as config_module
from app import core_boot, main, role, simmer_boot
from app.config import Settings


def _path_list(routes) -> list[str]:
    """Every served path, in order. This FastAPI keeps an included router as one
    entry (`original_router`) rather than flattening it into the app."""
    out: list[str] = []
    for r in routes:
        if hasattr(r, "path"):
            out.append(r.path)
        else:
            out.extend(_path_list(r.original_router.routes))
    return out


def _paths(app: FastAPI) -> set[str]:
    return set(_path_list(app.routes))


# ── role parsing ─────────────────────────────────────────────────────────────

def test_default_role_is_all(monkeypatch):
    monkeypatch.delenv("EDGELANE_ROLE", raising=False)
    assert role.current() == "all"
    assert role.runs_core() and role.runs_simmer()


@pytest.mark.parametrize("raw,expected", [("core", "core"), ("simmer", "simmer"), ("all", "all"),
                                          (" Simmer ", "simmer"), ("", "all")])
def test_role_values(monkeypatch, raw, expected):
    monkeypatch.setenv("EDGELANE_ROLE", raw)
    assert role.current() == expected


def test_unknown_role_stops_the_boot(monkeypatch):
    monkeypatch.setenv("EDGELANE_ROLE", "simmr")
    with pytest.raises(RuntimeError):
        role.current()


def test_role_split():
    assert role.runs_core("core") and not role.runs_simmer("core")
    assert role.runs_simmer("simmer") and not role.runs_core("simmer")


# ── DuckDB file per service ──────────────────────────────────────────────────

def test_simmer_role_gets_its_own_db_file(monkeypatch, tmp_path):
    s = Settings(db_path=str(tmp_path / "market.duckdb"), auth_enabled=False)
    names = {}
    for r in ("all", "core", "simmer"):
        monkeypatch.setenv("EDGELANE_ROLE", r)
        names[r] = s.db_path_expanded.name
    assert names["all"] == names["core"]                 # unchanged file for the existing backend
    assert names["simmer"] != names["core"]              # one writer per file
    assert names["simmer"] == names["core"].replace("market-", "market-simmer-")
    monkeypatch.delenv("EDGELANE_ROLE")
    assert s.db_path_expanded.name == names["all"]       # no env → as before


# ── routes ───────────────────────────────────────────────────────────────────

def test_all_role_mounts_exactly_what_the_app_serves():
    """Role `all` is today's backend: same routes, same order."""
    fresh = FastAPI()
    main.mount_routers(fresh, "all")
    base = _paths(FastAPI())
    mounted = [p for p in _path_list(fresh.routes) if p not in base]
    served = [p for p in _path_list(main.app.routes) if p not in base and p not in ("/healthz", "/")]
    assert main.ROLE == "all"
    assert mounted == served


def test_simmer_role_serves_only_simmer_routes():
    fresh = FastAPI()
    main.mount_routers(fresh, "simmer")
    own = _paths(fresh) - _paths(FastAPI())
    assert "/internal/prune" in own                      # db-prune reaches Simmer's own DuckDB file
    own -= {"/internal/prune"}
    assert own and all(p.startswith("/simmer") for p in own)


def test_core_role_serves_no_simmer_routes():
    fresh = FastAPI()
    main.mount_routers(fresh, "core")
    own = _paths(fresh) - _paths(FastAPI())
    assert not any(p.startswith("/simmer") for p in own)
    assert "/status" in own


def test_core_plus_simmer_is_everything():
    a, c, s = FastAPI(), FastAPI(), FastAPI()
    main.mount_routers(a, "all"); main.mount_routers(c, "core"); main.mount_routers(s, "simmer")
    assert _paths(c) | _paths(s) == _paths(a)
    # no route served twice — except the loopback-only prune, one per DuckDB file
    assert (_paths(c) & _paths(s)) - _paths(FastAPI()) == {"/internal/prune"}


# ── loops ────────────────────────────────────────────────────────────────────

class _FakeDB:
    def __init__(self, path): self.path = path
    def connect(self): return None
    def seed_strike_profiles(self, profiles): return None
    def close(self): return None


@pytest.fixture
def boot(monkeypatch, tmp_path):
    """Run the app lifespan under a role with every loop replaced by a marker."""
    started: list[str] = []

    def loop(name):
        async def _run(*a, **k):
            started.append(name)
            await asyncio.Event().wait()
        return _run

    async def _true(*a, **k): return True
    async def _zero(*a, **k): return 0

    saved = config_module._cached
    config_module._cached = Settings(db_path=str(tmp_path / "market.duckdb"), auth_enabled=False,
                                     tradier_token="", tradier_sandbox_token="")
    monkeypatch.setattr(main, "Database", _FakeDB)
    monkeypatch.setattr(core_boot, "poll_loop", loop("poll"))
    monkeypatch.setattr(core_boot, "evaluator_loop", loop("evaluator"))
    monkeypatch.setattr(simmer_boot, "simmer_loop", loop("simmer"))
    monkeypatch.setattr(core_boot, "evaluator_rehydrate_regime", lambda *a, **k: None)
    monkeypatch.setattr(core_boot.tcfg, "operator_uids", lambda: [])
    monkeypatch.setattr(core_boot.tcfg, "refresh_ticker_setup", _true)
    monkeypatch.setattr(core_boot.tcfg, "ticker_setup_loop", loop("torque_setup"))
    monkeypatch.setattr(simmer_boot.scfg, "refresh_setup", _true)
    monkeypatch.setattr(simmer_boot.scfg, "setup_loop", loop("simmer_setup"))
    monkeypatch.setattr(core_boot.torque, "resume_active_torque_watchers", _zero)
    monkeypatch.setattr(core_boot.supabase_admin, "acquire_simmer_lease", _true)

    async def _boot(r: str) -> set[str]:
        started.clear()
        monkeypatch.setattr(main, "ROLE", r)
        async with main.lifespan(FastAPI()):
            await asyncio.sleep(0.05)
        return set(started)

    yield _boot
    config_module._cached = saved


CORE_LOOPS = {"poll", "evaluator", "torque_setup"}
SIMMER_LOOPS = {"simmer", "simmer_setup"}


async def test_all_role_starts_every_loop(boot):
    assert await boot("all") == CORE_LOOPS | SIMMER_LOOPS


async def test_core_role_starts_no_simmer_loop(boot):
    assert await boot("core") == CORE_LOOPS


async def test_simmer_role_starts_only_simmer_loops(boot, monkeypatch):
    monkeypatch.setattr("app.level_view.levels_mode", lambda s: True)
    assert await boot("simmer") == SIMMER_LOOPS


async def test_simmer_reads_matrix_bias_from_memory_only_where_matrix_runs(boot, monkeypatch):
    """Engine mode: Simmer reads Matrix's bias from the poller's memory — possible only
    when both run in one process. The starter hands it over; Simmer imports no poller."""
    from app import simmer_market_direction as md
    monkeypatch.setattr("app.level_view.levels_mode", lambda s: True)
    monkeypatch.setattr(md, "engine_bias", "unset")
    await boot("all")
    assert md.engine_bias is core_boot.matrix_bias
    await boot("simmer")
    assert md.engine_bias is None
    monkeypatch.setattr(md, "engine_bias", "unset")
    await boot("core")
    assert md.engine_bias == "unset"              # a core process never touches Simmer


# ── Cloudflare tunnel rule (tools/simmer_tunnel_route.py) ────────────────────

def _route_tool():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[3] / "tools" / "simmer_tunnel_route.py"
    spec = importlib.util.spec_from_file_location("simmer_tunnel_route", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_tunnel_rule_goes_in_front_of_the_host_and_touches_nothing_else():
    t = _route_tool()
    before = [{"hostname": "edge.facades.trade", "service": "http://edgelane-backend:8789"},
              {"hostname": "reflex.facades.trade", "service": "http://reflex-webapp:8090"},
              {"service": "http_status:404"}]
    after = t.with_rule(before)
    assert after[0] == {"hostname": "edge.facades.trade", "path": "^/simmer/",
                        "service": "http://facades-simmer-engine:8789"}
    assert after[1:] == before                     # every other rule, same order
    assert t.with_rule(after) == after             # idempotent
    assert t.without_rule(after) == before         # rollback restores it exactly


def test_tunnel_rule_matches_every_simmer_route_and_no_core_route():
    import re
    t = _route_tool()
    c, s = FastAPI(), FastAPI()
    main.mount_routers(c, "core"); main.mount_routers(s, "simmer")
    base = _paths(FastAPI())
    assert all(re.search(t.PATH, p) for p in _paths(s) - base - {"/internal/prune"})
    assert not any(re.search(t.PATH, p) for p in (_paths(c) - base) | {"/", "/healthz"})


# ── levels-mode guard ────────────────────────────────────────────────────────

async def test_simmer_role_refuses_engine_mode(boot, monkeypatch):
    monkeypatch.setattr("app.level_view.levels_mode", lambda s: False)
    with pytest.raises(RuntimeError, match="MATRIX_DECISION_SOURCE=levels"):
        await boot("simmer")


async def test_simmer_role_starts_in_levels_mode(boot, monkeypatch):
    monkeypatch.setattr("app.level_view.levels_mode", lambda s: True)
    assert await boot("simmer") == SIMMER_LOOPS


async def test_core_and_all_do_not_need_levels_mode(boot, monkeypatch):
    monkeypatch.setattr("app.level_view.levels_mode", lambda s: False)
    assert await boot("core") == CORE_LOOPS
    assert await boot("all") == CORE_LOOPS | SIMMER_LOOPS


# ── DuckDB seed / copy-back (tools/simmer_engine_db.py) ──────────────────────

def _db_tool():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "tools" / "simmer_engine_db.py"
    spec = importlib.util.spec_from_file_location("simmer_engine_db", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _mkdb(path, rows_simmer, rows_matrix):
    import duckdb
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE simmer_news (id INTEGER, h TEXT)")
    con.execute("CREATE TABLE bias_decisions (id INTEGER)")
    for r in rows_simmer:
        con.execute("INSERT INTO simmer_news VALUES (?, ?)", r)
    for r in rows_matrix:
        con.execute("INSERT INTO bias_decisions VALUES (?)", [r])
    con.close()


def _rows(path, table):
    import duckdb
    con = duckdb.connect(str(path), read_only=True)
    try:
        return sorted(con.execute(f"SELECT * FROM {table}").fetchall())
    finally:
        con.close()


def test_seed_copies_and_marks_the_split(tmp_path):
    t = _db_tool()
    core, sm = tmp_path / "market-prod.duckdb", tmp_path / "market-simmer-prod.duckdb"
    _mkdb(core, [(1, "a")], [1])
    assert t.seed(core, sm).startswith("copied")
    assert _rows(sm, "simmer_news") == [(1, "a")]
    assert t.marker(sm).exists()


def test_seed_refuses_over_a_live_file_even_with_the_engine_down(tmp_path):
    """Split + engine stopped (deploy-down, crash, reboot): the marker says the
    Simmer file is live — a re-run of the cutover must never re-seed over it."""
    import duckdb
    t = _db_tool()
    core, sm = tmp_path / "market-prod.duckdb", tmp_path / "market-simmer-prod.duckdb"
    _mkdb(core, [(1, "a")], [1])
    t.seed(core, sm)
    con = duckdb.connect(str(sm)); con.execute("INSERT INTO simmer_news VALUES (2, 'engine row')"); con.close()
    with pytest.raises(SystemExit, match="LIVE"):
        t.seed(core, sm)
    with pytest.raises(SystemExit, match="already split"):
        _check(t, core, sm)
    assert _rows(sm, "simmer_news") == [(1, "a"), (2, "engine row")]   # untouched


def _check(t, core, sm):
    import types
    real = t.db_paths
    t.db_paths = lambda: (core, sm)
    try:
        return t.main(["x", "check"])
    finally:
        t.db_paths = real


def test_check_passes_when_not_split(tmp_path):
    t = _db_tool()
    assert _check(t, tmp_path / "c.duckdb", tmp_path / "s.duckdb") == 0


def test_a_leftover_file_without_marker_is_stale_and_retired(tmp_path):
    from datetime import datetime
    t = _db_tool()
    core, sm = tmp_path / "market-prod.duckdb", tmp_path / "market-simmer-prod.duckdb"
    _mkdb(core, [(1, "a"), (2, "newer")], [1])
    _mkdb(sm, [(1, "a")], [])                                            # no marker → stale
    msg = t.seed(core, sm, now=datetime(2026, 12, 22, 17, 0))
    assert "stale file retired" in msg
    assert _rows(sm, "simmer_news") == [(1, "a"), (2, "newer")]
    assert (tmp_path / "market-simmer-prod.duckdb.stale-202612221700").exists()


def test_retire_after_a_failed_cutover(tmp_path):
    t = _db_tool()
    core, sm = tmp_path / "market-prod.duckdb", tmp_path / "market-simmer-prod.duckdb"
    _mkdb(core, [], [])
    t.seed(core, sm)
    assert t.retire(sm).startswith("retired") and not sm.exists()
    assert not t.marker(sm).exists()                                     # next cutover can seed
    assert t.retire(sm).startswith("none")


def test_seed_with_no_backend_file(tmp_path):
    t = _db_tool()
    assert t.seed(tmp_path / "nope.duckdb", tmp_path / "s.duckdb").startswith("none")


def test_copy_back_restores_simmer_rows_and_keeps_matrix_rows(tmp_path):
    from datetime import datetime
    t = _db_tool()
    core, sm = tmp_path / "market-prod.duckdb", tmp_path / "market-simmer-prod.duckdb"
    _mkdb(core, [(1, "old")], [1, 2, 3])                           # backend kept writing Matrix rows
    _mkdb(sm, [(1, "old"), (2, "since cutover")], [1])             # engine wrote new Simmer rows
    msg = t.copy_back(core, sm, now=datetime(2026, 12, 21, 18, 0), migrate=False)
    assert "1 tables" in msg
    assert _rows(core, "simmer_news") == [(1, "old"), (2, "since cutover")]
    assert _rows(core, "bias_decisions") == [(1,), (2,), (3,)]    # Matrix untouched
    assert not sm.exists()                                         # retired → next cutover copies afresh
    assert not t.marker(sm).exists()
    assert (tmp_path / "market-simmer-prod.duckdb.rolledback-202612211800").exists()


def test_copy_back_without_simmer_file(tmp_path):
    t = _db_tool()
    assert t.copy_back(tmp_path / "c.duckdb", tmp_path / "s.duckdb", migrate=False).startswith("none")


def test_copy_back_takes_only_shared_columns(tmp_path):
    """The engine may run newer code (an extra column): rollback must not fail."""
    import duckdb
    t = _db_tool()
    core, sm = tmp_path / "market-prod.duckdb", tmp_path / "market-simmer-prod.duckdb"
    _mkdb(core, [], [])
    _mkdb(sm, [(7, "x")], [])
    con = duckdb.connect(str(sm)); con.execute("ALTER TABLE simmer_news ADD COLUMN extra INTEGER DEFAULT 5"); con.close()
    t.copy_back(core, sm, migrate=False)
    assert _rows(core, "simmer_news") == [(7, "x")]


def test_copy_back_on_the_real_schema_keeps_ids_unique(tmp_path):
    """Real Database schema: after copying Simmer's readiness rows (ids from ITS
    sequence) back, the backend's next insert must not reuse an id."""
    import duckdb
    from app.db import Database
    t = _db_tool()
    core, sm = tmp_path / "market-prod.duckdb", tmp_path / "market-simmer-prod.duckdb"
    for path in (core, sm):
        db = Database(path); db.connect(); db.close()
    ins = ("INSERT INTO simmer_readiness (ts, symbol, expiration) "
           "VALUES (now(), 'TSLA', DATE '2026-12-24') RETURNING id")
    con = duckdb.connect(str(core)); con.execute(ins); con.close()            # backend: id 1
    con = duckdb.connect(str(sm))
    ids = [con.execute(ins).fetchone()[0] for _ in range(50)]                  # engine: ids 1..50
    con.close()
    t.copy_back(core, sm)                                                      # migrate=True path
    con = duckdb.connect(str(core))
    new_id = con.execute(ins).fetchone()[0]                                    # must not collide
    n = con.execute("SELECT count(*) FROM simmer_readiness").fetchone()[0]
    con.close()
    assert new_id > max(ids) and n == 51


def test_trim_core_empties_only_simmer_tables_and_only_when_split(tmp_path):
    import duckdb
    t = _db_tool()
    core, sm = tmp_path / "market-prod.duckdb", tmp_path / "market-simmer-prod.duckdb"
    _mkdb(core, [(1, "a"), (2, "b")], [1])
    con = duckdb.connect(str(core)); con.execute("CREATE TABLE gex_snapshots (id INTEGER)")
    con.execute("INSERT INTO gex_snapshots VALUES (9)"); con.close()
    with pytest.raises(SystemExit, match="not split"):
        t.trim_core(core, sm)                       # no marker → refuses
    assert _rows(core, "simmer_news") == [(1, "a"), (2, "b")]
    t.seed(core, sm)                                # split: Simmer's file is live
    msg = t.trim_core(core, sm)
    assert msg.startswith("emptied") and _rows(core, "simmer_news") == []
    assert _rows(sm, "simmer_news") == [(1, "a"), (2, "b")]          # Simmer's copy untouched
    con = duckdb.connect(str(core))
    assert con.execute("SELECT count(*) FROM gex_snapshots").fetchone()[0] == 1   # Matrix untouched
    con.close()


@pytest.mark.parametrize("lease,quotes,says", [(True, [], None), (False, [], "0054"), (True, None, "0062")])
def test_the_deploy_check_names_the_missing_simmer_migration(monkeypatch, tmp_path, lease, quotes, says):
    from app import supabase_admin
    from tools import simmer_engine_db as tool

    async def take(*a):
        return lease

    async def read(*a, **k):
        return quotes
    monkeypatch.setattr(supabase_admin, "acquire_simmer_lease", take)
    monkeypatch.setattr(supabase_admin, "release_simmer_lease", take)
    monkeypatch.setattr(supabase_admin, "select_many", read)
    monkeypatch.setattr(tool, "db_paths", lambda: (tmp_path / "core", tmp_path / "simmer"))
    if says is None:
        assert tool.main(["x", "lease-check"]) == 0
    else:
        with pytest.raises(SystemExit, match=says):
            tool.main(["x", "lease-check"])
