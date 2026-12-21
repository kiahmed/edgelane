"""Earnings dates for labelling golden cases (spec §7.4 "recent earnings days").

Finnhub ``calendar/earnings`` (free tier), read-only, key in a header (never the query
string). The free tier truncates a long window, so the range is read in 7-day slices.
An earnings date is a *label* (event type), never a knowable item: the calendar row
doesn't say when the result itself was published.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Iterable, Optional

import httpx

URL = "https://finnhub.io/api/v1/calendar/earnings"


@dataclass(frozen=True)
class EarningsRow:
    ticker: str
    day: date
    hour: str                           # bmo | amc | dmh | "" (unknown)


def parse_calendar(payload: Any) -> list[EarningsRow]:
    if not isinstance(payload, dict):
        return []
    out = []
    for r in payload.get("earningsCalendar") or []:
        try:
            out.append(EarningsRow(ticker=str(r["symbol"]).upper(),
                                   day=date.fromisoformat(r["date"]),
                                   hour=str(r.get("hour") or "").lower()))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def earnings_session_day(row: EarningsRow, next_trading_day) -> date:
    """The ET trading day whose session reacts: ``amc`` → the next trading day,
    otherwise the report day."""
    return next_trading_day(row.day) if row.hour == "amc" else row.day


def reacting_days(rows: Iterable[EarningsRow], next_trading_day) -> dict[str, set[date]]:
    out: dict[str, set[date]] = {}
    for r in rows:
        out.setdefault(r.ticker, set()).add(earnings_session_day(r, next_trading_day))
    return out


async def fetch_calendar(start: date, end: date, api_key: Optional[str] = None,
                         *, transport: Optional[httpx.AsyncBaseTransport] = None) -> list[EarningsRow]:
    if api_key is None:
        from app.config import load_settings
        api_key = load_settings().finnhub_api_key
    if not api_key:
        return []
    rows: list[EarningsRow] = []
    async with httpx.AsyncClient(timeout=30, transport=transport) as c:
        d = start
        while d <= end:
            e = min(end, d + timedelta(days=6))
            r = await c.get(URL, params={"from": d.isoformat(), "to": e.isoformat()},
                            headers={"X-Finnhub-Token": api_key})
            if r.status_code == 200:
                rows.extend(parse_calendar(r.json()))
            await asyncio.sleep(1.1)
            d = e + timedelta(days=1)
    return sorted(set(rows), key=lambda r: (r.day, r.ticker))
