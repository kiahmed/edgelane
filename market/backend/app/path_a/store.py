"""Path A persistence — the ``pa_*`` tables ONLY (spec §12.2, C2, C7).

Every method writes or reads one named ``pa_*`` table through an injected
PostgREST-style client. In production the client is the ``app.supabase_admin``
module itself (service_role; its helpers already have the right signatures); tests
inject an in-memory fake. Every table name is a literal at its call site so the
isolation guard (tests/path_a/test_isolation.py) can see that nothing here can
reach a Path B table.

Contract (shared with loop / paper / grade): methods never raise. Writes return
``True`` (persisted) / ``False`` (not persisted); reads return ``None`` when the
answer is unknown (Supabase down or unconfigured), except where noted.
Datetimes / dates / enums / dataclasses in rows are converted to JSON-safe values.

Webhook secrets are NOT stored here (brief rule 4): ``pa_webhook_sources`` holds
only a source's name, on/off switch, credibility and rate limit; the HMAC secret
comes from the gitignored backend config through an injected mapping.
"""
from __future__ import annotations

import dataclasses
import logging
import math
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Optional, Protocol

log = logging.getLogger("edgelane.path_a.store")

#: Rolling retention for every pa_* history table (spec §12.2, like Path B).
RETENTION_DAYS = 90
MAX_LIST = 1000


class PostgrestClient(Protocol):
    """The subset of ``app.supabase_admin`` that Path A uses."""

    async def select_many(self, table: str, select: str = "*", filters: Optional[dict] = None,
                          order: Optional[str] = None, limit: Optional[int] = None,
                          offset: Optional[int] = None) -> Optional[list]: ...

    async def insert_row(self, table: str, row: dict) -> bool: ...

    async def insert_row_report_created(self, table: str, row: dict,
                                        on_conflict: str) -> Optional[bool]: ...

    async def upsert_row(self, table: str, row: Any, on_conflict: str) -> bool: ...

    async def update_rows(self, table: str, filters: dict, values: dict) -> bool: ...

    async def _rpc(self, fn: str, payload: dict) -> Optional[Any]: ...


def jsonable(v: Any) -> Any:
    """Rows → JSON-safe values (ISO datetimes/dates, enum values, NaN → None)."""
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, Enum):
        return v.value
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return jsonable(dataclasses.asdict(v))
    if isinstance(v, dict):
        return {str(k): jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [jsonable(x) for x in v]
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


#: Columns of each pa_* table (must match supabase/migrations/0055_path_a.sql). A row
#: key that isn't a column is moved under ``detail`` (jsonb) instead of failing the
#: whole PostgREST write ("column not found") — callers may add fields freely.
COLUMNS: dict[str, frozenset[str]] = {
    "pa_events": frozenset(
        "id source event_id received_at published_at headline url summary sentiment tickers "
        "companies matched_tickers match_kinds credibility status dispatch origin raw "
        "evaluated_at detail".split()),
    "pa_signals": frozenset(
        "id ticker ts state direction conviction size horizon_min reasons sources shadow "
        "rule_version detail".split()),
    "pa_runs": frozenset(
        "id ticker stage started_at finished_at status output detail".split()),
    "pa_llm_calls": frozenset(
        "id ts ticker stage priority prompt_version backend model tokens searches cost_usd "
        "latency_s error detail".split()),
    "pa_mover_maps": frozenset("ticker entries built_at user_edits detail".split()),
    "pa_paper_accounts": frozenset(
        "account_key starting_cash cash realised_pnl open_trades updated_at detail".split()),
    "pa_paper_trades": frozenset(
        "trade_id account_key ticker status play_type legs contracts entry_premium entry_mid "
        "opened_at closed_at exit_reason fills realised_pct realised_usd max_gain_pct "
        "captured_ratio event_type decision tca premium_path shadow trading_day exit_state "
        "session_close max_available_pct detail".split()),
    "pa_grades": frozenset(
        "subject_kind subject_id ticker horizon graded_at direction_right move_pct "
        "predicted_move_pct size_ratio mfe_pct mae_pct time_to_move_min realised_pct "
        "captured_ratio slippage_vs_mid detail".split()),
}


def shape(table: str, row: dict) -> dict:
    """JSON-safe row with only ``table``'s columns; extra keys go under ``detail``."""
    cols = COLUMNS[table]
    out: dict = {}
    extra: dict = {}
    for k, v in (row or {}).items():
        (out if k in cols else extra)[k] = v
    if extra:
        d = out.get("detail")
        out["detail"] = {**(d if isinstance(d, dict) else
                            ({} if d is None else {"detail": d})), **extra}
    return jsonable(out)


def _uniform(rows: list[dict]) -> list[dict]:
    """PostgREST bulk writes need every object to carry the same keys."""
    keys = sorted({k for r in rows for k in r})
    return [{k: r.get(k) for k in keys} for r in rows]


def _iso(ts: datetime) -> str:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).isoformat()


def _eq(v: Any) -> str:
    return f"eq.{v}"


class PathAStore:
    """Persistence for Path A. ``client`` = ``app.supabase_admin`` or a fake."""

    def __init__(self, client: PostgrestClient):
        self._c = client

    async def _guard(self, what: str, make, default):
        try:
            return await make()
        except Exception as exc:                       # never raise (contract)
            log.error("[path_a] store %s failed: %s", what, type(exc).__name__)
            return default

    # ---------------------------------------------------------------- events --

    async def insert_event(self, row: dict) -> Optional[bool]:
        """Insert-if-new on (source, event_id). True = created, False = already
        there (duplicate), None = unknown (store down)."""
        return await self._guard("insert_event", lambda: self._c.insert_row_report_created(
            "pa_events", shape("pa_events", row), "source,event_id"), None)

    async def update_event(self, source: str, event_id: str, values: dict) -> bool:
        return bool(await self._guard("update_event", lambda: self._c.update_rows(
            "pa_events", {"source": _eq(source), "event_id": _eq(event_id)},
            jsonable(values)), False))

    async def pending_events(self, since: datetime) -> Optional[list[dict]]:
        """Matched events received off-hours (status 'deferred') since ``since``,
        oldest first — the loop's 04:00 replay."""
        return await self._guard("pending_events", lambda: self._c.select_many(
            "pa_events", filters={"status": "eq.deferred", "received_at": f"gte.{_iso(since)}"},
            order="received_at.asc", limit=MAX_LIST), None)

    async def mark_event_evaluated(self, source: str, event_id: str) -> bool:
        return await self.update_event(source, event_id, {
            "status": "evaluated", "evaluated_at": datetime.now(timezone.utc)})

    async def recent_events(self, limit: int = 100) -> Optional[list[dict]]:
        return await self._guard("recent_events", lambda: self._c.select_many(
            "pa_events", order="received_at.desc", limit=max(1, min(int(limit), MAX_LIST))),
            None)

    async def list_webhook_sources(self) -> Optional[list[dict]]:
        """Source switches/settings (no secrets): name, enabled, credibility, rate_per_min."""
        return await self._guard("list_webhook_sources", lambda: self._c.select_many(
            "pa_webhook_sources", select="name,enabled,credibility,rate_per_min"), None)

    # ------------------------------------------------------- signals / runs --

    async def save_signal(self, row: dict) -> bool:
        return bool(await self._guard("save_signal", lambda: self._c.insert_row(
            "pa_signals", shape("pa_signals", row)), False))

    async def recent_signals(self, limit: int = 100, ticker: Optional[str] = None,
                             since: Optional[datetime] = None) -> Optional[list[dict]]:
        filters: dict = {}
        if ticker:
            filters["ticker"] = _eq(str(ticker).upper())
        if since is not None:
            filters["ts"] = f"gte.{_iso(since)}"
        return await self._guard("recent_signals", lambda: self._c.select_many(
            "pa_signals", filters=filters, order="ts.desc",
            limit=max(1, min(int(limit), MAX_LIST))), None)

    async def save_run(self, row: dict) -> bool:
        return bool(await self._guard("save_run", lambda: self._c.insert_row(
            "pa_runs", shape("pa_runs", row)), False))

    # ------------------------------------------------------------ llm ledger --

    async def save_llm_call(self, row: dict) -> bool:
        return bool(await self._guard("save_llm_call", lambda: self._c.insert_row(
            "pa_llm_calls", shape("pa_llm_calls", row)), False))

    async def llm_spend_since(self, ts: datetime) -> Optional[float]:
        """Sum of ``pa_llm_calls.cost_usd`` since ``ts`` for every stage except the
        listeners' ``listen_%`` (they have their own cap) — seeds A1's cost cap after a
        restart, §11. One SECURITY DEFINER RPC (0057), so no row paging. Fail closed:
        a missing RPC / failed read → None (research stays refused)."""
        res = await self._guard("llm_spend_since", lambda: self._c._rpc(
            "pa_llm_spend_since_excluding",
            {"p_since": _iso(ts), "p_stage_like": "listen\\_%"}), None)
        if isinstance(res, list):                     # PostgREST may wrap a scalar
            res = res[0] if res else 0
            if isinstance(res, dict):
                res = next(iter(res.values()), 0)
        try:
            out = float(res) if res is not None else None
        except (TypeError, ValueError):
            return None
        return out if out is not None and math.isfinite(out) else None

    # ------------------------------------------------------------ movers map --

    async def upsert_mover_map(self, row: dict) -> bool:
        """row: ticker, entries (jsonb list), built_at, user_edits (jsonb)."""
        return bool(await self._guard("upsert_mover_map", lambda: self._c.upsert_row(
            "pa_mover_maps", shape("pa_mover_maps", row), "ticker"), False))

    async def load_mover_maps(self) -> Optional[list[dict]]:
        return await self._guard("load_mover_maps", lambda: self._c.select_many(
            "pa_mover_maps", order="ticker.asc"), None)

    # ----------------------------------------------------------------- paper --

    async def upsert_paper_account(self, row: dict) -> bool:
        return bool(await self._guard("upsert_paper_account", lambda: self._c.upsert_row(
            "pa_paper_accounts", shape("pa_paper_accounts", row), "account_key"), False))

    async def load_paper_account(self, account_key: str) -> Optional[dict]:
        rows = await self._guard("load_paper_account", lambda: self._c.select_many(
            "pa_paper_accounts", filters={"account_key": _eq(account_key)}, limit=1), None)
        return rows[0] if rows else None

    async def upsert_paper_trade(self, row: dict) -> bool:
        return bool(await self._guard("upsert_paper_trade", lambda: self._c.upsert_row(
            "pa_paper_trades", shape("pa_paper_trades", row), "trade_id"), False))

    async def load_open_paper_trades(self, account_key: str) -> list[dict]:
        """Open trades of one account ([] when none or unknown — agreed with paper)."""
        return list(await self.open_paper_trades(account_key) or [])

    async def open_paper_trades(self, account_key: str) -> Optional[list[dict]]:
        """Open trades of one account; None when the read failed (so a caller that
        replaces its in-memory set can tell "none open" from "unknown")."""
        rows = await self._guard("load_open_paper_trades", lambda: self._c.select_many(
            "pa_paper_trades", filters={"account_key": _eq(account_key), "status": "eq.open"},
            order="opened_at.asc", limit=MAX_LIST), None)
        return None if rows is None else list(rows)

    async def paper_trades_of(self, account_key: str) -> Optional[list[dict]]:
        """Every trade of one account (the newest ``MAX_LIST``), results only — for a
        partition's totals. None when the read failed."""
        rows = await self._guard("paper_trades_of", lambda: self._c.select_many(
            "pa_paper_trades",
            "trade_id,ticker,status,realised_usd,realised_pct,trading_day,"
            "entry_premium,contracts,detail",
            filters={"account_key": _eq(account_key)},
            order="opened_at.desc", limit=MAX_LIST), None)
        return None if rows is None else list(rows)

    async def paper_trades_of_day(self, account_key: str, day: date) -> Optional[list[dict]]:
        """Every trade of one account booked on ``day`` (open and closed) — the
        listeners' trade limits count from this. None when the read failed."""
        rows = await self._guard("paper_trades_of_day", lambda: self._c.select_many(
            "pa_paper_trades", "trade_id,ticker,status,detail",
            filters={"account_key": _eq(account_key), "trading_day": f"eq.{day.isoformat()}"},
            order="opened_at.asc", limit=MAX_LIST), None)
        return None if rows is None else list(rows)

    # ---------------------------------------------------------------- grades --

    async def insert_grades(self, rows: list[dict]) -> bool:
        """Upsert on (subject_kind, subject_id, horizon) — a re-grade replaces."""
        if not rows:
            return True
        return bool(await self._guard("insert_grades", lambda: self._c.upsert_row(
            "pa_grades", _uniform([shape("pa_grades", r) for r in rows]), "subject_kind,subject_id,horizon"), False))

    # ------------------------------------------------------------- retention --

    async def roll_off(self, keep_days: int = RETENTION_DAYS) -> Optional[int]:
        """Delete pa_* history older than ``keep_days`` (0055 ``pa_roll_off``)."""
        res = await self._guard("roll_off", lambda: self._c._rpc(
            "pa_roll_off", {"keep_days": max(7, int(keep_days))}), None)
        try:
            return int(res) if res is not None else None
        except (TypeError, ValueError):
            return None
