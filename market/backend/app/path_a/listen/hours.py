"""Market hours for the listeners — Tradier's calendar, read through the loop's
``TradingCalendar`` (review batch 4, LOW 6): half days (Dec 24 closes 13:00) and
holidays (Dec 25) are honoured; a failed read falls back to weekday 09:30–16:00.

The listeners ask synchronously (``is_regular(now)`` inside hot loops), so sessions
are cached per ET day and read ahead by ``prefetch`` (the service calls it once per
refresh, ~every minute; a cached day costs nothing — the calendar is read once per
month-day). A day not in the cache yet uses the fallback.

- regular session: open → close (09:30–16:00, or the half-day close);
- listening session ("extended"): 04:00 → close + 4 h (20:00; 17:00 on a half day)
  — the hours Tradier's 1-min bars exist;
- ``next_open(now)`` — the next extended-session start (04:00 ET of the next trading
  day, or today's when ``now`` is before 04:00 on one);
- options session: ``options_open`` (09:33, owner 2026-12-22 — the same rule as Path B
  and the readiness sweep) → close. ``options_live`` / ``options_gate`` are the ONE
  place that rule lives; the options watcher, the options-flow ear and the analyst's
  options read all ask it. ``options_cutoff`` is the stamp before which an option
  quote is last night's (``fresh_quote``).
- listening window (owner, 2026-12-22): ``listen_start`` → ``listen_end`` ET (07:00 →
  16:00) on trading days; a half day ends at its early close. Outside it nothing is
  heard, polled or sent to an LLM (``ListenService``); the day closes out
  ``CLOSEOUT_AFTER`` later. ``listen_window`` / ``in_listen_window`` /
  ``next_listen_start`` are the one place that rule lives.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

log = logging.getLogger("edgelane.path_a.listen.hours")
ET = ZoneInfo("America/New_York")

EXT_START = time(4, 0)
REG_OPEN = time(9, 30)
REG_CLOSE = time(16, 0)
POST_HOURS = timedelta(hours=4)
OPTIONS_OPEN = "09:33"                   # the default; the live value is settings.options_open
LOOKAHEAD_DAYS = 7
LISTEN_START = "07:00"                   # defaults; the live values are settings.listen_*
LISTEN_END = "16:00"
#: The day's closeout runs this long after the window ends (grading follow-ups of the
#: last items finish first — they run to +20 min).
CLOSEOUT_AFTER = timedelta(minutes=25)


class _Day:
    __slots__ = ("trading", "ext_start", "open", "close", "ext_end")

    def __init__(self, day: date, trading: bool, open_: Optional[datetime] = None,
                 close: Optional[datetime] = None):
        self.trading = trading
        self.open = open_ or datetime.combine(day, REG_OPEN, tzinfo=ET)
        self.close = close or datetime.combine(day, REG_CLOSE, tzinfo=ET)
        self.ext_start = datetime.combine(day, EXT_START, tzinfo=ET)
        self.ext_end = self.close + POST_HOURS


def parse_hhmm(v: Any) -> Optional[time]:
    """ "HH:MM" → time, else None."""
    if not isinstance(v, str):
        return None
    try:
        h, m = v.strip().split(":")
        return time(int(h), int(m))
    except (ValueError, TypeError):
        return None


def options_open_time(hhmm: Any = OPTIONS_OPEN) -> time:
    return parse_hhmm(hhmm) or parse_hhmm(OPTIONS_OPEN)


def options_gate(now: datetime, regular: bool, hhmm: Any = OPTIONS_OPEN) -> bool:
    """Option data counts: inside the regular session AND at/after ``hhmm`` ET."""
    return bool(regular) and now.astimezone(ET).time() >= options_open_time(hhmm)


def options_cutoff(now: datetime, hhmm: Any = OPTIONS_OPEN) -> datetime:
    """Today's options open (aware ET): a quote stamped before it is not today's."""
    et = now.astimezone(ET)
    return datetime.combine(et.date(), options_open_time(hhmm), tzinfo=ET)


def fresh_quote(row: dict, cutoff: datetime) -> bool:
    """An option row's bid AND ask stamps (Tradier ``bid_date`` / ``ask_date``, epoch
    ms) are both at/after ``cutoff``. A row with no stamps passes (nothing to judge)."""
    cut = cutoff.timestamp() * 1000.0
    for k in ("bid_date", "ask_date"):
        v = row.get(k)
        if v in (None, "", 0):
            continue
        try:
            if float(v) < cut:
                return False
        except (TypeError, ValueError):
            continue
    return True


def fallback_day(day: date) -> _Day:
    return _Day(day, day.weekday() < 5)


class MarketHours:
    def __init__(self, calendar: Any = None):
        self._cal = calendar                     # loop.TradingCalendar (or None)
        self._days: dict[date, _Day] = {}

    def _day(self, d: date) -> _Day:
        return self._days.get(d) or fallback_day(d)

    async def prefetch(self, now: datetime, days: int = LOOKAHEAD_DAYS, back: int = 0) -> None:
        """Read today's, the next ``days`` and the last ``back`` sessions into the cache
        (the start looks back for a missed closeout). Never raises."""
        if self._cal is None:
            return
        from app.path_a.settings import DEFAULTS as PA_DEFAULTS
        today = now.astimezone(ET).date()
        start = today - timedelta(days=max(0, int(back)))
        for i in range(days + 1 + max(0, int(back))):
            d = start + timedelta(days=i)
            if d in self._days:
                continue
            try:
                sess = await self._cal.session(d, PA_DEFAULTS)
            except Exception as e:                                # noqa: BLE001
                log.warning("listen hours: calendar read failed: %s", type(e).__name__)
                return
            if getattr(sess, "source", "") == "fallback":
                continue                          # don't cache a fallback — retry later
            self._days[d] = _Day(d, bool(sess.trading), getattr(sess, "open", None),
                                 getattr(sess, "close", None))
        for d in [d for d in self._days
                  if d < today - timedelta(days=max(3, int(back)) + 1)]:
            self._days.pop(d, None)

    def session_of(self, d: date) -> Optional[tuple[bool, datetime]]:
        """(trading day?, regular close — a half day's early close) of ET day ``d`` as
        READ from the market calendar; None when that day was not read. Never the
        weekday fallback: a caller that tells people when the market closes must not
        guess."""
        x = self._days.get(d)
        return None if x is None else (bool(x.trading), x.close)

    def day_known(self, now: datetime) -> bool:
        """``now``'s ET day was read from the market calendar (not the weekday
        09:30–16:00 fallback). The paper trader books only on a known day: on a
        fallback an early close would be missed."""
        return now.astimezone(ET).date() in self._days

    def is_regular(self, now: datetime) -> bool:
        et = now.astimezone(ET)
        x = self._day(et.date())
        return x.trading and x.open <= et < x.close

    def session_close(self, now: datetime) -> datetime:
        """``now``'s ET day's regular close (aware ET; a half day's early close)."""
        return self._day(now.astimezone(ET).date()).close

    def options_live(self, now: datetime, hhmm: Any = OPTIONS_OPEN) -> bool:
        """Option data counts now: a trading day, ``hhmm`` (and the open) → close."""
        return options_gate(now, self.is_regular(now), hhmm)

    def in_session(self, now: datetime) -> bool:
        """Inside 04:00 → close + 4 h of a trading day (the 1-min bars exist)."""
        et = now.astimezone(ET)
        x = self._day(et.date())
        return x.trading and x.ext_start <= et < x.ext_end

    def listen_window(self, now: datetime, start: Any = LISTEN_START,
                      end: Any = LISTEN_END) -> Optional[tuple[datetime, datetime]]:
        """``now``'s ET day's listening window (aware ET), or None on a non-trading day.
        A half day (close before 16:00) ends at its early close."""
        return self._window(now.astimezone(ET).date(), start, end)

    def _window(self, d: date, start: Any, end: Any) -> Optional[tuple[datetime, datetime]]:
        x = self._day(d)
        if not x.trading:
            return None
        st = datetime.combine(d, parse_hhmm(start) or parse_hhmm(LISTEN_START), tzinfo=ET)
        en = datetime.combine(d, parse_hhmm(end) or parse_hhmm(LISTEN_END), tzinfo=ET)
        if x.close < datetime.combine(d, REG_CLOSE, tzinfo=ET):
            en = min(en, x.close)                 # half day: the early close
        return (st, en) if en > st else None

    def in_listen_window(self, now: datetime, start: Any = LISTEN_START,
                         end: Any = LISTEN_END) -> bool:
        w = self.listen_window(now, start, end)
        return w is not None and w[0] <= now.astimezone(ET) < w[1]

    def next_listen_start(self, now: datetime, start: Any = LISTEN_START,
                          end: Any = LISTEN_END) -> datetime:
        """The next window start after ``now`` (today's when ``now`` is before it)."""
        et = now.astimezone(ET)
        for i in range(0, 15):
            w = self._window(et.date() + timedelta(days=i), start, end)
            if w is not None and w[0] > et:
                return w[0]
        return datetime.combine(et.date() + timedelta(days=1),
                                parse_hhmm(start) or parse_hhmm(LISTEN_START), tzinfo=ET)

    def next_open(self, now: datetime) -> datetime:
        """The next extended-session start after ``now`` (aware ET)."""
        et = now.astimezone(ET)
        for i in range(0, 15):
            d = et.date() + timedelta(days=i)
            x = self._day(d)
            if x.trading and x.ext_start > et:
                return x.ext_start
        return datetime.combine(et.date() + timedelta(days=1), EXT_START, tzinfo=ET)


#: Calendar-less defaults (tests, and parts built without a client).
DEFAULT_HOURS = MarketHours()
