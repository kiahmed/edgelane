"""make db-prune: the DuckDB prune (inside the backend), its internal route's
guards, and the level-engine retention SQL. Hermetic — a temp DuckDB, no Supabase."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db import Database
from app.routes import prune as prune_route
from level_engine import retention


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "t.duckdb")
    d.connect()
    old = datetime(2026, 11, 1)
    new = datetime.now(timezone.utc).replace(tzinfo=None)
    con = d.connect()
    for ts in (old, old, new):
        con.execute("INSERT INTO bias_decisions (ts, symbol, expiration, spot_at_decision) "
                    "VALUES (?, 'SPX', DATE '2026-11-01', 7000)", [ts])
    return d


def _count(d, t):
    return d.connect().execute(f"SELECT count(*) FROM {t}").fetchone()[0]


def test_dead_tables_are_gone(db):
    have = {r[0] for r in db.connect().execute(
        "SELECT table_name FROM information_schema.tables").fetchall()}
    assert not {"gex_snapshots", "gex_profile_snapshots", "edgelane_provider_display",
                "news_signal_seen"} & have


def test_dry_run_counts_and_deletes_nothing(db):
    out = db.prune("legacy", None, dry=True)
    assert out["tables"]["bias_decisions"] == 3
    assert _count(db, "bias_decisions") == 3


def test_days_keeps_recent_rows(db):
    out = db.prune("legacy", datetime.now(timezone.utc) - timedelta(days=5), dry=False)
    assert out["tables"]["bias_decisions"] == 2
    assert _count(db, "bias_decisions") == 1


def test_all_rows_and_skip(db):
    db.prune("legacy", None, skip=("bias_decisions",), dry=False)
    assert _count(db, "bias_decisions") == 3
    db.prune("legacy", None, dry=False)
    assert _count(db, "bias_decisions") == 0


def test_unknown_engine_refused(db):
    with pytest.raises(ValueError):
        db.prune("levels", None)


# ---- the internal route's guards ------------------------------------------
def _client(monkeypatch, token="tok", host="127.0.0.1"):
    from types import SimpleNamespace
    monkeypatch.setattr(prune_route, "get_settings",
                        lambda: SimpleNamespace(internal_feed_token=token))
    app = FastAPI()
    app.include_router(prune_route.router)
    return TestClient(app, client=(host, 5555))


def test_prune_route_needs_token_loopback_and_no_tunnel(monkeypatch):
    body = {"engine": "legacy", "dry": True}
    c = _client(monkeypatch)
    assert c.post("/internal/prune", json=body).status_code == 404               # no token
    assert c.post("/internal/prune", json=body,
                  headers={"X-Internal-Token": "bad"}).status_code == 404
    assert c.post("/internal/prune", json=body, headers={
        "X-Internal-Token": "tok", "Cf-Ray": "x"}).status_code == 404              # tunnel
    other = _client(monkeypatch, host="172.18.0.5")
    assert other.post("/internal/prune", json=body,
                      headers={"X-Internal-Token": "tok"}).status_code == 404       # not loopback
    blank = _client(monkeypatch, token="")
    assert blank.post("/internal/prune", json=body,
                      headers={"X-Internal-Token": ""}).status_code == 404          # fails closed


def test_prune_route_simmer_needs_days(monkeypatch):
    c = _client(monkeypatch)
    r = c.post("/internal/prune", json={"engine": "simmer"}, headers={"X-Internal-Token": "tok"})
    assert r.status_code == 400
    bad = c.post("/internal/prune", json={"engine": "levels"}, headers={"X-Internal-Token": "tok"})
    assert bad.status_code == 422


# ---- level-engine retention SQL ---------------------------------------------
def test_retention_policy_sql():
    st = {t: (c, d) for t, c, d in retention.statements(date(2026, 12, 3), 10)}
    assert set(st) == {"lvl_evidence", "lvl_beliefs", "lvl_level_state", "lvl_ticks"}
    assert "trade_date < date '2026-12-03'" in st["lvl_evidence"][1]
    assert "limit 10" in st["lvl_ticks"][1]
    hist = {t for t, *_ in retention.statements(date(2026, 12, 3), 10, history_days=30)}
    assert {"lvl_picks", "lvl_legs", "lvl_day_summary"} <= hist
    skipped = {t for t, *_ in retention.statements(date(2026, 12, 3), 10, skip=("lvl_ticks",))}
    assert "lvl_ticks" not in skipped


def test_legacy_all_needs_explicit_opt_in(monkeypatch):
    c = _client(monkeypatch)
    h = {"X-Internal-Token": "tok"}
    r = c.post("/internal/prune", json={"engine": "legacy", "dry": False}, headers=h)
    assert r.status_code == 400 and "ALL=1" in r.json()["detail"]


def test_tool_refuses_legacy_all_without_flag():
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[4] / "tools"))
    import db_prune
    with pytest.raises(SystemExit) as e:
        db_prune.main(["--engine", "legacy"])
    assert "ALL=1" in str(e.value)


def test_prune_rebuilds_with_index_and_sequence_intact(db):
    """No bulk DELETE (it can corrupt a DuckDB index and kill the DB): the table
    is rebuilt; its index exists again and new inserts still get ids."""
    db.prune("legacy", datetime.now(timezone.utc) - timedelta(days=5), dry=False)
    con = db.connect()
    idx = {r[0] for r in con.execute("SELECT index_name FROM duckdb_indexes()").fetchall()}
    assert "idx_bias_lookup" in idx
    con.execute("INSERT INTO bias_decisions (ts, symbol, expiration, spot_at_decision) "
                "VALUES (now(), 'SPX', DATE '2026-12-03', 7000)")
    ids = [r[0] for r in con.execute("SELECT id FROM bias_decisions ORDER BY id").fetchall()]
    assert len(ids) == 2 and len(set(ids)) == 2
    assert _count(db, "outcomes") == 0


def test_prune_large_indexed_table(tmp_path):
    """The 2026-12-03 failure shape: thousands of indexed rows, wiped at once."""
    d = Database(tmp_path / "big.duckdb")
    con = d.connect()
    con.execute("INSERT INTO strike_profiles (symbol) VALUES ('ZZZ')")
    con.execute("INSERT INTO bias_decisions (ts, symbol, expiration, spot_at_decision) "
                "SELECT TIMESTAMP '2026-11-01' + INTERVAL (i) SECOND, 'SPX', DATE '2026-11-01', 7000 "
                "FROM range(20000) t(i)")
    out = d.prune("legacy", None, dry=False)
    assert out["tables"]["bias_decisions"] == 20000 and _count(d, "bias_decisions") == 0
    assert _count(d, "strike_profiles") >= 1            # other tables untouched


def test_prune_marks_for_compaction_and_next_start_shrinks(tmp_path):
    p = tmp_path / "c.duckdb"
    d = Database(p)
    con = d.connect()
    con.execute("INSERT INTO bias_decisions (ts, symbol, expiration, spot_at_decision) "
                "SELECT TIMESTAMP '2026-11-01' + INTERVAL (i) SECOND, 'SPX', DATE '2026-11-01', 7000 "
                "FROM range(200000) t(i)")
    con.execute("INSERT INTO strike_profiles (symbol) VALUES ('ZZZ') ON CONFLICT DO NOTHING")
    con.execute("CHECKPOINT")
    out = d.prune("legacy", None, dry=False)
    assert out.get("compact_on_restart") and d.compact_marker.exists()
    big = p.stat().st_size
    d.close()
    d2 = Database(p)
    con2 = d2.connect()                                    # compacts, then opens
    assert not d2.compact_marker.exists()
    assert p.stat().st_size < big
    assert con2.execute("SELECT count(*) FROM bias_decisions").fetchone()[0] == 0
    assert con2.execute("SELECT count(*) FROM strike_profiles WHERE symbol='ZZZ'").fetchone()[0] == 1
    con2.execute("INSERT INTO bias_decisions (ts, symbol, expiration, spot_at_decision) "
                 "VALUES (now(), 'SPX', DATE '2026-12-03', 7000)")     # sequence still works


def test_dry_run_never_marks(db):
    db.prune("legacy", None, dry=True)
    assert not db.compact_marker.exists()
