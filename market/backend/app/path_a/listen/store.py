"""Persistence for the listeners: pa_sources and pa_listen_items (migration 0057).

``client`` is ``app.supabase_admin`` or a fake with the same helpers. Never
raises: a failed call logs and returns the default (None / False / [])."""
from __future__ import annotations

import logging
import math
from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional

from app.path_a.listen.models import FlowItem, SourceRow, item_row

log = logging.getLogger("edgelane.path_a.listen.store")

SOURCES = "pa_sources"
ITEMS = "pa_listen_items"
X_USAGE = "pa_x_usage"
MAX_LIST = 500


def _eq(v: Any) -> str:
    return f"eq.{v}"


def _parse_ts(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if not isinstance(v, str) or not v.strip():
        return None
    try:
        d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def source_from_row(r: dict) -> Optional[SourceRow]:
    try:
        return SourceRow(ticker=str(r["ticker"]).upper(), platform=str(r["platform"]),
                         handle=str(r["handle"]), origin=r.get("origin") or "auto",
                         weight=float(r.get("weight") if r.get("weight") is not None else 1.0),
                         enabled=bool(r.get("enabled", True)), label=r.get("label"),
                         note=r.get("note"), id=r.get("id"),
                         built_at=_parse_ts(r.get("built_at")))
    except (KeyError, TypeError, ValueError):
        return None


class ListenStore:
    def __init__(self, client: Any):
        self._c = client

    async def _guard(self, what: str, make, default):
        try:
            return await make()
        except Exception as exc:                                  # noqa: BLE001
            log.error("[path_a.listen] store %s failed: %s", what, type(exc).__name__)
            return default

    # ------------------------------------------------------------- sources --

    async def sources(self, *, enabled_only: bool = False,
                      ticker: Optional[str] = None) -> Optional[list[SourceRow]]:
        """All source rows (None = read failed — callers keep their last good set)."""
        filters: dict = {}
        if enabled_only:
            filters["enabled"] = "eq.true"
        if ticker:
            filters["ticker"] = _eq(ticker.upper())
        rows = await self._guard("sources", lambda: self._c.select_many(
            SOURCES, filters=filters or None, order="ticker.asc", limit=5000), None)
        if rows is None:
            return None
        return [s for s in (source_from_row(r) for r in rows if isinstance(r, dict)) if s]

    async def upsert_auto_sources(self, rows: Iterable[dict]) -> int:
        """Insert auto rows the source map found. Never overwrites an existing row
        (a manual row, or an auto row the owner disabled, stays as it is)."""
        n = 0
        for r in rows:
            row = {**r, "origin": "auto"}
            ok = await self._guard("upsert_auto_sources", lambda: self._c.insert_row_ignore_duplicates(
                SOURCES, row, "ticker,platform,handle"), False)
            n += 1 if ok else 0
        return n

    async def upsert_manual_source(self, row: dict) -> bool:
        """A hand-added row (phase 2 UI / admin API). Manual wins: overwrites."""
        return bool(await self._guard("upsert_manual_source", lambda: self._c.upsert_row(
            SOURCES, {**row, "origin": "manual"}, "ticker,platform,handle"), False))

    async def set_source_enabled(self, ticker: str, platform: str, handle: str,
                                 enabled: bool) -> bool:
        return bool(await self._guard("set_source_enabled", lambda: self._c.update_rows(
            SOURCES, {"ticker": _eq(ticker.upper()), "platform": _eq(platform),
                      "handle": _eq(handle)}, {"enabled": bool(enabled)}), False))

    async def set_source_check(self, ticker: str, platform: str, handle: str, *,
                               note: str, enabled: Optional[bool] = None) -> bool:
        """Record an X handle check on the row: its note (with the check mark) and,
        for a rejected handle, enabled=false."""
        values: dict = {"note": note}
        if enabled is not None:
            values["enabled"] = bool(enabled)
        return bool(await self._guard("set_source_check", lambda: self._c.update_rows(
            SOURCES, {"ticker": _eq(ticker.upper()), "platform": _eq(platform),
                      "handle": _eq(handle)}, values), False))

    async def listen_spend_since(self, ts: datetime) -> Optional[float]:
        """Sum of pa_llm_calls.cost_usd for stages ``listen_%`` since ``ts`` (seeds the
        listen cost cap after a restart; RPC in 0057). None = read failed."""
        res = await self._guard("listen_spend_since", lambda: self._c._rpc(
            "pa_llm_spend_since_stage", {"p_since": ts.isoformat(),
                                         "p_stage_like": "listen\\_%"}), None)
        if isinstance(res, list):
            res = res[0] if res else 0
            if isinstance(res, dict):
                res = next(iter(res.values()), 0)
        try:
            out = float(res) if res is not None else None
        except (TypeError, ValueError):
            return None
        return out if out is not None and math.isfinite(out) else None

    async def mark_source_built(self, ticker: str, built_at_iso: str) -> bool:
        return bool(await self._guard("mark_source_built", lambda: self._c.update_rows(
            SOURCES, {"ticker": _eq(ticker.upper()), "origin": "eq.auto"},
            {"built_at": built_at_iso}), False))

    # ------------------------------------------------------------- X usage --

    async def x_usage(self, day: date) -> Optional[dict]:
        """Today's billed X units ({posts, lookups}; zeros when no row yet).
        None = read failed (the X stream stays held)."""
        rows = await self._guard("x_usage", lambda: self._c.select_many(
            X_USAGE, filters={"day": _eq(day.isoformat())}, limit=1), None)
        if rows is None:
            return None
        r = rows[0] if rows and isinstance(rows[0], dict) else {}
        return {"posts": int(r.get("posts") or 0), "lookups": int(r.get("lookups") or 0)}

    async def save_x_usage(self, day: date, posts: int, lookups: int) -> bool:
        return bool(await self._guard("save_x_usage", lambda: self._c.upsert_row(
            X_USAGE, {"day": day.isoformat(), "posts": int(posts), "lookups": int(lookups),
                      "updated_at": datetime.now(timezone.utc).isoformat()}, "day"), False))

    # --------------------------------------------------------------- items --

    async def save_item(self, f: FlowItem) -> bool:
        """Insert or update the item's row (id is the key)."""
        return bool(await self._guard("save_item", lambda: self._c.upsert_row(
            ITEMS, item_row(f), "id"), False))

    async def has_item(self, item_id: str) -> bool:
        """True when a pa_listen_items row with this id exists. Failure → False."""
        rows = await self._guard("has_item", lambda: self._c.select_many(
            ITEMS, select="id", filters={"id": _eq(item_id)}, limit=1), None)
        return bool(rows)

    async def items(self, *, ticker: Optional[str] = None, day: Optional[date] = None,
                    since_day: Optional[date] = None,
                    limit: int = 200) -> Optional[list[dict]]:
        filters: dict = {}
        if ticker:
            filters["ticker"] = _eq(ticker.upper())
        if day:
            filters["day"] = _eq(day.isoformat())
        elif since_day:
            filters["day"] = f"gte.{since_day.isoformat()}"
        return await self._guard("items", lambda: self._c.select_many(
            ITEMS, filters=filters or None, order="heard_at.desc",
            limit=max(1, min(int(limit), MAX_LIST * 10))), None)
