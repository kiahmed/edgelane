"""Shared read-only Tradier helpers for the research scripts (production token from
edgelane_market.config). Nothing here writes anywhere but the local cache folder."""
from __future__ import annotations

import asyncio
import os
import pickle
from pathlib import Path

import httpx

from app.config import get_settings

API = "https://api.tradier.com/v1/markets"
CACHE_DIR = Path(__file__).parent / ".cache"          # gitignored
_sem = asyncio.Semaphore(4)


def headers() -> dict:
    return {"Authorization": f"Bearer {get_settings().tradier_token}", "Accept": "application/json"}


async def get(c: httpx.AsyncClient, path: str, params: dict) -> dict:
    async with _sem:
        for _ in range(6):
            r = await c.get(f"{API}/{path}", params=params, headers=headers())
            if r.status_code == 429:
                await asyncio.sleep(10)
                continue
            try:
                return r.json() or {}
            except ValueError:
                await asyncio.sleep(3)
    return {}


async def series(c, sym: str, interval: str, start: str, end: str) -> dict[str, dict[str, float]]:
    """{day: {"HH:MM": close}} for regular hours. Tradier keeps 1min ~20 trading days back,
    5min further; QQQ's multi-day 5min sometimes comes back empty (callers cope)."""
    j = await get(c, "timesales", {"symbol": sym, "interval": interval, "start": f"{start} 09:30",
                                    "end": f"{end} 16:00", "session_filter": "open"})
    d = ((j.get("series") or {}) or {}).get("data") or []
    out: dict[str, dict[str, float]] = {}
    for x in [d] if isinstance(d, dict) else d:
        out.setdefault(x["time"][:10], {})[x["time"][11:16]] = float(x["close"])
    return out


async def daily(c, sym: str, start: str, end: str) -> dict[str, float]:
    j = await get(c, "history", {"symbol": sym, "interval": "daily", "start": start, "end": end})
    d = ((j.get("history") or {}) or {}).get("day") or []
    return {x["date"]: float(x["close"]) for x in ([d] if isinstance(d, dict) else d)}


def cached(name: str):
    p = CACHE_DIR / name
    return pickle.load(open(p, "rb")) if p.exists() else None


def save(name: str, obj) -> None:
    CACHE_DIR.mkdir(exist_ok=True)
    pickle.dump(obj, open(CACHE_DIR / name, "wb"))


def last_at(bars: dict[str, float], hm: str):
    ks = [k for k in bars if k <= hm]
    return bars[max(ks)] if ks else None


def env_path(var: str, default: str) -> str:
    return os.environ.get(var, default)
