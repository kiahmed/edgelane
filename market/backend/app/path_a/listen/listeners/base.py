"""The common listener surface and a small health tracker every listener uses."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional, Protocol

from app.path_a.listen.models import RawItem, Targets

Emit = Callable[[RawItem], Awaitable[None]]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Listener(Protocol):
    name: str                                   # platform, e.g. "x", "benzinga"

    def set_targets(self, targets: Targets) -> None:
        """New symbol / handle / alias set. Must be cheap and never raise; a
        listener that needs a remote change (X rules) applies it on its own task."""

    async def run(self, emit: Emit) -> None:
        """Listen forever: connect, emit every new item, reconnect with backoff.
        Never raises except ``asyncio.CancelledError``. A missing key or credit
        is a state (``no_key`` / ``no_credit``), not an error loop."""

    def health(self) -> dict:
        """{"state", "detail", "last_item_at", "items_today", "errors", "connected_at"}."""


@dataclass
class Health:
    """Mutable health record. ``state`` is a models.ListenerState."""
    state: str = "off"
    detail: str = ""
    last_item_at: Optional[datetime] = None
    connected_at: Optional[datetime] = None
    items_today: int = 0
    errors: int = 0
    _day: Optional[str] = field(default=None, repr=False)

    def item(self, now: Optional[datetime] = None) -> None:
        now = now or utcnow()
        d = now.date().isoformat()
        if d != self._day:
            self._day, self.items_today = d, 0
        self.items_today += 1
        self.last_item_at = now

    def set(self, state: str, detail: str = "") -> None:
        self.state, self.detail = state, detail[:200]

    def error(self, detail: str) -> None:
        self.errors += 1
        self.detail = detail[:200]

    def as_dict(self) -> dict:
        iso = lambda t: t.isoformat() if t else None         # noqa: E731
        return {"state": self.state, "detail": self.detail,
                "last_item_at": iso(self.last_item_at), "connected_at": iso(self.connected_at),
                "items_today": self.items_today, "errors": self.errors}


#: A polled listener whose every read has failed for this long is "down" (review
#: 2026-12-29: the volume watch and the options flow set "up" each cycle whatever their
#: reads did, so a full data outage left a green pill and no admin email).
READS_DOWN_AFTER_S = 180.0


class ReadWatch:
    """Have a polled listener's reads been failing with none succeeding in between?
    ``ok()`` after a read that returned, ``failed(what)`` after one that raised (a read
    skipped by the shared budget is neither), ``rest()`` when it stops polling."""

    def __init__(self, monotonic: Callable[[], float], after_s: float = READS_DOWN_AFTER_S):
        self._mono, self.after_s = monotonic, float(after_s)
        self._since: Optional[float] = None
        self._fails = 0                       # failed reads in a row
        self._health: Optional["Health"] = None   # the one ``mark`` last set
        self.last = ""

    def ok(self) -> None:
        """A read returned: nothing is failing, and a "down" showing is cleared AT
        ONCE — not at the next cycle's ``mark``, which at a slow pace is minutes away
        (review 2026-12-29: one failed read showed "down" for a whole 10-minute cycle
        and would have mailed the admin while every read since had worked)."""
        self._since, self._fails, self.last = None, 0, ""
        h = self._health
        if h is not None and h.state == "down":
            h.set("up", "")

    rest = ok

    def failed(self, what: str) -> None:
        if self._since is None:
            self._since = self._mono()
        self._fails += 1
        self.last = str(what)[:80]

    def failing_s(self) -> Optional[float]:
        return None if self._since is None else max(0.0, self._mono() - self._since)

    def mark(self, health: "Health") -> None:
        """Set ``health`` for a listener that is about to poll: "down" once at least
        two reads in a row have failed AND the first of them is ``after_s`` old (one
        failed read is never an outage, however slow the pace); "up" when none is
        failing; and while they have only just begun to fail, a "down" already showing
        (a rate-limit pause) stays — it is not "up" again until a read succeeds."""
        self._health = health
        age = self.failing_s()
        if age is not None and age >= self.after_s and self._fails >= 2:
            health.set("down", f"no read has succeeded for {int(age // 60)} min"
                       + (f" ({self.last})" if self.last else ""))
        elif age is None or health.state != "down":
            health.set("up", "")


# --------------------------------------------------------------- shared helpers
# (additive, listeners team A)

class SeenSet:
    """Bounded insertion-ordered set of item keys (oldest evicted first)."""

    def __init__(self, cap: int = 5000):
        from collections import OrderedDict
        self.cap = max(1, int(cap))
        self._d: "OrderedDict[str, None]" = OrderedDict()

    def __contains__(self, key: object) -> bool:
        return key in self._d

    def __len__(self) -> int:
        return len(self._d)

    def add(self, key: str) -> bool:
        """True if ``key`` was new (and is now remembered)."""
        if key in self._d:
            self._d.move_to_end(key)
            return False
        self._d[key] = None
        while len(self._d) > self.cap:
            self._d.popitem(last=False)
        return True


def parse_iso(raw: object) -> Optional[datetime]:
    """ISO-8601 (``Z`` or offset) → tz-aware UTC; naive is taken as UTC; junk → None."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def clean_line(text: object, cap: int) -> str:
    """Collapse whitespace, strip, cap length."""
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())[:cap]
