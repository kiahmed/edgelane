"""Server-side Supabase access via the service_role key (bypasses RLS).

ONLY the backend uses the service_role key — it must never reach the browser.
Used to read a user's plan (profiles) and their own broker credentials
(broker_configs) for the per-user order path.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

import httpx

from .config import get_settings

log = logging.getLogger("edgelane.market.supabase")


def _rest(settings):
    base = settings.supabase_url.rstrip("/") + "/rest/v1"
    headers = {
        "apikey": settings.supabase_service_key,
        "Authorization": f"Bearer {settings.supabase_service_key}",
    }
    return base, headers


def _why(r: Any) -> str:
    """Why the database refused, for a log: its code, message and hint. Never `details`:
    on a refused write that repeats the row itself (a contact ticket's name, email, text)."""
    try:
        err = r.json()
    except Exception:
        err = None
    if not isinstance(err, dict):
        return r.text[:200]                     # a proxy's page, not the database
    return " ".join(str(err[k]) for k in ("code", "message", "msg", "error_description", "error", "hint")
                    if err.get(k))[:200] or "no reason given"


async def _rpc(fn: str, payload: dict) -> Optional[list]:
    """Call a Postgres function via PostgREST RPC using the service_role key."""
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.debug("[supabase] URL/service key not configured; skipping rpc %s", fn)
        return None
    base, headers = _rest(settings)
    headers = {**headers, "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{base}/rpc/{fn}", headers=headers, json=payload)
            if r.status_code != 200:
                log.error("[supabase] rpc %s failed (%s): %s", fn, r.status_code, _why(r))
                return None
            return r.json()
    except Exception as exc:
        log.error("[supabase] rpc %s error: %s", fn, exc)
        return None


async def _select_one(table: str, key: str, value: str, select: str) -> Optional[dict]:
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.debug("[supabase] URL/service key not configured; skipping %s read", table)
        return None
    base, headers = _rest(settings)
    params = {key: f"eq.{value}", "select": select, "limit": "1"}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{base}/{table}", headers=headers, params=params)
            if r.status_code != 200:
                log.error("[supabase] %s read failed (%s): %s", table, r.status_code, _why(r))
                return None
            rows = r.json()
            return rows[0] if rows else None
    except Exception as exc:
        log.error("[supabase] %s read error (%s=%s): %s", table, key, value, exc)
        return None


async def get_profile_plan(user_id: str) -> Optional[str]:
    """Read a user's current plan from public.profiles (authoritative)."""
    row = await _select_one("profiles", "id", user_id, "plan")
    return row.get("plan") if row else None


async def get_user_email(user_id: str) -> Optional[str]:
    """Authoritative email for a user via the GoTrue admin API (auth.users is
    not exposed through PostgREST). Service-role only. Returns None on any
    failure / missing config so callers degrade to 'not emailed'."""
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        return None
    url = settings.supabase_url.rstrip("/") + f"/auth/v1/admin/users/{user_id}"
    headers = {
        "apikey": settings.supabase_service_key,
        "Authorization": f"Bearer {settings.supabase_service_key}",
    }
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(url, headers=headers)
            if r.status_code != 200:
                log.error("[supabase] admin user read failed (%s): %s",
                          r.status_code, _why(r))
                return None
            email = (r.json() or {}).get("email")
            return email or None
    except Exception as exc:
        log.error("[supabase] admin user read error for %s: %s", user_id, exc)
        return None


async def get_user_tools(user_id: str) -> list[str]:
    """Tool keys this user is entitled to (public.profiles.tools_enabled),
    authoritative server-side read. Returns [] if none / not found."""
    row = await _select_one("profiles", "id", user_id, "tools_enabled")
    tools = (row or {}).get("tools_enabled") or []
    return list(tools) if isinstance(tools, list) else []


async def get_users_with_tool(tool: str) -> list[str]:
    """Every profile id currently entitled to `tool` (tools_enabled contains
    it), read live from Supabase — the database is the source of truth for
    "who can use this," not a separately-maintained allowlist. Used by the
    Reflex webhook's fan-out: granting or revoking a user's
    news-reactor entitlement takes effect on the very next signal, no
    backend restart needed, and no TORQUE_OPERATOR_UIDS entry to remember to
    add. Returns [] if Supabase isn't configured or the query fails — the
    caller drops the signal rather than guessing who's entitled."""
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.debug("[supabase] URL/service key not configured; skipping tools-by-tool query")
        return []
    base, headers = _rest(settings)
    # PostgREST "contains" filter on a text[] column: tools_enabled=cs.{tool}
    params = {"tools_enabled": f"cs.{{{tool}}}", "select": "id"}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{base}/profiles", headers=headers, params=params)
            if r.status_code != 200:
                log.error("[supabase] profiles-by-tool query failed (%s): %s",
                          r.status_code, _why(r))
                return []
            rows = r.json()
            return [str(row["id"]) for row in rows if row.get("id")]
    except Exception as exc:
        log.error("[supabase] profiles-by-tool query error (tool=%s): %s", tool, exc)
        return []


async def grant_user_tools(user_id: str, tools: list[str]) -> bool:
    """Idempotently union `tools` into a user's profiles.tools_enabled, written
    via the service_role key (bypasses RLS). Used to seed the server operator(s)
    at startup from config — never grants from the browser. No-op (returns True)
    when the user already has every tool, or when Supabase isn't configured."""
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.debug("[supabase] URL/service key not configured; skipping tool grant")
        return False
    current = set(await get_user_tools(user_id))
    merged = sorted(current | set(tools))
    if merged == sorted(current):
        return True  # already entitled — nothing to write
    base, headers = _rest(settings)
    headers = {**headers, "Content-Type": "application/json", "Prefer": "return=minimal"}
    params = {"id": f"eq.{user_id}"}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.patch(f"{base}/profiles", headers=headers, params=params,
                              json={"tools_enabled": merged})
            if r.status_code >= 300:
                log.error("[supabase] grant tools failed (%s): %s", r.status_code, _why(r))
                return False
            return True
    except Exception as exc:
        log.error("[supabase] grant tools error (uid=%s): %s", user_id, exc)
        return False


async def insert_row(table: str, row: dict) -> bool:
    """Insert one row via PostgREST using the service_role key (bypasses RLS)."""
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.warning("[supabase] URL/service key not configured; cannot insert into %s", table)
        return False
    base, headers = _rest(settings)
    headers = {**headers, "Content-Type": "application/json", "Prefer": "return=minimal"}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{base}/{table}", headers=headers, json=row)
            if r.status_code >= 300:
                log.error("[supabase] insert %s failed (%s): %s", table, r.status_code, _why(r))
                return False
            return True
    except Exception as exc:
        log.error("[supabase] insert %s error: %s", table, exc)
        return False


async def insert_row_ignore_duplicates(table: str, row: dict, on_conflict: str) -> bool:
    """Insert one row, treating a conflict on ``on_conflict`` as success (the row
    is already there). For idempotent writers — e.g. a re-fired Matrix event whose
    ledger row already exists. service_role; best-effort, never raises."""
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.warning("[supabase] URL/service key not configured; cannot insert into %s", table)
        return False
    base, headers = _rest(settings)
    headers = {**headers, "Content-Type": "application/json",
               "Prefer": "resolution=ignore-duplicates,return=minimal"}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{base}/{table}", headers=headers, json=row,
                             params={"on_conflict": on_conflict})
            if r.status_code >= 300:
                log.error("[supabase] insert %s failed (%s): %s", table, r.status_code, _why(r))
                return False
            return True
    except Exception as exc:
        log.error("[supabase] insert %s error: %s", table, exc)
        return False


async def insert_row_report_created(table: str, row: dict, on_conflict: str) -> bool | None:
    """Insert one row, ignoring a conflict on ``on_conflict``, and REPORT whether
    a NEW row was created. Simmer's exactly-once publish depends on this: publish
    only when the ledger insert actually created the row (a re-seen transition
    must not re-publish).

    Returns:
      * ``True``  — a new row was inserted (PostgREST returned it),
      * ``False`` — the id already existed (empty representation),
      * ``None``  — unconfigured or a write error (caller must NOT publish; a
        later sweep re-fires and may create the row then).

    Differs from ``insert_row_ignore_duplicates`` only in asking for
    ``return=representation`` so the ``[row]`` vs ``[]`` distinction is visible.
    service_role; best-effort, never raises."""
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.warning("[supabase] URL/service key not configured; cannot insert into %s", table)
        return None
    base, headers = _rest(settings)
    headers = {**headers, "Content-Type": "application/json",
               "Prefer": "resolution=ignore-duplicates,return=representation"}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{base}/{table}", headers=headers, json=row,
                             params={"on_conflict": on_conflict})
            if r.status_code >= 300:
                log.error("[supabase] insert %s failed (%s): %s", table, r.status_code, _why(r))
                return None
            try:
                body = r.json()
            except ValueError:
                body = None
            # PostgREST returns the inserted row(s) on a create, [] on a
            # duplicate that was ignored.
            return bool(body)
    except Exception as exc:
        log.error("[supabase] insert %s error: %s", table, exc)
        return None


async def upload_object(bucket: str, path: str, content: bytes, content_type: str) -> bool:
    """Upload bytes to a Supabase Storage bucket via the service_role key."""
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.warning("[supabase] URL/service key not configured; cannot upload %s", path.partition("/")[0])
        return False
    url = f"{settings.supabase_url.rstrip('/')}/storage/v1/object/{bucket}/{path}"
    headers = {
        "apikey": settings.supabase_service_key,
        "Authorization": f"Bearer {settings.supabase_service_key}",
        "Content-Type": content_type or "application/octet-stream",
        "x-upsert": "true",
    }
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(url, headers=headers, content=content)
            if r.status_code >= 300:
                log.error("[supabase] upload %s failed (%s): %s", path.partition("/")[0], r.status_code, _why(r))
                return False
            return True
    except Exception as exc:
        log.error("[supabase] upload %s error: %s", path.partition("/")[0], exc)
        return False


# ── Simmer additions (new helpers only — nothing above is modified) ─────────

async def select_many(table: str, select: str = "*",
                      filters: Optional[dict] = None,
                      order: Optional[str] = None,
                      limit: Optional[int] = None,
                      offset: Optional[int] = None) -> Optional[list]:
    """Read many rows via PostgREST with the service_role key (bypasses RLS).

    `filters` values carry their PostgREST operator (e.g. {"active": "eq.true",
    "symbol": "eq.NVDA"}). Returns the row list, or None when Supabase is not
    configured / the read failed — callers must treat None as "unknown", never
    as an empty table (the watcher falls back to config tickers on None).
    """
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.debug("[supabase] URL/service key not configured; skipping %s read", table)
        return None
    base, headers = _rest(settings)
    params: dict = {"select": select}
    for k, v in (filters or {}).items():
        params[k] = v
    if order:
        params["order"] = order
    if limit is not None:
        params["limit"] = str(int(limit))
    if offset is not None:
        params["offset"] = str(int(offset))
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{base}/{table}", headers=headers, params=params)
            if r.status_code != 200:
                log.error("[supabase] %s list failed (%s): %s", table, r.status_code, _why(r))
                return None
            rows = r.json()
            return rows if isinstance(rows, list) else None
    except Exception as exc:
        log.error("[supabase] %s list error: %s", table, exc)
        return None


async def update_rows(table: str, filters: dict, values: dict) -> bool:
    """PATCH rows matching `filters` (PostgREST operator syntax) via the
    service_role key. Refuses to run without at least one filter — an
    unfiltered PATCH would rewrite the whole table."""
    global last_write_error
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.warning("[supabase] URL/service key not configured; cannot update %s", table)
        return False
    if not filters:
        log.error("[supabase] update_rows(%s) refused: empty filter", table)
        return False
    base, headers = _rest(settings)
    headers = {**headers, "Content-Type": "application/json", "Prefer": "return=minimal"}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.patch(f"{base}/{table}", headers=headers, params=filters, json=values)
            if r.status_code >= 300:
                last_write_error = f"update {table} failed ({r.status_code}): {_why(r)}"
                log.error("[supabase] %s", last_write_error)
                return False
            return True
    except Exception as exc:
        last_write_error = f"update {table} error: {type(exc).__name__}: {exc}"
        log.error("[supabase] %s", last_write_error)
        return False


# The last write error of insert_unique / update_rows, for the admin error email.
last_write_error: str = ""


class RowRefused(Exception):
    """The database is up but rejected this one row: retrying it, or stopping, won't help."""


async def insert_unique(table: str, row: dict) -> Optional[bool]:
    """Insert a row that carries a unique key. True = created, False = that key is already
    there (expected on a retry, not an error), None = the database is unavailable (logged).
    Raises RowRefused when only this row is at fault."""
    global last_write_error
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.warning("[supabase] URL/service key not configured; cannot insert into %s", table)
        return None
    base, headers = _rest(settings)
    headers = {**headers, "Content-Type": "application/json", "Prefer": "return=minimal"}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{base}/{table}", headers=headers, json=row)
        if r.status_code < 300:
            return True
        if r.status_code == 409 and "23505" in r.text:      # unique_violation (not an FK error)
            return False
        last_write_error = f"insert {table} failed ({r.status_code}): {_why(r)}"
        if r.status_code in (400, 409, 413, 422):
            log.error("[supabase] %s", last_write_error)
            raise RowRefused(last_write_error)
    except RowRefused:
        raise
    except Exception as exc:
        last_write_error = f"insert {table} error: {type(exc).__name__}: {exc}"
    log.error("[supabase] %s", last_write_error)
    return None


async def delete_rows(table: str, filters: dict) -> bool:
    """DELETE rows matching PostgREST filters (service_role). REFUSES an empty
    filter — an unfiltered DELETE would wipe the table."""
    if not filters:
        log.error("[supabase] delete_rows(%s) called with no filters — refused", table)
        return False
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.warning("[supabase] URL/service key not configured; cannot delete from %s", table)
        return False
    base, headers = _rest(settings)
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.delete(f"{base}/{table}", headers=headers, params=filters)
        if r.status_code in (200, 204):
            return True
        log.error("[supabase] %s delete failed (%s): %s", table, r.status_code, _why(r))
    except Exception as e:
        log.error("[supabase] %s delete error: %s", table, e)
    return False


async def upsert_row(table: str, row: dict, on_conflict: str) -> bool:
    """Insert-or-merge one row via PostgREST upsert (service_role key)."""
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.warning("[supabase] URL/service key not configured; cannot upsert into %s", table)
        return False
    base, headers = _rest(settings)
    headers = {**headers, "Content-Type": "application/json",
               "Prefer": "return=minimal,resolution=merge-duplicates"}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{base}/{table}", headers=headers,
                             params={"on_conflict": on_conflict}, json=row)
            if r.status_code >= 300:
                log.error("[supabase] upsert %s failed (%s): %s", table, r.status_code, _why(r))
                return False
            return True
    except Exception as exc:
        log.error("[supabase] upsert %s error: %s", table, exc)
        return False


# ── Torque Reflex persistence (see docs/torque_spec.md) ─────────────────────

async def claim_reflex_signal(source_event_id: str, row: Optional[dict] = None) -> bool:
    """Atomically claim a source_event_id for POST /webhook/news_signal —
    True the first time (safe to place the order), False if already claimed
    (a replay, or the sender's own retry). `row` carries the rest of the
    signal log (full payload + key fields) so it lands in the SAME insert as
    the claim — the table is the first place a signal is persisted, and a
    second write could be lost. Deliberately NOT built on insert_row: a
    duplicate-key conflict here is the expected, normal idempotency case, not
    an error worth logging loudly."""
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        log.warning("[supabase] URL/service key not configured; cannot claim Reflex signal")
        return False
    base, headers = _rest(settings)
    headers = {**headers, "Content-Type": "application/json", "Prefer": "return=minimal"}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{base}/news_reactor_signals", headers=headers,
                             json={**(row or {}), "source_event_id": str(source_event_id)})
            if r.status_code in (200, 201):
                return True
            if r.status_code == 409:
                return False   # already claimed — expected, not an error
            log.error("[supabase] claim_reflex_signal failed (%s): %s", r.status_code, _why(r))
            return False
    except Exception as exc:
        log.error("[supabase] claim_reflex_signal error: %s", exc)
        return False


async def record_reflex_signal_outcome(source_event_id: str, outcome: str, reason: Optional[str]) -> bool:
    """Stamp what Torque decided (placed / dropped / cancel_processed, and
    why) onto a claimed signal's log row."""
    return await update_rows("news_reactor_signals",
                             {"source_event_id": f"eq.{source_event_id}"},
                             {"outcome": outcome, "reason": reason})


async def get_account_settings(account_key: str) -> Optional[dict]:
    """The torque_account_settings row for one broker account, {} if none,
    None if the read failed."""
    rows = await select_many("torque_account_settings", filters={"account_key": f"eq.{account_key}"})
    if rows is None:
        return None
    return rows[0] if rows else {}


async def upsert_account_settings(row: dict) -> bool:
    return await upsert_row("torque_account_settings", row, on_conflict="account_key")


async def get_recent_reflex_signals(limit: int = 20) -> Optional[list[dict]]:
    """The latest received Reflex signals with Torque's outcome, newest
    first — feeds the Torque page's arrival alert."""
    return await select_many(
        "news_reactor_signals",
        select="source_event_id,received_at,symbol,state,direction,outcome,reason",
        order="received_at.desc", limit=int(limit))


async def insert_torque_order(row: dict) -> bool:
    """Record which order, on which account, resulted from which Reflex
    event — one row per (signal, qualified account). Correlation index for a
    future CANCEL signal to find and act on exactly the right order(s)."""
    return await insert_row("torque_orders", row)


async def get_torque_orders_by_event(source_event_id: str) -> list[dict]:
    """Every (account, order) pair a prior Reflex fanned out to — the
    correlation a CANCEL signal (state="cancel") needs to find and act on
    exactly the right order(s) across every account that received the
    original signal."""
    rows = await select_many("torque_orders", filters={"source_event_id": f"eq.{source_event_id}"})
    return rows or []


async def update_torque_order_status(entry_order_id: str, status: str,
                                     reason: Optional[str] = None) -> bool:
    """Record a signal order's latest state (broker status or the Torque
    action taken on it). A no-op for an order id that isn't a signal order."""
    from datetime import datetime, timezone
    return await update_rows("torque_orders", {"entry_order_id": f"eq.{entry_order_id}"},
                             {"status": status, "status_reason": reason,
                              "status_at": datetime.now(timezone.utc).isoformat()})


async def get_recent_torque_orders(hours: int = 24) -> Optional[list[dict]]:
    """Signal orders placed in the last `hours` — lets the orders panel
    recognise them (Tradier drops the `tag` on OTOCO brackets, so the tag
    alone can't) and keep their status in sync. None = unknown (read failed)."""
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    return await select_many("torque_orders", select="entry_order_id,status",
                             filters={"placed_at": f"gte.{cutoff}"})


async def get_torque_ticker_setup() -> Optional[list[dict]]:
    """Every row of public.torque_tickers_setup (Torque's per-ticker setup), in
    list order. None = unknown (Supabase not configured or the read failed) —
    the caller must keep its last good copy, never treat it as "no tickers"."""
    return await select_many("torque_tickers_setup", order="sort_order.asc,ticker.asc")


async def get_app_config(key: str) -> Optional[str]:
    """One public.app_config value by key (e.g. relativeqs_api_base), or None."""
    rows = await select_many("app_config", select="value", filters={"key": f"eq.{key}"})
    if rows:
        return rows[0].get("value")
    return None


# ── Overnight movers (docs/simmer_path_b_spec.md §C) ──────────────────
async def users_with_overnight_import() -> Optional[list[str]]:
    """user_ids who turned on toggle 1 (import_rq_overnight). None on read error."""
    rows = await select_many("simmer_settings", select="user_id",
                             filters={"import_rq_overnight": "eq.true"})
    return None if rows is None else [r["user_id"] for r in rows if r.get("user_id")]


async def users_with_overnight_analyze_all() -> Optional[list[str]]:
    """user_ids opted in to toggle 2 — "run overnight analysis on my
    overnight-mover watchlist names" (intersection of a user's watchlist and
    today's RQ movers). Default ON: everyone who has a watchlist and has NOT
    explicitly turned it off. Returning the watchlist universe minus explicit
    opt-outs (rather than `overnight_analyze_all eq.true`) makes the default
    correct even for a user with no simmer_settings row yet, and independent of
    when migration 0027 backfills the column. None on read error."""
    wl = await select_many("simmer_watchlist", select="user_id")
    if wl is None:
        return None
    universe = {r["user_id"] for r in wl if r.get("user_id")}
    opted_out_rows = await select_many("simmer_settings", select="user_id",
                                       filters={"overnight_analyze_all": "eq.false"})
    if opted_out_rows is None:
        return None     # fail CLOSED: can't read opt-outs → skip toggle 2 this run,
                        # never write the overlay to a user who may have turned it off
    opted_out = {r["user_id"] for r in opted_out_rows if r.get("user_id")}
    return sorted(universe - opted_out)


def has_rq_overlay(row: dict) -> bool:
    """Does this watchlist row carry the overnight (RQ) overlay? Per ROW, not per symbol:
    a user who opted out of RQ has none. Tagged is not the same as owned — whether the
    overnight engine can actually serve the name is `simmer_overnight.owner_check`."""
    ov = (row or {}).get("overrides")
    return isinstance(ov, dict) and bool(ov.get("overnight"))


async def rq_symbols_active() -> set[str]:
    """Symbols whose ACTIVE watchlist row carries the overnight (RQ) overlay today.
    Used to keep their news/daily research fresh; the sweep does not evaluate them."""
    rows = await select_many("simmer_watchlist", "symbol,overrides,active",
                             {"active": "eq.true"})
    out: set[str] = set()
    for r in rows or []:
        if has_rq_overlay(r):
            sym = str(r.get("symbol") or "").strip().upper()
            if sym:
                out.add(sym)
    return out


async def get_watchlist_row(user_id: str, symbol: str) -> Optional[dict]:
    rows = await select_many("simmer_watchlist", filters={
        "user_id": f"eq.{user_id}", "symbol": f"eq.{str(symbol).upper()}"}, limit=1)
    return rows[0] if rows else None


async def get_simmer_overnight(symbol: str, expiration: str, session_date: str) -> Optional[dict]:
    rows = await select_many("simmer_overnight", filters={
        "symbol": f"eq.{str(symbol).upper()}", "expiration": f"eq.{str(expiration)[:10]}",
        "session_date": f"eq.{str(session_date)[:10]}"}, limit=1)
    return rows[0] if rows else None


async def list_simmer_overnight(session_date: str) -> Optional[list[dict]]:
    return await select_many("simmer_overnight",
                             filters={"session_date": f"eq.{str(session_date)[:10]}"})


async def get_simmer_overnight_by_symbol(symbol: str, session_date: str) -> Optional[dict]:
    """The overnight row for a symbol in today's session, whatever expiry it was
    captured on — so the card's Overnight tab doesn't depend on the readiness
    card's current expiration matching the import's chosen expiry."""
    rows = await select_many("simmer_overnight", filters={
        "symbol": f"eq.{str(symbol).upper()}", "session_date": f"eq.{str(session_date)[:10]}"},
        order="updated_at.desc", limit=1)
    return rows[0] if rows else None


async def upsert_simmer_overnight(row: dict) -> bool:
    return await upsert_row("simmer_overnight", row,
                            on_conflict="symbol,expiration,session_date")


# ── Overnight catalyst analyzer (migration 0028, separate from simmer_overnight) ──
async def upsert_simmer_overnight_analysis(row: dict) -> bool:
    """Merge into the (symbol, session_date) analysis row. PostgREST upsert =
    INSERT-on-conflict, so on conflict only the provided columns update — callers
    pass just what changed (readings / llm / combiner / close / outcome)."""
    return await upsert_row("simmer_overnight_analysis", row,
                            on_conflict="symbol,session_date")


async def get_simmer_overnight_analysis(symbol: str, session_date: str) -> Optional[dict]:
    rows = await select_many("simmer_overnight_analysis", filters={
        "symbol": f"eq.{str(symbol).upper()}", "session_date": f"eq.{str(session_date)[:10]}"},
        limit=1)
    return rows[0] if rows else None


async def list_simmer_overnight_analysis(session_date: str) -> Optional[list[dict]]:
    return await select_many("simmer_overnight_analysis",
                             filters={"session_date": f"eq.{str(session_date)[:10]}"})


async def get_overnight_analysis_history(symbol: str, limit: int = 10) -> Optional[list[dict]]:
    """Prior days' analysis rows for a symbol (most recent first) — the lookback
    for "last time this name gapped". Reference/plot only, not a decision input."""
    return await select_many("simmer_overnight_analysis",
                             filters={"symbol": f"eq.{str(symbol).upper()}"},
                             order="session_date.desc", limit=limit)


async def get_simmer_tickers_setup() -> Optional[list[dict]]:
    """Every row of public.simmer_tickers_setup (Simmer's per-ticker setup), in
    list order. None = unknown (Supabase not configured or the read failed) — the
    caller keeps its last good copy and never treats it as "no tickers"."""
    return await select_many("simmer_tickers_setup", order="sort_order.asc,ticker.asc")


async def get_simmer_engine_settings() -> Optional[list[dict]]:
    """Every row of public.simmer_engine_settings (one per section). None =
    unknown (not configured / read failed) — caller keeps its last good copy."""
    return await select_many("simmer_engine_settings", order="section.asc")


# ── Torque stop guardian (migration 0024) ────────────────────────────────────
async def get_sl_settings(account_key: str) -> Optional[list[dict]]:
    """Saved stop-loss settings for one broker account (all tickers). None =
    unknown (read failed) — the caller must not treat that as "all off"."""
    return await select_many("torque_sl_settings", filters={"account_key": f"eq.{account_key}"})


async def upsert_sl_setting(row: dict) -> bool:
    return await upsert_row("torque_sl_settings", row, on_conflict="account_key,ticker")


async def get_guarded_positions(account_key: str) -> Optional[list[dict]]:
    return await select_many("torque_guarded_positions", filters={"account_key": f"eq.{account_key}"})


async def upsert_guarded_position(row: dict) -> bool:
    return await upsert_row("torque_guarded_positions", row, on_conflict="account_key,unit_key")


async def delete_guarded_position(account_key: str, unit_key: str) -> bool:
    return await delete_rows("torque_guarded_positions",
                             {"account_key": f"eq.{account_key}", "unit_key": f"eq.{unit_key}"})


async def acquire_guardian_lease(name: str, holder: str, ttl_sec: float) -> bool:
    """Take or renew the stop guardian's single-runner lease (migration 0025).
    True only if `holder` now holds `name` — a fresh row, its own row, or an
    expired one. False when someone else holds it, or on any error: fail
    closed, a guardian that can't prove it's the only one doesn't act."""
    return await _acquire_lease("torque_guardian_lease", name, holder, ttl_sec)


# Set when the last lease call found migration 0054 not applied (shown on /status).
SIMMER_LEASE: dict = {"missing": False}


async def acquire_simmer_lease(name: str, holder: str, ttl_sec: float) -> bool:
    """Take or renew Simmer's single-runner lease (migration 0054). One atomic
    call, expiry judged by the database clock (rpc simmer_take_lease). True only
    if `holder` now holds `name`; False otherwise or on any error (fail closed);
    SIMMER_LEASE_MISSING (falsy-handled by callers) when 0054 isn't applied."""
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        return False
    base, headers = _rest(settings)
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(f"{base}/rpc/simmer_take_lease",
                             headers={**headers, "Content-Type": "application/json"},
                             json={"p_name": name, "p_holder": holder, "p_ttl_sec": float(ttl_sec)})
        if r.status_code == 404 or (r.status_code >= 400 and "simmer_take_lease" in r.text):
            if not SIMMER_LEASE["missing"]:
                log.error("[supabase] simmer lease: rpc simmer_take_lease missing — "
                          "apply migration 0054 (make db-push). Simmer is NOT running.")
            SIMMER_LEASE["missing"] = True
            return False
        SIMMER_LEASE["missing"] = False
        return bool(r.status_code < 300 and r.json() is True)
    except Exception as exc:
        log.warning("[supabase] simmer lease %s error: %s", name, exc)
        return False


async def release_simmer_lease(name: str, holder: str) -> bool:
    """Hand Simmer's lease back on a clean shutdown (only our own row)."""
    return await delete_rows("simmer_runner_lease", {"name": f"eq.{name}", "holder": f"eq.{holder}"})


async def _acquire_lease(table: str, name: str, holder: str, ttl_sec: float) -> bool:
    settings = get_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        return False
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    row = {"name": name, "holder": holder, "expires_at": iso(now + timedelta(seconds=ttl_sec))}
    base, headers = _rest(settings)
    headers = {**headers, "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(f"{base}/{table}",
                             headers={**headers, "Prefer": "return=representation,resolution=ignore-duplicates"},
                             params={"on_conflict": "name"}, json=row)
            if r.status_code < 300 and r.json():
                return True
            r = await c.patch(f"{base}/{table}",
                              headers={**headers, "Prefer": "return=representation"},
                              params={"name": f"eq.{name}",
                                      "or": f"(holder.eq.{holder},expires_at.lt.{iso(now)})"},
                              json={"holder": holder, "expires_at": row["expires_at"]})
            return r.status_code < 300 and bool(r.json())
    except Exception as exc:
        log.warning("[supabase] %s %s error: %s", table, name, exc)
        return False


async def get_open_reflex_orders(uid: str) -> Optional[list[dict]]:
    """A user's Reflex orders still on file — the guardian marks
    positions in these contracts as Reflex (always protected)."""
    return await select_many("torque_orders", select="entry_order_id,legs,symbol,status",
                             filters={"uid": f"eq.{uid}"})


async def upsert_torque_watcher(row: dict) -> bool:
    """Checkpoint a watcher's current state (see docs/torque_spec.md 'Multi-user
    order persistence'). Called at state TRANSITIONS, not every price tick —
    the in-memory watcher stays authoritative for a running process; this is
    the recovery path for when that process didn't stay running."""
    return await upsert_row("torque_watchers", row, on_conflict="entry_order_id")


async def get_active_torque_watchers() -> list[dict]:
    """Every not-yet-done watcher, read once at backend startup to resume
    monitoring positions a restart would otherwise have silently dropped."""
    rows = await select_many("torque_watchers", filters={"done": "eq.false"})
    return rows or []


async def purge_stale_torque_records(older_than_hours: int = 24) -> None:
    """Delete claimed Reflex signals, their order-correlation rows, and
    completed watcher rows past the retention window. Hooked into
    poller.py's own open->closed transition — not a standalone scheduler."""
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=older_than_hours)).isoformat()
    await delete_rows("news_reactor_signals", {"received_at": f"lt.{cutoff}"})
    await delete_rows("torque_orders", {"placed_at": f"lt.{cutoff}"})
    await delete_rows("torque_watchers", {"done": "eq.true", "updated_at": f"lt.{cutoff}"})


async def get_broker_config(user_id: str, config_id: Optional[str] = None) -> Optional[dict]:
    """Read a user's broker config with the token DECRYPTED (server-side only).

    The token is encrypted at rest (Vault key → broker_configs.tradier_token_enc;
    the plaintext column is always NULL). We decrypt via the service_role-only
    RPC `get_broker_secret`, never by selecting the raw column.

    config_id=None → the user's active connection (order path). A specific id →
    that connection (the UI "Test" button). Returns
    {id, broker, tradier_token, tradier_account_id, tradier_env} or None.
    """
    rows = await _rpc("get_broker_secret", {"p_user_id": user_id, "p_id": config_id})
    return rows[0] if rows else None
