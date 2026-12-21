"""Tradier bars for the golden set (spec §7.4, §5B) — market-data GETs only.

Uses the **production** market-data token (``settings.tradier_token``) against
``api.tradier.com`` whatever DEVMODE says: the sandbox has no real history. Never an
order or account endpoint. Throttled to ≤ 2 requests/s, with raw responses cached under
``tests/research/.cache/path_a/`` (gitignored) so a rebuild costs nothing.

How far back Tradier's ``markets/timesales`` goes (measured 2026-12-20 on AAPL/NVDA,
``session_filter=all``, 04:00–20:00 ET):

==========  =======================================================================
interval    history
==========  =======================================================================
``1min``    ~7 trading days — 2026-12-09 from 13:03 ET onward (Dec 1–8 return 200
            with no data). Rolling, so a case older than ~1.5 weeks never has 1-min bars.
``5min``    ~33 trading days — 2026-11-03 from 10:25 ET onward (Oct 29–30 empty).
``15min``   ~40 trading days — from 2026-10-23; earlier starts are refused with 400
            "start: must be on or after 2026-10-23".
``tick``    502 "Body buffer overflow" for a whole day — not usable for history.
``daily``   (``markets/history``) years.
==========  =======================================================================

So the golden set uses the finest interval that exists for each case and records it;
going forward, 1-min bars must be recorded daily or they are lost after ~7 sessions.
A multi-day range (e.g. 1min Dec 9–18) comes back in one response (~1.3 MB) but takes
Tradier 30–60 s+ and can time out; one-week slices answer in < 1 s
(:meth:`TradierBars.timesales_range`).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import httpx

from app.path_a.contracts import Bar
from app.path_a.lab.golden import ET

API = "https://api.tradier.com/v1/markets"
CACHE_DIR = Path(__file__).resolve().parents[4] / "tests" / "research" / ".cache" / "path_a"
INTERVALS = ("1min", "5min", "15min")
MIN_GAP_S = 0.5                       # ≤ 2 requests / second


@dataclass(frozen=True)
class DailyBar:
    day: date
    open: float
    high: float
    low: float
    close: float
    volume: int


def _as_list(x: Any) -> list:
    if x is None:
        return []
    return [x] if isinstance(x, dict) else list(x)


def parse_timesales(payload: Any) -> list[Bar]:
    """``markets/timesales`` JSON → ascending :class:`Bar` list (``time`` is ET wall time)."""
    if not isinstance(payload, dict):
        return []
    series = payload.get("series") or {}
    rows = _as_list(series.get("data") if isinstance(series, dict) else None)
    out: list[Bar] = []
    for r in rows:
        try:
            ts = datetime.fromisoformat(str(r["time"])).replace(tzinfo=ET)
            out.append(Bar(ts=ts, open=float(r["open"]), high=float(r["high"]),
                           low=float(r["low"]), close=float(r["close"]),
                           volume=int(r.get("volume") or 0),
                           vwap=float(r["vwap"]) if r.get("vwap") is not None else None))
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda b: b.ts)
    return out


def parse_daily(payload: Any) -> list[DailyBar]:
    """``markets/history`` JSON → ascending :class:`DailyBar` list."""
    if not isinstance(payload, dict):
        return []
    hist = payload.get("history") or {}
    rows = _as_list(hist.get("day") if isinstance(hist, dict) else None)
    out: list[DailyBar] = []
    for r in rows:
        try:
            out.append(DailyBar(day=date.fromisoformat(r["date"]), open=float(r["open"]),
                                high=float(r["high"]), low=float(r["low"]),
                                close=float(r["close"]), volume=int(r.get("volume") or 0)))
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda d: d.day)
    return out


class TradierBars:
    """Throttled, cached, read-only Tradier market-data reader. Request starts are
    spaced ≥ ``MIN_GAP_S`` apart (≤ 2/s) even when callers run concurrently; a slow
    response doesn't hold up the next start."""

    def __init__(self, token: Optional[str] = None, *, cache_dir: Path = CACHE_DIR,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        if token is None:
            from app.config import load_settings
            token = load_settings().tradier_token
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        self._cache = cache_dir
        self._transport = transport
        self._last = 0.0
        self._lock = asyncio.Lock()
        self.requests = 0

    async def _get(self, path: str, params: dict) -> dict:
        key = hashlib.sha1(json.dumps([path, params], sort_keys=True).encode()).hexdigest()
        cp = self._cache / f"{key}.json"
        if cp.exists():
            return json.loads(cp.read_text())
        for attempt in range(4):
            async with self._lock:                # space request STARTS ≥ MIN_GAP_S apart
                wait = MIN_GAP_S - (_time.monotonic() - self._last)
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last = _time.monotonic()
            try:
                async with httpx.AsyncClient(timeout=120, transport=self._transport) as c:
                    r = await c.get(f"{API}/{path}", params=params, headers=self._headers)
            except httpx.TransportError:          # timeout / reset: back off, retry
                self.requests += 1
                await asyncio.sleep(5 * (attempt + 1))
                continue
            self.requests += 1
            if r.status_code == 429:
                await asyncio.sleep(15 * (attempt + 1))
                continue
            if r.status_code != 200:
                return {"_status": r.status_code, "_error": r.text[:200]}
            try:
                j = r.json() or {}
            except ValueError:
                await asyncio.sleep(2)
                continue
            self._cache.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps(j))
            return j
        return {}

    async def timesales(self, symbol: str, start: date, end: date, interval: str) -> list[Bar]:
        """Bars 04:00 ``start`` → 20:00 ``end`` ET, ``session_filter=all``."""
        j = await self._get("timesales", {"symbol": symbol, "interval": interval,
                                          "start": f"{start.isoformat()} 04:00",
                                          "end": f"{end.isoformat()} 20:00",
                                          "session_filter": "all"})
        return parse_timesales(j)

    async def timesales_range(self, symbol: str, start: date, end: date, interval: str,
                              chunk_days: int = 7) -> list[Bar]:
        """Like :meth:`timesales`, in ``chunk_days`` calendar-day slices: one multi-week
        response takes Tradier 30–60 s+ (and times out), a one-week slice < 1 s."""
        out: dict[datetime, Bar] = {}
        d = start
        while d <= end:
            e = min(end, d + timedelta(days=chunk_days - 1))
            for b in await self.timesales(symbol, d, e, interval):
                out[b.ts] = b
            d = e + timedelta(days=1)
        return [out[k] for k in sorted(out)]

    async def daily(self, symbol: str, start: date, end: date) -> list[DailyBar]:
        j = await self._get("history", {"symbol": symbol, "interval": "daily",
                                        "start": start.isoformat(), "end": end.isoformat()})
        return parse_daily(j)
