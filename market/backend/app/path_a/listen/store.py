"""Persistence for the listeners: pa_sources and pa_listen_items (migration 0057); the
day's closeout summary is a pa_runs row (0055: ticker '*', stage ``listen_closeout``,
``detail.day``); the exclude list is its OWN simmer_engine_settings row (section
``path_a_listen_exclude``, ``{"tickers": [...]}``) — writing it never touches the
path_a_listen row (its ``enabled`` kill switch).

Supabase answers at most 1,000 rows per request: the bulk reads page with
offset / limit ``PAGE`` until a short page comes back.

``client`` is ``app.supabase_admin`` or a fake with the same helpers. Never
raises: a failed call logs and returns the default (None / False / [])."""
from __future__ import annotations

import asyncio
import json
import logging
import math
from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional

from app.path_a.listen.models import DESK, FlowItem, SourceRow, item_row

log = logging.getLogger("edgelane.path_a.listen.store")

SOURCES = "pa_sources"
LLM_CALLS = "pa_llm_calls"
ITEMS = "pa_listen_items"
REPO_SEEN = "pa_repo_seen"         # the repo watch's memory: one row per organisation (0064)
X_USAGE = "pa_x_usage"
COST_DAYS = "pa_cost_days"       # one row per day and model provider, kept for good (0065)
COST_DAYS_MAX_WRITE = 400        # rows written in one go (a first fill is ~2 a day)
PACE_SECTION = "path_a_listen_pace"
COST_PAGE = 1000                 # rows per read of the cost view
COST_MAX_PAGES = 200             # 200 000 model calls in 90 days: far above any real day count
RUNS = "pa_runs"
NAMES = "pa_ticker_state"          # one row per ticker: its name + last state (0063)
CLOSEOUT_STAGE = "listen_closeout"
SETTINGS_TABLE = "simmer_engine_settings"
EXCLUDE_SECTION = "path_a_listen_exclude"
BTC_SECTION = "path_a_listen_btc"   # {"round_the_clock": bool} — the page's Bitcoin switch
MAX_LIST = 500
KEEP_DAYS = 90                    # the listeners' history (owner, 2026-12-23)
PAGE = 1000                      # Supabase's per-response row cap
MAX_PAGES = 50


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


def own_id(v: Any) -> Any:
    """A flow item's id as the app writes it: 32 hex digits (``models.flow_id``). The
    database keeps it as a uuid and hands it back with dashes — the same id, spelled
    another way. Read as it came, a saved item and its copy in memory look like two
    items (the News tab showed every row twice, 2026-12-28), and a step that names
    another item (``repeat_of``, ``headline_id``) never finds it."""
    s = str(v) if isinstance(v, str) else ""
    if len(s) == 36 and s.count("-") == 4:
        return s.replace("-", "").lower()
    return v


class ListenStore:
    def __init__(self, client: Any):
        self._c = client
        self._exclude_lock = asyncio.Lock()     # one read-modify-write of the exclude row
        self._pace_lock = asyncio.Lock()        # … and of the pace row

    async def _paged(self, what: str, table: str, *, filters: dict, order: str,
                     select: str = "*", limit: int = PAGE * MAX_PAGES) -> Optional[list[dict]]:
        """Every matching row, ``PAGE`` at a time until a short page (or ``limit``).
        None = a page failed (never a partial list)."""
        out: list[dict] = []
        offset = 0
        while offset < limit:
            n = min(PAGE, limit - offset)
            rows = await self._guard(what, lambda o=offset, n=n: self._c.select_many(
                table, select=select, filters=filters, order=order, limit=n, offset=o), None)
            if rows is None:
                return None
            out.extend(r for r in rows if isinstance(r, dict))
            if len(rows) < n:
                break
            offset += n
        return out

    async def _items(self, what: str, **kw) -> Optional[list[dict]]:
        """Saved flow items, with their ids as the app writes them (``own_id``)."""
        rows = await self._paged(what, ITEMS, **kw)
        if rows is not None:
            for r in rows:
                if "id" in r:
                    r["id"] = own_id(r["id"])
        return rows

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

    # ------------------------------------------------------- company names --

    async def company_names(self) -> Optional[dict[str, str]]:
        """ticker → the company description saved for it (``pa_ticker_state``, 0063).
        None = read failed."""
        rows = await self._guard("company_names", lambda: self._c.select_many(
            NAMES, select="ticker,description", filters={"description": "not.is.null"},
            order="ticker.asc", limit=5000), None)
        if rows is None:
            return None
        return {str(r["ticker"]).upper(): str(r["description"]) for r in rows
                if isinstance(r, dict) and r.get("ticker") and r.get("description")}

    async def save_company_names(self, names: dict[str, str]) -> bool:
        """Keep tickers' company descriptions, so they are not read from Tradier
        again. One write for the whole batch (PostgREST takes a list of rows); only
        the description column of a ticker's row is touched."""
        rows = [{"ticker": str(t).upper(), "description": str(d)[:200]}
                for t, d in names.items() if t and d]
        if not rows:
            return True
        return bool(await self._guard("save_company_names", lambda: self._c.upsert_row(
            NAMES, rows, "ticker"), False))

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

    async def mark_source_removed(self, ticker: str, platform: str, handle: str,
                                  note: str) -> bool:
        """Remove a row: switched off, its note marked (``models.removed_mark``).
        The row is never deleted, whoever added it: ``upsert_auto_sources`` adds
        whatever has no row, so the row is what keeps the automatic list from
        bringing the source back (a hand-added source it also finds included)."""
        return bool(await self._guard("mark_source_removed", lambda: self._c.update_rows(
            SOURCES, {"ticker": _eq(ticker.upper()), "platform": _eq(platform),
                      "handle": _eq(handle)},
            {"enabled": False, "note": note}), False))

    async def set_source_check(self, ticker: str, platform: str, handle: str, *,
                               note: str, enabled: Optional[bool] = None,
                               was: Optional[tuple[bool, Optional[str]]] = None) -> bool:
        """Record an X handle check on the row: its note (with the check mark) and
        its switch (False for a rejected handle, True for a switched-off one that now
        passes, None = leave it).

        ``was`` = (enabled, note) the row had when it was judged: the write then
        happens only if the row still has both — a row the owner switched while its
        lookup was running is left as the owner left it. True also means "nothing
        to write any more"; False = the write failed."""
        values: dict = {"note": note}
        if enabled is not None:
            values["enabled"] = bool(enabled)
        filters = {"ticker": _eq(ticker.upper()), "platform": _eq(platform),
                   "handle": _eq(handle)}
        if was is not None:
            filters["enabled"] = _eq("true" if was[0] else "false")
            filters["note"] = "is.null" if was[1] is None else _eq(was[1])
        return bool(await self._guard("set_source_check", lambda: self._c.update_rows(
            SOURCES, filters, values), False))

    async def roll_off(self, keep_days: int = KEEP_DAYS) -> Optional[int]:
        """The rolling clean-up of the listeners' history (``pa_roll_off``, 0057): rows
        older than ``keep_days`` leave pa_listen_items, pa_llm_calls, pa_runs,
        pa_signals, pa_events, pa_grades and the *closed* pa_paper_trades. Settings and
        sources are never touched. Never under 7 days. Returns how many rows went
        (None = the call failed).

        Kept for good since 0066 (owner, 2026-12-29: the test trades must stay
        re-analysable): the test ledgers' trades (``listen_test``, ``listen_trial_*``)
        and every item that carries a "test" or "trial" step. The rule lives in the
        database function, so no caller can clean them up by passing other arguments."""
        res = await self._guard("roll_off", lambda: self._c._rpc(
            "pa_roll_off", {"keep_days": max(7, int(keep_days))}), None)
        if isinstance(res, list):
            res = res[0] if res else None
            if isinstance(res, dict):
                res = next(iter(res.values()), None)
        try:
            return int(res) if res is not None else None
        except (TypeError, ValueError):
            return None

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

    async def calls_since(self, ts: datetime, stage: str) -> Optional[int]:
        """How many model calls of ``stage`` (``*`` = anything) were saved since ``ts``;
        a failed call counts too. Up to 1,000. None = read failed."""
        rows = await self._guard("calls_since", lambda: self._c.select_many(
            LLM_CALLS, select="id", filters={"stage": f"like.{stage}",
                                             "ts": f"gte.{ts.isoformat()}"},
            limit=1000), None)
        return len(rows) if isinstance(rows, list) else None

    async def stage_spend_since(self, ts: datetime, stage_like: str) -> Optional[float]:
        """Sum of pa_llm_calls.cost_usd for stages LIKE ``stage_like`` since ``ts``
        (e.g. the grounded source maps' daily budget). None = read failed."""
        res = await self._guard("stage_spend_since", lambda: self._c._rpc(
            "pa_llm_spend_since_stage", {"p_since": ts.isoformat(),
                                         "p_stage_like": stage_like}), None)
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

    async def x_usage_days(self) -> Optional[list[dict]]:
        """Every stored day of X usage ({day, posts, lookups}), oldest first. The table
        is one row per ET day and is kept for good. None = the read failed."""
        out: list[dict] = []
        for page in range(40):                              # 40 000 days: never reached
            rows = await self._guard("x_usage_days", lambda: self._c.select_many(
                X_USAGE, select="day,posts,lookups", order="day.asc",
                limit=COST_PAGE, offset=page * COST_PAGE), None)
            if rows is None:
                return None
            out += [r for r in rows if isinstance(r, dict)]
            if len(rows) < COST_PAGE:
                return out
        return None                                         # still more: not a total we can show

    async def llm_cost_rows(self, since: Optional[datetime],
                            until: Optional[datetime]) -> Optional[list[dict]]:
        """{ts, backend, cost_usd, searches} of every stored model call with
        ``since <= ts < until`` (either end open), oldest first. None = a read failed
        or there were more rows than we page through — never a part of the total."""
        def z(t: datetime) -> str:
            return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        filters: dict = {}
        if since is not None and until is not None:
            filters["and"] = f"(ts.gte.{z(since)},ts.lt.{z(until)})"
        elif since is not None:
            filters["ts"] = f"gte.{z(since)}"
        elif until is not None:
            filters["ts"] = f"lt.{z(until)}"
        out: list[dict] = []
        for page in range(COST_MAX_PAGES):
            rows = await self._guard("llm_cost_rows", lambda: self._c.select_many(
                LLM_CALLS, select="ts,backend,cost_usd,searches", filters=filters,
                order="ts.asc,id.asc", limit=COST_PAGE, offset=page * COST_PAGE), None)
            if rows is None:
                return None
            out += [r for r in rows if isinstance(r, dict)]
            if len(rows) < COST_PAGE:
                return out
        log.error("[path_a.listen] store llm_cost_rows: more than %d rows — total not shown",
                  COST_MAX_PAGES * COST_PAGE)
        return None

    async def cost_days(self) -> Optional[list[dict]]:
        """Every kept daily total ({day, source, usd, calls, searches}), oldest first.
        None = the read failed."""
        out: list[dict] = []
        for page in range(40):
            rows = await self._guard("cost_days", lambda: self._c.select_many(
                COST_DAYS, select="day,source,usd,calls,searches", order="day.asc,source.asc",
                limit=COST_PAGE, offset=page * COST_PAGE), None)
            if rows is None:
                return None
            out += [r for r in rows if isinstance(r, dict)]
            if len(rows) < COST_PAGE:
                return out
        return None

    async def save_cost_days(self, rows: list[dict]) -> bool:
        """Write daily totals (an upsert on day + source). False = at least one was not
        saved, or there were more than we write in one go — the caller tries again."""
        ok = True
        for row in rows[:COST_DAYS_MAX_WRITE]:
            ok = bool(await self._guard("save_cost_days", lambda r=row: self._c.upsert_row(
                COST_DAYS, r, "day,source"), False)) and ok
            if not ok:
                break
        return ok and len(rows) <= COST_DAYS_MAX_WRITE

    # --------------------------------------------------------------- items --

    # ------------------------------------------------------------ repo watch --

    async def repo_seen(self) -> Optional[dict[str, dict]]:
        """What the repo watch has already seen: organisation → {"owner_id", "repos":
        set of names}. None = the read failed (the watch then checks nothing: without
        its memory every repository would look new)."""
        rows = await self._guard("repo_seen", lambda: self._c.select_many(
            REPO_SEEN, select="org,owner_id,repos", limit=1000), None)
        if rows is None:
            return None
        out: dict[str, dict] = {}
        for r in rows:
            if isinstance(r, dict) and isinstance(r.get("org"), str):
                names = r.get("repos")
                out[r["org"]] = {"owner_id": r.get("owner_id"),
                                 "repos": {str(n) for n in names} if isinstance(names, list)
                                 else set()}
        return out

    async def save_repo_seen(self, org: str, owner_id: Optional[int],
                             names: Iterable[str]) -> bool:
        """One row per organisation: every repository name seen so far."""
        return bool(await self._guard("save_repo_seen", lambda: self._c.upsert_row(
            REPO_SEEN, {"org": org, "owner_id": owner_id, "repos": sorted(set(names))},
            "org"), False))

    async def repo_items(self, since_day: date, limit: int = 300) -> Optional[list[dict]]:
        """The repo watch's saved items (market desk, platform github), newest first."""
        return await self._items(
            "repo_items", filters={"ticker": _eq(DESK), "platform": _eq("github"),
                                   "day": f"gte.{since_day.isoformat()}"},
            order="heard_at.desc,id.asc", limit=max(1, min(int(limit), PAGE * MAX_PAGES)))

    async def save_item(self, f: FlowItem) -> bool:
        """Insert or update the item's row (id is the key)."""
        return bool(await self._guard("save_item", lambda: self._c.upsert_row(
            ITEMS, item_row(f), "id"), False))

    async def has_item(self, item_id: str) -> bool:
        """True when a pa_listen_items row with this id exists. Failure → False."""
        return bool(await self.item_known(item_id))

    async def item_known(self, item_id: str) -> Optional[bool]:
        """As ``has_item``, but a failed read is None, not "no"."""
        rows = await self._guard("has_item", lambda: self._c.select_many(
            ITEMS, select="id", filters={"id": _eq(item_id)}, limit=1), None)
        return None if rows is None else bool(rows)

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
        return await self._items("items", filters=filters, order="heard_at.desc,id.asc",
                                 limit=max(1, min(int(limit), PAGE * MAX_PAGES)))

    async def last_heard(self, ticker: str, since_day: date) -> Optional[list[dict]]:
        """(platform, author, heard_at) of a ticker's items since ``since_day``, newest
        first — when each source last delivered (the coverage labels). None = failed."""
        return await self._paged(
            "last_heard", ITEMS, select="platform,author,heard_at",
            filters={"ticker": _eq(ticker.upper()), "day": f"gte.{since_day.isoformat()}"},
            order="heard_at.desc", limit=5 * PAGE)

    async def pending_items(self, since_day: date,
                            limit: int = PAGE * MAX_PAGES) -> Optional[list[dict]]:
        """Items still ``pending`` since ``since_day`` (all pages; the start's stale
        close and the closeout read every one before closing any). None = read failed."""
        return await self._items(
            "pending_items",
            filters={"outcome": "eq.pending", "day": f"gte.{since_day.isoformat()}"},
            order="heard_at.asc,id.asc", limit=max(1, int(limit)))

    # ----------------------------------------------------------- LLM calls --

    async def llm_calls(self, item_id: str, limit: int = 20) -> Optional[list[dict]]:
        """The LLM calls saved for one flow item (prompt + raw response in ``detail``),
        oldest first. None = read failed."""
        return await self._guard("llm_calls", lambda: self._c.select_many(
            LLM_CALLS, select="ts,stage,backend,model,prompt_version,cost_usd,latency_s,"
                              "error,detail",
            filters={"detail->>item_id": _eq(item_id)}, order="ts.asc",
            limit=max(1, min(int(limit), 50))), None)


    # -------------------------------------------------------- the closeout --

    async def close_pending(self, row: dict, reason: str, at: datetime, *,
                            cut_by_close: bool = False) -> bool:
        """A still-``pending`` item → ``unconfirmed`` with a closing decision step. Only
        if it is still pending (a row settled meanwhile is left alone). ``cut_by_close``:
        heard too near the window's end to finish its confirm — the report counts it
        apart from failed confirms."""
        steps = [st for st in (row.get("steps") or []) if isinstance(st, dict)]
        steps.append({"name": "decision", "ok": False, "reason": reason[:300],
                      "at": at.isoformat(),
                      "data": {"tier": None, "session_ended": True,
                               "cut_by_close": bool(cut_by_close)},
                      "cost_usd": 0.0, "latency_s": None})
        return bool(await self._guard("close_pending", lambda: self._c.update_rows(
            ITEMS, {"id": _eq(row.get("id")), "outcome": "eq.pending"},
            {"outcome": "unconfirmed", "steps": steps}), False))

    async def closeout_for(self, day: date) -> Optional[list[dict]]:
        """The day's closeout row(s) ([] = not closed out yet). None = read failed."""
        return await self._guard("closeout_for", lambda: self._c.select_many(
            RUNS, select="id,started_at,output,detail",
            filters={"stage": _eq(CLOSEOUT_STAGE), "detail->>day": _eq(day.isoformat())},
            limit=1), None)

    async def save_closeout(self, day: date, summary: dict, started: datetime,
                            finished: datetime) -> bool:
        return bool(await self._guard("save_closeout", lambda: self._c.insert_row(
            RUNS, {"ticker": "*", "stage": CLOSEOUT_STAGE, "started_at": started.isoformat(),
                   "finished_at": finished.isoformat(), "status": "ok", "output": summary,
                   "detail": {"day": day.isoformat()}}), False))

    async def closeouts(self, since_day: date, limit: int = 90) -> Optional[list[dict]]:
        """The closeout summaries since ``since_day``, newest first. None = read failed."""
        return await self._guard("closeouts", lambda: self._c.select_many(
            RUNS, select="started_at,output,detail",
            filters={"stage": _eq(CLOSEOUT_STAGE),
                     "started_at": f"gte.{since_day.isoformat()}"},
            order="started_at.desc", limit=max(1, min(int(limit), 365))), None)

    # ------------------------------------------------------------ exclude --

    async def exclude_list(self) -> Optional[list[str]]:
        """The ``path_a_listen_exclude`` row's tickers ([] = no row yet). None = the
        read failed or the row is malformed (the caller keeps its last good list)."""
        rows = await self._guard("exclude_read", lambda: self._c.select_many(
            SETTINGS_TABLE, filters={"section": _eq(EXCLUDE_SECTION)}, limit=1), None)
        if rows is None:
            return None
        if not rows:
            return []
        raw = rows[0].get("settings") if isinstance(rows[0], dict) else None
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return None
        if not isinstance(raw, dict) or not isinstance(raw.get("tickers"), list):
            return None
        from app.path_a.listen.settings import _exclude
        return list(_exclude(raw["tickers"], []))

    # --------------------------------------------------------------- pace --

    async def pace_row(self) -> Optional[dict[str, float]]:
        """The ``path_a_listen_pace`` row ({} = no row yet). None = the read failed or
        the row is malformed (the caller keeps its last good values)."""
        from app.path_a.listen.settings import parse_pace
        rows = await self._guard("pace_read", lambda: self._c.select_many(
            SETTINGS_TABLE, filters={"section": _eq(PACE_SECTION)}, limit=1), None)
        if rows is None:
            return None
        if not rows:
            return {}
        return parse_pace(rows[0].get("settings") if isinstance(rows[0], dict) else None)

    async def set_pace(self, setting: str, seconds: Optional[float]) -> Optional[dict[str, float]]:
        """Set one pace (``seconds`` None = remove it: back to the default) in the pace
        row — an upsert on section; the path_a_listen row is never written. → the new
        row; None = not saved (a row that can't be read is never overwritten)."""
        async with self._pace_lock:
            cur = await self.pace_row()
            if cur is None:
                return None
            new = {k: v for k, v in cur.items() if k != setting}
            if seconds is not None:
                new[setting] = float(seconds)
            ok = await self._guard("pace_write", lambda: self._c.upsert_row(
                SETTINGS_TABLE, {"section": PACE_SECTION, "settings": new}, "section"), False)
            return new if ok else None

    # ------------------------------------------------------ Bitcoin's switch --

    async def btc_round_the_clock(self) -> Optional[bool]:
        """Listen to Bitcoin outside market hours too? No row yet = yes (owner,
        2026-12-31). None = the read failed or the row is malformed."""
        rows = await self._guard("btc_read", lambda: self._c.select_many(
            SETTINGS_TABLE, filters={"section": _eq(BTC_SECTION)}, limit=1), None)
        if rows is None:
            return None
        if not rows:
            return True
        raw = rows[0].get("settings") if isinstance(rows[0], dict) else None
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return None
        on = raw.get("round_the_clock") if isinstance(raw, dict) else None
        return on if isinstance(on, bool) else None

    async def set_btc_round_the_clock(self, on: bool) -> bool:
        return bool(await self._guard("btc_write", lambda: self._c.upsert_row(
            SETTINGS_TABLE, {"section": BTC_SECTION,
                             "settings": {"round_the_clock": bool(on)}}, "section"), False))

    async def set_excluded(self, ticker: str, excluded: bool) -> Optional[list[str]]:
        """Add / remove ``ticker`` in the exclude row (an upsert on section — the
        path_a_listen row is never written). → the new list; None = not saved (a list
        that can't be read is never overwritten)."""
        t = ticker.strip().upper()
        async with self._exclude_lock:
            cur = await self.exclude_list()
            if cur is None:
                return None
            new = sorted(set(cur) - {t} | ({t} if excluded else set()))
            ok = await self._guard("exclude_write", lambda: self._c.upsert_row(
                SETTINGS_TABLE, {"section": EXCLUDE_SECTION, "settings": {"tickers": new}},
                "section"), False)
            return new if ok else None
