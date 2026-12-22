"""Path A store (pa_* persistence) against an in-memory PostgREST fake — no network."""
from __future__ import annotations

import ast
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from app.path_a.contracts import EventType
from app.path_a.store import COLUMNS, PathAStore, jsonable, shape

STORE_SRC = Path(__file__).resolve().parents[2] / "app" / "path_a" / "store.py"
MIGRATION = Path(__file__).resolve().parents[4] / "supabase" / "migrations" / "0055_path_a.sql"


class FakePostgrest:
    """Just enough of app.supabase_admin: unique keys honoured on insert/upsert."""

    UNIQUE = {"pa_events": ("source", "event_id"), "pa_paper_accounts": ("account_key",),
              "pa_paper_trades": ("trade_id",), "pa_grades": ("subject_kind", "subject_id",
                                                              "horizon"),
              "pa_mover_maps": ("ticker",)}

    def __init__(self):
        self.tables: dict[str, list[dict]] = {}
        self.calls: list[tuple] = []
        self.down = False
        self.rpc_result = None

    def _rows(self, t):
        return self.tables.setdefault(t, [])

    def _key(self, t, r):
        cols = self.UNIQUE.get(t)
        return tuple(r.get(c) for c in cols) if cols else None

    @staticmethod
    def _match(r, filters):
        for k, v in (filters or {}).items():
            op, _, val = v.partition(".")
            cur = r.get(k)
            if op == "eq" and str(cur) != val:
                return False
            if op == "gte" and not (cur is not None and str(cur) >= val):
                return False
        return True

    async def select_many(self, table, select="*", filters=None, order=None, limit=None,
                          offset=None):
        self.calls.append(("select", table, filters))
        if self.down:
            return None
        rows = [dict(r) for r in self._rows(table) if self._match(r, filters)]
        if order:
            col, _, d = order.split(",")[0].partition(".")
            rows.sort(key=lambda r: str(r.get(col)), reverse=d.startswith("desc"))
        return rows[:limit] if limit else rows

    async def insert_row(self, table, row):
        self.calls.append(("insert", table, row))
        if self.down:
            return False
        self._rows(table).append(dict(row))
        return True

    async def insert_row_report_created(self, table, row, on_conflict):
        self.calls.append(("insert_rc", table, row, on_conflict))
        if self.down:
            return None
        k = self._key(table, row)
        if any(self._key(table, r) == k for r in self._rows(table)):
            return False
        self._rows(table).append(dict(row))
        return True

    async def upsert_row(self, table, row, on_conflict):
        self.calls.append(("upsert", table, row, on_conflict))
        if self.down:
            return False
        for one in (row if isinstance(row, list) else [row]):
            k = self._key(table, one)
            rows = self._rows(table)
            for i, r in enumerate(rows):
                if self._key(table, r) == k:
                    rows[i] = {**r, **one}
                    break
            else:
                rows.append(dict(one))
        return True

    async def update_rows(self, table, filters, values):
        self.calls.append(("update", table, filters, values))
        if self.down:
            return False
        for r in self._rows(table):
            if self._match(r, filters):
                r.update(values)
        return True

    async def _rpc(self, fn, payload):
        self.calls.append(("rpc", fn, payload))
        if self.down:
            return None
        return self.rpc_result


class Boom:
    def __getattr__(self, name):
        async def f(*a, **k):
            raise RuntimeError("boom")
        return f


T0 = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)


async def test_event_insert_if_new_and_update():
    c = FakePostgrest()
    s = PathAStore(c)
    row = {"source": "reflex", "event_id": "e1", "headline": "h", "received_at": T0,
           "status": "deferred"}
    assert await s.insert_event(row) is True
    assert await s.insert_event(row) is False
    assert c.tables["pa_events"][0]["received_at"] == T0.isoformat()
    assert await s.update_event("reflex", "e1", {"status": "dispatched"})
    assert c.tables["pa_events"][0]["status"] == "dispatched"


async def test_pending_events_and_mark_evaluated():
    c = FakePostgrest()
    s = PathAStore(c)
    await s.insert_event({"source": "a", "event_id": "1", "headline": "x",
                          "received_at": T0, "status": "deferred"})
    await s.insert_event({"source": "a", "event_id": "2", "headline": "y",
                          "received_at": T0, "status": "dispatched"})
    rows = await s.pending_events(T0 - timedelta(hours=1))
    assert [r["event_id"] for r in rows] == ["1"]
    assert await s.mark_event_evaluated("a", "1")
    assert await s.pending_events(T0 - timedelta(hours=1)) == []


async def test_unknown_keys_go_to_detail():
    c = FakePostgrest()
    s = PathAStore(c)
    assert await s.save_signal({"ticker": "NVDA", "ts": T0, "state": "go", "direction": "up",
                                "conviction": 70, "extra_thing": EventType.EARNINGS})
    r = c.tables["pa_signals"][0]
    assert "extra_thing" not in r and r["detail"] == {"extra_thing": "earnings"}
    assert shape("pa_runs", {"ticker": "X", "detail": {"a": 1}, "b": 2})["detail"] == {"a": 1,
                                                                                    "b": 2}


async def test_llm_spend_since_variants():
    c = FakePostgrest()
    s = PathAStore(c)
    for res, want in ((3.25, 3.25), ("1.5", 1.5), ([{"pa_llm_spend_since_excluding": 2}], 2.0),
                      ([], 0.0), (None, None), ("x", None)):
        c.rpc_result = res
        assert await s.llm_spend_since(T0) == want
    # A1's cap excludes the listeners' own listen_% spend (review batch 3, C)
    assert c.calls[-1][:2] == ("rpc", "pa_llm_spend_since_excluding")
    assert c.calls[-1][2]["p_stage_like"] == "listen\\_%"


async def test_paper_and_grades_roundtrip():
    c = FakePostgrest()
    s = PathAStore(c)
    assert await s.upsert_paper_account({"account_key": "path_a", "cash": 10000.0,
                                         "updated_at": T0})
    assert (await s.load_paper_account("path_a"))["cash"] == 10000.0
    assert await s.load_paper_account("nope") is None
    trade = {"trade_id": "t1", "account_key": "path_a", "ticker": "NVDA", "status": "open",
             "trading_day": date(2026, 12, 21), "exit_state": {"peak": 1.2},
             "session_close": T0, "max_available_pct": 0.4}
    assert await s.upsert_paper_trade(trade)
    assert (await s.load_open_paper_trades("path_a"))[0]["trading_day"] == "2026-12-21"
    assert await s.upsert_paper_trade({**trade, "status": "closed"})
    assert await s.load_open_paper_trades("path_a") == []
    g = [{"subject_kind": "signal", "subject_id": "1", "horizon": "15m", "mfe_pct": 1.0},
         {"subject_kind": "signal", "subject_id": "1", "horizon": "30m", "ticker": "NVDA"}]
    assert await s.insert_grades(g)
    sent = [x for x in c.calls if x[0] == "upsert" and x[1] == "pa_grades"][0][2]
    assert set(sent[0]) == set(sent[1])                 # uniform keys for a bulk write
    assert await s.insert_grades([]) is True


async def test_never_raises_and_unknown_is_none():
    s = PathAStore(Boom())
    assert await s.insert_event({"source": "a", "event_id": "1"}) is None
    assert await s.save_signal({"ticker": "X"}) is False
    assert await s.recent_signals() is None
    assert await s.load_open_paper_trades("k") == []
    assert await s.llm_spend_since(T0) is None
    down = FakePostgrest()
    down.down = True
    assert await PathAStore(down).pending_events(T0) is None


def test_jsonable():
    assert jsonable({"a": float("nan"), "b": (1, 2), "c": date(2026, 1, 2)}) == {
        "a": None, "b": [1, 2], "c": "2026-01-02"}


def test_every_store_call_names_a_pa_table_literal():
    """Belt and braces next to test_isolation: each client call's table is a pa_* literal."""
    tree = ast.parse(STORE_SRC.read_text())
    seen = 0
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "_c"):
            arg = node.args[0]
            assert isinstance(arg, ast.Constant) and arg.value.startswith("pa_"), ast.dump(arg)
            seen += 1
    assert seen >= 15


def test_columns_match_the_migration():
    """Every store column exists in 0055 (a missing one would fail PostgREST writes)."""
    sql = MIGRATION.read_text()
    for table, cols in COLUMNS.items():
        start = sql.index(f"create table if not exists public.{table} (")
        body = sql[start:sql.index("\n);", start)]
        defined = {ln.split()[0] for ln in body.splitlines()[1:]
                   if ln.strip() and not ln.strip().startswith(("--", "constraint", "primary"))}
        assert cols <= defined, (table, cols - defined)


def test_migration_locks_every_table_down():
    sql = MIGRATION.read_text()
    tables = ["pa_mover_maps", "pa_runs", "pa_signals", "pa_events", "pa_paper_accounts",
              "pa_paper_trades", "pa_grades", "pa_llm_calls", "pa_webhook_sources"]
    lock = sql[sql.index("foreach t in array array["):]
    for t in tables:
        assert f"create table if not exists public.{t} (" in sql
        assert f"'{t}'" in lock
    assert "enable row level security" in lock
    assert "revoke all on table public.%I from public, anon, authenticated" in lock
    assert "create policy" not in sql.lower()
    assert "secret" not in sql.split("create table if not exists public.pa_webhook_sources")[1] \
        .split(");")[0]
    for fn in ("pa_llm_spend_since(timestamptz)", "pa_roll_off(int)"):
        assert f"revoke all on function public.{fn} from public, anon, authenticated" in sql
        assert f"grant execute on function public.{fn} to service_role" in sql
    assert "greatest(coalesce(keep_days, 90), 7)" in sql    # NULL keep_days → 90, never 7
    assert sql.count("security definer") == 2 and sql.count("set search_path = public") == 2
    code = "\n".join(ln.split("--")[0] for ln in sql.splitlines())
    assert "simmer_" not in code                        # no Path B table in any statement
