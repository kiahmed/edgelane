"""Simmer's market hours: the real session of a day, from Tradier's market calendar.

The one source for everything Path B and the shared market-data watcher do by the clock:
holidays are closed, half days end early. It keeps nothing of its own — the calendar is read
and remembered by `market_session.matrix_session`, the reader Matrix uses too.

`load()` reads the days around today (one call per month of calendar); the shared watcher
does it every minute whichever path is on, and it costs nothing once the days are known. The
rest is plain arithmetic on what was read. A day that could not be read counts as a normal
weekday, 09:30-16:00, and the read is retried every 10 minutes: an open position must always
be closed, and nothing trades on it if the market is in fact shut, because Path B only uses
quotes stamped since that day's open.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from . import market_session

log = logging.getLogger("edgelane.simmer.hours")
ET = ZoneInfo("America/New_York")
IMPORT_FROM = time(7, 0)                       # the day's work starts (the RQ board)
AROUND = 7                                     # days read on each side of today
Session = Optional[tuple[time, time]]          # (open, close) ET, None = closed all day


# Days read before (or after) their own date. Kept apart from the reader's own memory, so on
# the day itself it reads again: a closure or early close announced during the week counts.
# Until that read succeeds, what is here stands.
_ahead: dict[str, Session] = {}


def _known(day: date) -> bool:
    key = day.isoformat()
    return day.weekday() >= 5 or key in market_session._sessions or key in _ahead


async def load(client: Any, now: Optional[datetime] = None) -> bool:
    """Read the sessions around `now` (today first) through `client`. False = not all known;
    it stops at the first unknown day, so an outage costs one call per 10 minutes."""
    if getattr(client, "market_calendar", None) is None:
        return False                           # (asking would hold up the client that has one)
    today = _et(now).date()
    for off in sorted(range(-AROUND, AROUND + 1), key=lambda i: (abs(i), i)):
        day = today + timedelta(days=off)
        key = day.isoformat()
        if day.weekday() >= 5 or key in market_session._sessions or (off and key in _ahead):
            continue
        reading = getattr(client, "reading", None)
        if reading is not None:                # the shared watcher: exits depend on this read
            with reading(priority="trade"):
                await market_session.matrix_session(client, day)
        else:
            await market_session.matrix_session(client, day)
        if key in market_session._sessions:
            if off:
                _ahead[key] = market_session._sessions.pop(key)
            else:
                s = market_session._sessions[key]
                log.info("[hours] %s: %s", key, f"{s[0]:%H:%M}-{s[1]:%H:%M}" if s else "closed")
        elif key not in _ahead:
            return False
    return True


def session(day: date) -> Session:
    key = day.isoformat()
    if day.weekday() >= 5:
        return None
    if key in market_session._sessions:
        return market_session._sessions[key]
    return _ahead.get(key, market_session._FALLBACK_SESSION)


def _et(now: Optional[datetime]) -> datetime:
    return now.astimezone(ET) if now is not None else datetime.now(ET)


def status(now: Optional[datetime] = None) -> tuple[bool, str]:
    """(open, why) at `now`: the regular session of a trading day."""
    now = _et(now)
    return market_session.matrix_market_state(session(now.date()), now)


def before_close(now: Optional[datetime] = None, start: time = IMPORT_FROM) -> bool:
    """A trading day, from `start` until its real close."""
    now = _et(now)
    s = session(now.date())
    return s is not None and start <= now.time() < s[1]


def minutes_to_close(now: Optional[datetime] = None) -> Optional[float]:
    """Minutes until today's real close (negative after it); None on a closed day."""
    now = _et(now)
    s = session(now.date())
    if s is None:
        return None
    return (datetime.combine(now.date(), s[1], tzinfo=ET) - now).total_seconds() / 60.0


def seconds_until_open(now: Optional[datetime] = None) -> float:
    """Until the next session opens. In UTC, so a clock change in between is counted."""
    now = _et(now)
    for off in range(AROUND + 1):
        day = now.date() + timedelta(days=off)
        s = session(day)
        if s is not None:
            opens = datetime.combine(day, s[0], tzinfo=ET)
            if opens > now:
                return (opens.astimezone(timezone.utc) - now.astimezone(timezone.utc)).total_seconds()
    return 86400.0


def last_session_day(before: date) -> date:
    """The last trading day before `before`."""
    day = before - timedelta(days=1)
    for _ in range(AROUND):
        if session(day) is not None:
            return day
        day -= timedelta(days=1)
    return day
