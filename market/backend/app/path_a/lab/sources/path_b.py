"""Path B's graded overnight analyses as golden-set seeds (spec §7.4) — read-only.

Reads ``public.simmer_overnight_analysis`` (migrations 0028/0031) with a PostgREST
**GET** using the service role (``app.supabase_admin._rest``). Never writes; no
Path B code imported (C1/C7). One row = one RQ overnight gap name on one ET trading
day: ``dir``, ``gap`` (signed fraction at 09:25), the realised ``outcome``
(held / faded / extended) and the LLM read (``llm.one_liner``, ``llm.catalyst_type``,
``llm.at`` = when that read was written, usually ~09:30 ET).

The LLM read is written **after** most pre-market moves start, so it is a *label*
(event type + notes), not knowable news — :func:`catalyst_item` turns it into a
knowable item only when it is dated, and the builder keeps it only if that date is
before the move's start.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Optional

import httpx

from app.path_a.contracts import EventType, NewsItem, Source
from app.path_a.lab.golden import parse_dt

TABLE = "simmer_overnight_analysis"
SELECT = "symbol,session_date,dir,gap,crowd,outcome,direction_right,close,llm"

#: Path B's ``llm.catalyst_type`` → the Path A taxonomy (§5C).
CATALYST_MAP: dict[str, EventType] = {
    "earnings": EventType.EARNINGS, "guidance": EventType.GUIDANCE,
    "analyst": EventType.ANALYST, "m&a": EventType.MNA, "mna": EventType.MNA,
    "legal": EventType.LEGAL, "product": EventType.PRODUCT,
    "macro_sector": EventType.MACRO, "macro": EventType.MACRO,
    "regulatory": EventType.REGULATORY, "other": EventType.OTHER,
}


@dataclass(frozen=True)
class PathBSeed:
    ticker: str
    session_date: date
    direction: str                     # up | down (Path B's board)
    gap_pct: Optional[float]           # signed %, at 09:25
    crowd: Optional[str]
    outcome: Optional[str]             # held | faded | extended
    event_type: Optional[EventType]
    one_liner: str
    llm_at: Optional[datetime]


def map_catalyst(raw: Any) -> Optional[EventType]:
    if not raw:
        return None
    return CATALYST_MAP.get(str(raw).strip().lower(), EventType.OTHER)


def seed_from_row(row: dict) -> Optional[PathBSeed]:
    """One Supabase row → a seed (``None`` if unusable). Pure."""
    try:
        sym = str(row["symbol"]).upper()
        day = date.fromisoformat(str(row["session_date"])[:10])
    except (KeyError, ValueError):
        return None
    llm = row.get("llm") or {}
    gap = row.get("gap")
    try:
        llm_at = parse_dt(llm.get("at")) if llm.get("at") else None
    except ValueError:
        llm_at = None
    return PathBSeed(
        ticker=sym, session_date=day, direction=str(row.get("dir") or ""),
        gap_pct=None if gap is None else round(float(gap) * 100.0, 3),
        crowd=row.get("crowd"), outcome=row.get("outcome"),
        event_type=map_catalyst(llm.get("catalyst_type")),
        one_liner=str(llm.get("one_liner") or "").strip(), llm_at=llm_at)


def catalyst_item(seed: PathBSeed) -> Optional[NewsItem]:
    """Path B's catalyst read as a dated, unverified knowable item (or ``None``).

    ``origin="search"``: it came from an LLM web search, so ``published_at`` (when the
    read was written) is not a provider publish time and its source stays unverified —
    it can never raise conviction (C6)."""
    if not seed.one_liner or seed.llm_at is None:
        return None
    direction = seed.direction if seed.direction in ("up", "down") else "none"
    return NewsItem(
        ticker=seed.ticker, event_type=seed.event_type or EventType.OTHER,
        headline=seed.one_liner[:300], published_at=seed.llm_at, direction=direction,
        relevance=1.0, novelty=0.5, credibility=0.5,
        sources=[Source(url="", publisher="path_b_overnight_llm",
                        published_at=seed.llm_at, quote=seed.one_liner[:200], verified=False)],
        origin="search")


async def fetch_rows(settings=None, *, page: int = 500,
                     transport: Optional[httpx.AsyncBaseTransport] = None) -> list[dict]:
    """All analysis rows, oldest first (paged GETs). Read-only."""
    from app.supabase_admin import _rest
    if settings is None:
        from app.config import load_settings
        settings = load_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        return []
    base, headers = _rest(settings)
    out: list[dict] = []
    async with httpx.AsyncClient(timeout=30, transport=transport) as c:
        offset = 0
        while True:
            r = await c.get(f"{base}/{TABLE}", headers=headers,
                            params={"select": SELECT, "order": "session_date.asc,symbol.asc",
                                    "limit": str(page), "offset": str(offset)})
            r.raise_for_status()
            rows = r.json()
            out.extend(rows)
            if len(rows) < page:
                break
            offset += page
    return out


async def fetch_seeds(settings=None) -> list[PathBSeed]:
    return [s for s in (seed_from_row(r) for r in await fetch_rows(settings)) if s]


async def fetch_simmer_tickers(settings=None) -> list[str]:
    """Enabled, non-index tickers from ``simmer_tickers_setup`` (read-only)."""
    from app.supabase_admin import _rest
    if settings is None:
        from app.config import load_settings
        settings = load_settings()
    if not (settings.supabase_url and settings.supabase_service_key):
        return []
    base, headers = _rest(settings)
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(f"{base}/simmer_tickers_setup", headers=headers,
                        params={"select": "ticker,enabled,is_index", "order": "sort_order.asc"})
        r.raise_for_status()
        return [str(x["ticker"]).upper() for x in r.json()
                if x.get("enabled") and not x.get("is_index")]
