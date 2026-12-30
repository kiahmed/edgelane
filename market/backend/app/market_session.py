"""The market day from Tradier's calendar — the one source of market hours for Matrix and Simmer.

The regular session of a trading day: 09:30–16:00 ET, the real close on a half day, nothing on
a holiday or weekend. Read once per day; when the calendar can't be read the plain weekday
09:30–16:00 is used and the read is retried after 10 minutes.

Shared by both backend images: imports nothing from either product.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time

log = logging.getLogger("edgelane.market.session")

_sessions: dict[str, tuple[time, time] | None] = {}
_session_retry_at: dict[str, float] = {}
_FALLBACK_SESSION = (time(9, 30), time(16, 0))


def _hhmm(v) -> time | None:
    try:
        return time(int(str(v)[:2]), int(str(v)[3:5]))
    except (TypeError, ValueError):
        return None


async def matrix_session(tradier_client, day: date) -> tuple[time, time] | None:
    """(open, close) ET of `day`'s regular session, or None when the market is
    closed all day (weekend / holiday). Weekends never call Tradier."""
    if day.weekday() >= 5:
        return None
    key = day.isoformat()
    if key in _sessions:
        return _sessions[key]
    loop_t = asyncio.get_running_loop().time()
    if loop_t < _session_retry_at.get(key, 0.0):
        return _FALLBACK_SESSION
    cal_fn = getattr(tradier_client, "market_calendar", None)
    try:
        if cal_fn is None:
            raise RuntimeError("client has no market calendar")
        cal = await cal_fn(day.month, day.year)
        days = (((cal or {}).get("calendar") or {}).get("days") or {}).get("day") or []
        for d in days if isinstance(days, list) else [days]:
            if isinstance(d, dict) and d.get("date") == key:
                if d.get("status") != "open":
                    _sessions[key] = None                       # holiday
                else:
                    o = d.get("open") or {}
                    start, end = _hhmm(o.get("start")), _hhmm(o.get("end"))
                    _sessions[key] = (start or _FALLBACK_SESSION[0], end or _FALLBACK_SESSION[1])
                return _sessions[key]
        raise RuntimeError(f"{key} not in the calendar")
    except Exception as e:                                       # noqa: BLE001
        log.warning("market calendar unavailable for %s (%s) — using 09:30–16:00", key, e)
        _session_retry_at[key] = loop_t + 600
        return _FALLBACK_SESSION


def matrix_market_state(session: tuple[time, time] | None, now: datetime) -> tuple[bool, str]:
    """Open / reason for Matrix given today's session window (see matrix_session)."""
    if now.weekday() >= 5:
        return False, f"weekend ({now.strftime('%A')})"
    if session is None:
        return False, "holiday"
    start, end = session
    t = now.time()
    if t < start:
        mins = (start.hour * 60 + start.minute) - (t.hour * 60 + t.minute)
        return False, f"pre_market (opens in {mins}m ET)"
    if t >= end:
        return False, "after_hours" + ("" if end == time(16, 0) else f" (early close {end:%H:%M})")
    return True, "open"
