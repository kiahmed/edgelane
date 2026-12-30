"""One row per ticker: where it was left (owner, 2026-12-25; migration 0063).

``pa_ticker_state`` holds, for every ticker the listeners have followed, its company
name (written by ``names.py``) and its **last known state**: the ET day, the last
price, the day's open / high / low / volume, the newest near-the-money option reading
and the day's story lines.

- **While anyone watches it** — a user's watch list (admin included) or the RQ list —
  the row is rewritten through each trading day: every ``EVERY_S`` (15 min) and once
  more at the day's closeout, after the final minutes' bars are in. One write for all
  tickers.
- **When nobody watches it any more** the row is marked ``watched = false`` and stays as
  it was: the last price, option reading and story of the last day it was followed.
  Nothing deletes it — it is not part of any roll-off. The pages show watched tickers
  only.
- **``watched`` means "the listeners follow it for a watch list or the RQ list"** — the
  same set whose state is being rewritten. A ticker on a watch list that the listeners
  do not follow (excluded from the news, or over the listeners' ticker limit) is
  therefore unwatched here: its row is not being updated.
- **A restart never shortens a row.** The day's story and the last option reading live
  in memory, and a new process starts without them. So before this process's first
  write for a day the saved rows are read, and for a row already holding that day the
  saved story lines are merged with ours (by item) and the saved option reading is kept
  until we have one. If that read fails, nothing is written.
- **It copies what the tape, the options watcher and the analysts already hold**: no
  market-data call is made for it.

It is a record. The listeners still start every day fresh (owner, 2026-12-22): nothing
read from this table feeds a decision or a trade. Never raises.
"""
from __future__ import annotations

import logging
import math
import time as _time
from datetime import date, datetime
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.listen.listeners.base import utcnow
from app.path_a.listen.minute_archive import pack_snap

log = logging.getLogger("edgelane.path_a.listen.ticker_state")
ET = ZoneInfo("America/New_York")

TABLE = "pa_ticker_state"
EVERY_S = 900.0
STORY_MAX = 40                     # the newest lines kept in the row
STATE_KEYS = ("day", "price", "price_at", "day_open", "day_high", "day_low", "volume",
              "options", "story")


def finite(x: Any) -> Any:
    """``x`` with every number that JSON cannot hold (NaN, ±inf) replaced by None —
    one bad reading must not make the whole write fail."""
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: finite(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [finite(v) for v in x]
    return x


def _nums(values: Iterable[Any]) -> list[float]:
    out = []
    for v in values:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            out.append(f)
    return out


def _one(v: Any) -> Optional[float]:
    got = _nums([v])
    return round(got[0], 4) if got else None


def state_of(bars: Sequence[Any], day: date, snap: Any = None,
             story: Optional[Sequence[dict]] = None) -> Optional[dict]:
    """``day``'s state from its bars (None when there is no bar of that day: the row
    then keeps what it has). The option reading and the story are that day's or empty.
    A number that is not finite is left out (null), never written."""
    mine = [b for b in bars or () if b.ts.astimezone(ET).date() == day]
    if not mine:
        return None
    last = mine[-1]
    opt = None
    if snap is not None and snap.at.astimezone(ET).date() == day:
        opt = finite(pack_snap(snap))
    highs, lows = _nums(b.high for b in mine), _nums(b.low for b in mine)
    return {"day": day.isoformat(),
            "price": _one(last.close),
            "price_at": last.ts.isoformat(),
            "day_open": _one(mine[0].open),
            "day_high": round(max(highs), 4) if highs else None,
            "day_low": round(min(lows), 4) if lows else None,
            "volume": int(sum(_nums(b.volume for b in mine))),
            "options": opt,
            "story": finite(list(story or [])[-STORY_MAX:])}


def merge_story(saved: Any, mine: Sequence[dict]) -> list[dict]:
    """The saved lines and ours, one per item (ours wins), in time order, newest
    ``STORY_MAX``. A line without an item id is told apart by its time and gist."""
    by: dict[str, dict] = {}
    for x in list(saved if isinstance(saved, list) else []) + list(mine or []):
        if not isinstance(x, dict):
            continue
        by[_line_key(x)] = x
    return sorted(by.values(), key=lambda x: str(x.get("at") or ""))[-STORY_MAX:]


def _line_key(x: Mapping) -> str:
    return str(x.get("item_id") or f"{x.get('at')}|{x.get('gist')}")


def day_story(saved: Any, mine: Sequence[dict]) -> list[dict]:
    """The day's story as a page shows it: the analyst's own lines, and before them the
    lines the saved row holds that it does not track — heard earlier today, before a
    restart, the evening's reset, or the ticker being taken off the list and put back. A
    saved line nobody tracks is marked ``carried`` and not ``live`` — whether its
    reaction is still going is no longer measured, so it must not read as "still
    going"."""
    have = {_line_key(x) for x in (mine or []) if isinstance(x, dict)}
    carried = [{**x, "live": False, "carried": True}
               for x in (saved if isinstance(saved, list) else [])
               if isinstance(x, dict) and _line_key(x) not in have]
    return merge_story(carried, mine)


class TickerState:
    def __init__(self, tape: Any, options: Any, client: Any, *,
                 story: Callable[[str, date], Optional[Sequence[dict]]] = lambda t, d: None,
                 options_live: Callable[[datetime], bool] = lambda now: True,
                 clock: Callable[[], datetime] = utcnow,
                 monotonic: Callable[[], float] = _time.monotonic,
                 every_s: float = EVERY_S):
        self._tape, self._options, self._c = tape, options, client
        self._story, self._options_live = story, options_live
        self._clock, self._mono = clock, monotonic
        self.every_s = float(every_s)
        self._flags: Optional[dict[str, bool]] = None     # ticker → watched, as saved
        self._base_day: Optional[date] = None             # the day whose saved rows were read
        self._base: dict[str, dict] = {}                  # ticker → that day's saved options / story
        self._last: Optional[float] = None
        self.rows_saved = 0
        self.errors = 0
        self.last_error: Optional[str] = None
        self.last_write_at: Optional[datetime] = None

    # ---- health
    def health(self) -> dict:
        f = self._flags
        return {"state": "on", "rows_saved": self.rows_saved, "errors": self.errors,
                "last_write": self.last_write_at.isoformat() if self.last_write_at else None,
                "last_error": self.last_error,
                "tickers_kept": len(f) if f is not None else None,
                "watched": sum(1 for v in f.values() if v) if f is not None else None}

    def _err(self, what: str, e: Any) -> None:
        self.errors += 1
        self.last_error = f"{what}: {e if isinstance(e, str) else type(e).__name__}"

    # ---- who is watched
    async def _load_flags(self) -> bool:
        if self._flags is not None:
            return True
        try:
            rows = await self._c.select_many(TABLE, "ticker,watched", None, "ticker.asc", 5000)
        except Exception as e:                                    # noqa: BLE001
            self._err("read", e)
            return False
        if rows is None:
            self._err("read", "failed")
            return False
        self._flags = {str(r["ticker"]).upper(): bool(r.get("watched"))
                       for r in rows if isinstance(r, dict) and r.get("ticker")}
        return True

    async def _write(self, rows: list[dict], what: str) -> bool:
        if not rows:
            return True
        try:
            ok = await self._c.upsert_row(TABLE, rows, "ticker")
        except Exception as e:                                    # noqa: BLE001
            self._err(what, e)
            return False
        if not ok:
            self._err(what, "failed")
            return False
        self.rows_saved += len(rows)
        self.last_write_at = self._clock()
        return True

    async def sync_watched(self, watched: Iterable[str]) -> int:
        """Bring the saved ``watched`` marks in line with who is watched now: a ticker
        nobody watches any more is marked and keeps its last state; a ticker watched
        again (or for the first time) is marked watched. One write, and none when
        nothing changed. → marks written."""
        want = {str(t).upper() for t in watched if t and t != "*"}
        if not await self._load_flags():
            return 0
        flags = self._flags or {}
        rows = [{"ticker": t, "watched": True} for t in sorted(want) if not flags.get(t)]
        rows += [{"ticker": t, "watched": False}
                 for t in sorted(t for t, v in flags.items() if v and t not in want)]
        if not await self._write(rows, "watched"):
            return 0
        for r in rows:
            flags[r["ticker"]] = r["watched"]
        self._flags = flags
        return len(rows)

    # ---- the state
    def due(self) -> bool:
        return self._last is None or self._mono() - self._last >= self.every_s

    def row(self, ticker: str, day: date, watched: bool) -> Optional[dict]:
        sym = str(ticker).upper()
        snap = None
        fn = getattr(self._options, "latest", None)
        if fn is not None:
            snap = fn(sym)
            if snap is not None and not self._options_live(snap.at):
                snap = None                       # before the options open: last night's quotes
        st = state_of(self._tape.bars(sym) or (), day, snap, self._story(sym, day))
        if st is None:
            return None
        return {"ticker": sym, "watched": bool(watched), **st}

    async def _load_base(self, day: date) -> bool:
        """Before this process's first write for ``day``: what the saved rows already
        hold of that day (a restart must never shorten a row). False = the read failed."""
        if self._base_day == day:
            return True
        try:
            rows = await self._c.select_many(TABLE, "ticker,options,story",
                                             {"day": f"eq.{day.isoformat()}"}, "ticker.asc", 5000)
        except Exception as e:                                    # noqa: BLE001
            self._err("read", e)
            return False
        if rows is None:
            self._err("read", "failed")
            return False
        self._base = {str(r["ticker"]).upper(): {"options": r.get("options"),
                                                 "story": r.get("story")}
                      for r in rows if isinstance(r, dict) and r.get("ticker")}
        self._base_day = day
        return True

    async def load_saved(self, day: date) -> bool:
        """Read the day's saved rows now (once a day; the first write does the same).
        False = the read failed — counted as a fault, tried again on the next call."""
        return await self._load_base(day)

    def saved_story(self, ticker: str, day: date) -> Optional[list[dict]]:
        """The story lines the saved row of ``day`` holds for a ticker — None while
        the day's rows have not been read yet (not "there are none")."""
        if self._base_day != day:
            return None
        story = (self._base.get(str(ticker).upper()) or {}).get("story")
        return [x for x in story if isinstance(x, dict)] if isinstance(story, list) else []

    async def flush(self, tickers: Sequence[str], watched: Iterable[str],
                    now: Optional[datetime] = None, *, force: bool = False,
                    day: Optional[date] = None) -> Optional[int]:
        """Write the state of every followed ticker that has a bar on ``day`` (default:
        today, ET) — one write. Throttled to one run per ``every_s`` unless ``force``
        (the closeout). → rows written (0 = nothing due or nothing to write);
        None = a read or the write failed and nothing was written."""
        if not force and not self.due():
            return 0
        now = now or self._clock()
        self._last = self._mono()
        day = day or now.astimezone(ET).date()
        if not await self._load_base(day):
            return None
        want = {str(t).upper() for t in watched if t}
        rows = []
        for t in sorted({str(x).upper() for x in tickers if x and x != "*"}):
            try:
                r = self.row(t, day, t in want)
            except Exception as e:                                # noqa: BLE001
                self._err(f"state {t}", e)
                continue
            if r is None:
                continue
            base = self._base.get(t)
            if base:                              # what was saved before this process started
                r["story"] = merge_story(base.get("story"), r["story"])
                if r["options"] is None:
                    r["options"] = base.get("options")
            rows.append(r)
        if not await self._write(rows, "save"):
            return None
        for r in rows:                            # the saved row now holds this
            self._base[r["ticker"]] = {"options": r["options"], "story": r["story"]}
            if self._flags is not None:
                self._flags[r["ticker"]] = r["watched"]
        return len(rows)
