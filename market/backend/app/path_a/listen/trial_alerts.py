"""A trial trade, shown as an alert on the admin's dashboard (owner, 2026-12-26).

When a trial rule (``trial.py``, spec §18.29) books a trade in the test ledger, the
Simmer admin gets a row in the alert feed the dashboard already shows (table
``simmer_alerts``): state ``trial``, the admin's own row — so acknowledging it works as
for any other alert, per person. Nobody else gets one: a trial is not a signal.

- One alert per ticker. A newer trial trade on the same ticker takes the earlier alert's
  place (``replaces`` — what the feed already does when a call changes); the ticker's
  panel on the Listeners page keeps every one of them.
- Yesterday's are deleted when the listening day starts (07:00 ET).
- Nothing here can fail, change or delay a booking: an alert is written by a task of its
  own (``fire_soon``), every write is caught and counted, and a failure shows on the
  Listeners page's trial line. A morning clear that fails is tried again every minute
  until it works, and its fault stays up until it does.
- The feed lists a person's newest 50 alerts of every kind. There is at most one current
  trial alert per listened ticker (a newer one replaces it), so they cannot crowd the
  other alerts out in practice — but they do share that list.

The sell-side engine reads this table only for the states ready / exit / overnight, so
it never sees, replaces or clears a ``trial`` row — and this module touches no other
state.
"""
from __future__ import annotations

import asyncio
import logging
from uuid import uuid4
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Iterable, Optional

from app.path_a.listen.hours import ET
from app.path_a.listen.listeners.base import utcnow

log = logging.getLogger("edgelane.path_a.listen.trial_alerts")

TABLE = "simmer_alerts"
ALERT_STATE = "trial"
ALERT_PATH = "news_trial"            # payload.path, as the other alert kinds name theirs
CLEAR_RETRY_S = 60.0                 # a failed morning clear is tried again this often


def alert_row(user_id: str, label: str, ticker: str, direction: Optional[str], res: dict,
              now: datetime, *, item_id: Optional[str] = None) -> dict:
    """The feed row for one trial trade. No headline text and no rule thresholds: what
    was bought, at what price, under which rule — the rest is on the ticker's panel."""
    c = dict(res.get("contract") or {})
    exp = str(c.get("expiration") or now.astimezone(ET).date().isoformat())[:10]
    entry = res.get("entry")
    return {
        "user_id": user_id, "symbol": ticker.upper(), "expiration": exp,
        "score": 0, "state": ALERT_STATE, "structure": None,
        "payload": {
            "path": ALERT_PATH, "label": label, "direction": direction,
            "side": c.get("side") or ("call" if direction == "up" else "put"),
            "strike": c.get("strike"), "expiration": exp,
            "entry": float(entry) if isinstance(entry, (int, float)) else None,
            "item_id": item_id, "fired_at": now.astimezone(timezone.utc).isoformat(),
        },
    }


async def place_alert(db: Any, row: dict, now: datetime, *, mail: Optional[Callable[[dict], Any]] = None,
                      unsure: Optional[Callable[[dict], Any]] = None,
                      same: Optional[dict] = None) -> tuple[bool, Optional[str]]:
    """Insert ``row`` in place of its user's current alerts of the same state on the same
    symbol (``same``: a narrower filter) and mail it if they want that → (written, fault).
    A ``row`` with an ``id`` of its own may be handed in again: it is written once."""
    mine = {"user_id": f"eq.{row['user_id']}", "symbol": f"eq.{row['symbol']}",
            "state": f"eq.{row['state']}", "replaced_at": "is.null", **(same or {})}
    current = await db.select_many(TABLE, "id", mine, order="created_at.desc")
    if current is None:
        return False, "the alert table could not be read"
    row = {**row, "id": str(row.get("id") or uuid4())}
    ids = [str(r["id"]) for r in current if r.get("id")]
    made: Optional[bool] = row["id"] in ids          # an earlier try that gave no answer
    ids = [i for i in ids if i != row["id"]]
    if not made:
        made = await db.insert_unique(TABLE, {**row, "replaces": ids[0]} if ids else row)
        if made is False and ids:
            # that alert was already replaced (two at once): a plain new alert
            made = await db.insert_unique(TABLE, row)
    if made is None and await db.select_many(TABLE, "id", {"id": f"eq.{row['id']}"}, limit=1):
        made = True                          # it is there: only the answer was lost
    if not made:
        if made is None and unsure is not None:
            unsure(row)                      # no answer: it may be there all the same
        return False, "the alert could not be written"
    if mail is not None:
        mail(row)
    if ids and not await db.update_rows(
            TABLE, {"id": f"in.({','.join(ids)})", "state": f"eq.{row['state']}",
                    "replaced_at": "is.null"},
            {"replaced_at": now.astimezone(timezone.utc).isoformat()}):
        # the feed still hides it (the new row's ``replaces``); say so anyway
        return True, "the earlier alert could not be marked replaced"
    return True, None


class TrialAlerts:
    """Writes, replaces and clears the admin's ``trial`` alerts. Never raises."""

    def __init__(self, db: Any, admins: Callable[[], Iterable[str]], *,
                 enabled: Callable[[], bool] = lambda: True,
                 clock: Callable[[], datetime] = utcnow,
                 mail: Optional[Callable[[dict], Any]] = None,
                 unsure: Optional[Callable[[dict], Any]] = None):
        self._unsure = unsure                       # alert_mail.mail_if_written
        self._mail = mail                           # alert_mail.mail_soon: the user's own setting
        self.db, self._admins, self._enabled, self._clock = db, admins, enabled, clock
        self.sent = 0
        self.failed = 0
        self.last_error: Optional[str] = None       # the last alert that failed
        self.clear_error: Optional[str] = None      # only a clear that works removes it
        self.cleared_for: Optional[date] = None
        self._clear_after: Optional[datetime] = None
        self._lock = asyncio.Lock()                 # one alert placed at a time
        self._tasks: set[asyncio.Task] = set()      # alerts being written

    def _who(self) -> list[str]:
        try:
            return sorted({str(x).strip() for x in self._admins() if str(x).strip()})
        except Exception:                                         # noqa: BLE001
            return []

    def _fail(self, why: str) -> None:
        self.failed += 1
        self.last_error = why[:160]
        log.warning("path_a.listen trial alert: %s", why[:160])

    def fire_soon(self, label: str, ticker: str, direction: Optional[str], res: dict, *,
                  item_id: Optional[str] = None) -> Optional[asyncio.Task]:
        """Write the alert in a task of its own and return at once: the booking that
        caused it never waits for the database, and stopping that booking's task does
        not stop the alert. Never raises."""
        try:
            t = asyncio.get_running_loop().create_task(
                self.fire(label, ticker, direction, dict(res or {}), item_id=item_id),
                name=f"edgelane.path_a.listen.trial_alert.{ticker}")
        except Exception as e:                                    # noqa: BLE001
            self._fail(f"the alert could not be started ({type(e).__name__})")
            return None
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    async def drain(self) -> None:
        """Wait for the alerts being written (tests, shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def fire(self, label: str, ticker: str, direction: Optional[str], res: dict, *,
                   item_id: Optional[str] = None) -> int:
        """One alert per admin for a booked trial trade. → rows written."""
        try:
            if not self._enabled():
                return 0
            who = self._who()
            if not who:
                self._fail("no admin user is set (SIMMER_ADMIN_USER_IDS): nobody to alert")
                return 0
            now = self._clock()
            n, faults = 0, self.failed
            for uid in who:
                try:
                    # one at a time: two trades at the same moment on one ticker must not
                    # both replace the same alert
                    async with self._lock:
                        n += 1 if await self._place(alert_row(uid, label, ticker, direction,
                                                              dict(res or {}), now,
                                                              item_id=item_id)) else 0
                except asyncio.CancelledError:
                    raise
                except Exception as e:                            # noqa: BLE001
                    self._fail(f"the alert could not be written ({type(e).__name__})")
            self.sent += n
            if n == len(who) and self.failed == faults:
                self.last_error = None               # all written, nothing went wrong
            return n
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self._fail(f"{type(e).__name__}")
            return 0

    async def _place(self, row: dict) -> bool:
        """Insert ``row`` in place of this user's current trial alert(s) on the ticker."""
        new, fault = await place_alert(self.db, row, self._clock(), mail=self._mail,
                                       unsure=self._unsure)
        if fault:
            self._fail(fault)
        return new

    def clear_due(self, today: date) -> bool:
        """Yesterday's alerts are still to be cleared, and it is time to try (again)."""
        if self.cleared_for == today:
            return False
        return self._clear_after is None or self._clock() >= self._clear_after

    async def clear(self, today: date) -> Optional[bool]:
        """Delete every ``trial`` alert from before ``today`` (ET). Done once a day; a
        failure is tried again after ``CLEAR_RETRY_S`` (the service asks every step)."""
        if not self.clear_due(today):
            return None
        self._clear_after = self._clock() + timedelta(seconds=CLEAR_RETRY_S)
        why = "yesterday's alerts could not be cleared"
        try:
            start = datetime.combine(today, time(0, 0), ET).astimezone(timezone.utc)
            ok = bool(await self.db.delete_rows(
                TABLE, {"state": f"eq.{ALERT_STATE}",
                        "created_at": f"lt.{start.strftime('%Y-%m-%dT%H:%M:%SZ')}"}))
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            ok, why = False, f"{why} ({type(e).__name__})"
        if ok:
            self.cleared_for, self.clear_error, self._clear_after = today, None, None
        else:
            self.failed += 1
            self.clear_error = why
            log.warning("path_a.listen trial alert: %s", why)
        return ok

    def health(self) -> dict:
        on = False
        try:
            on = bool(self._enabled())
        except Exception:                                         # noqa: BLE001
            pass
        who = len(self._who())
        fault = self.clear_error or self.last_error
        state = ("off" if not on else "no admin user set" if not who
                 else "failing" if fault else "on")
        return {"state": state, "admins": who, "sent": self.sent, "failed": self.failed,
                "last_error": fault,
                "cleared_for": self.cleared_for.isoformat() if self.cleared_for else None}


def alerting(book: Callable[..., Any], alerts: Optional[TrialAlerts]) -> Callable[..., Any]:
    """``book`` (the trials' ``on_trial``) with the alert added: a trade that was booked
    starts its alert and returns the booking's own answer at once."""
    async def on_trial(label: str, ticker: str, direction: Optional[str], **kw: Any) -> dict:
        res = await book(label, ticker, direction, **kw)
        try:
            if alerts is not None and int((res or {}).get("booked") or 0) > 0:
                alerts.fire_soon(label, ticker, direction, res, item_id=kw.get("item_id"))
        except Exception:                                         # noqa: BLE001
            pass                                     # an alert never reaches a booking
        return res
    return on_trial
