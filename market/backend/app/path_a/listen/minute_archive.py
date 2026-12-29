"""Minute data kept for later analysis (owner, 2026-12-22; migration 0061).

For every ticker the listeners watch — watchlists and RQ — one row per ticker per ET
day in ``pa_minute_data``:

- ``bars``: the day's 1-minute bars the tape already holds in memory, packed as
  ``[minutes since ET midnight, open, high, low, close, volume]``;
- ``options``: every near-the-money option snapshot the engine took that day
  (``OptionsWatch.latest`` — the periodic baselines every ``options_snapshot_s``, plus
  the ones the analysts and the options-first ear take around news), from the options
  open (09:33 ET) only: ``{"t", "s": spot, "e": expiration, "c": [[strike, bid, ask,
  volume, open interest], …], "p": […]}`` with ``STRIKES_EACH_SIDE`` strikes each side
  of the spot. ``t`` is when we read it (ET), not the exchange's quote stamp.

**It copies what the tape and the options watcher already read**, so during the day
it adds nothing to the shared Tradier budget. The one exception is the closeout's last
write (after the close): each ticker's bars are read once more, so the final minutes —
after the tape stopped polling — are in.

How it runs (the service drives it):

- ``collect(tickers, now)`` — cheap, every service step: remembers a ticker's newest
  option snapshot if it is new;
- ``flush(tickers, now)`` — every ``FLUSH_EVERY_S`` (15 min), and forced (``complete``)
  at the day's closeout: upserts each ticker's row. Before a ticker's first write of the day (e.g.
  after a restart) its saved row is read and merged, so a restart never shortens what
  is already stored; a failed read skips that ticker until the next flush;
- ``roll_off(now)`` — once per ET day: rows older than ``KEEP_DAYS`` (90) are deleted,
  except a ticker-day on which a test-ledger trade was opened (kept for good, 0066).

Never raises. Market data only — no user or account data.
"""
from __future__ import annotations

import logging
import time as _time
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.listen.listeners.base import utcnow

log = logging.getLogger("edgelane.path_a.listen.minute_archive")
ET = ZoneInfo("America/New_York")

TABLE = "pa_minute_data"
ROLL_OFF_RPC = "pa_minute_roll_off"     # 0066: the clean-up that keeps test-trade days
KEEP_DAYS = 90
FLUSH_EVERY_S = 900.0
STRIKES_EACH_SIDE = 3
MAX_OPTIONS_PER_DAY = 600          # a bound, never reached in practice (~40–150 a day)


def pack_bars(bars: Sequence[Any], day: date) -> list[list]:
    """``day``'s bars → [[minute of the ET day, open, high, low, close, volume], …]."""
    out = []
    for b in bars:
        et = b.ts.astimezone(ET)
        if et.date() != day:
            continue
        out.append([et.hour * 60 + et.minute, round(float(b.open), 4), round(float(b.high), 4),
                    round(float(b.low), 4), round(float(b.close), 4), int(b.volume)])
    return out


def _near(legs: Sequence[Any], spot: float, n: int) -> list[list]:
    below = sorted((x for x in legs if x.strike <= spot), key=lambda x: -x.strike)[:n]
    above = sorted((x for x in legs if x.strike > spot), key=lambda x: x.strike)[:n]
    return [[float(x.strike), round(float(x.bid), 2), round(float(x.ask), 2), int(x.volume),
             int(getattr(x, "open_interest", 0) or 0)]
            for x in sorted(below + above, key=lambda x: x.strike)]


def pack_snap(snap: Any, n: int = STRIKES_EACH_SIDE) -> dict:
    return {"t": snap.at.astimezone(ET).strftime("%H:%M:%S"), "s": round(float(snap.spot), 4),
            "e": str(snap.expiration)[:10], "c": _near(snap.calls, snap.spot, n),
            "p": _near(snap.puts, snap.spot, n)}


def merge_options(saved: Sequence[Any], mine: Sequence[dict]) -> list[dict]:
    """Saved snapshots and ours, one per read time, in time order."""
    by: dict[str, dict] = {}
    for x in list(saved or []) + list(mine or []):
        if isinstance(x, dict) and x.get("t"):
            by[str(x["t"])] = x
    return [by[k] for k in sorted(by)][-MAX_OPTIONS_PER_DAY:]


class MinuteArchive:
    def __init__(self, tape: Any, options: Any, client: Any, *,
                 options_live: Callable[[datetime], bool] = lambda now: True,
                 clock: Callable[[], datetime] = utcnow,
                 monotonic: Callable[[], float] = _time.monotonic,
                 keep_days: int = KEEP_DAYS, flush_every_s: float = FLUSH_EVERY_S,
                 refresh: Optional[Callable[[str], Any]] = None):
        self._tape, self._options, self._c = tape, options, client
        self._refresh = refresh               # async (ticker) → re-read today's bars
        self._options_live = options_live
        self._clock, self._mono = clock, monotonic
        self.keep_days, self.flush_every_s = int(keep_days), float(flush_every_s)
        self._opts: dict[tuple[str, date], list[dict]] = {}
        self._seen: dict[str, datetime] = {}          # sym → the newest snapshot's time
        self._merged: set[tuple[str, date]] = set()   # saved row read and merged
        self._bars_n: dict[tuple[str, date], int] = {}
        self._last_flush: Optional[float] = None
        self._rolled: Optional[date] = None
        self.rows_saved = 0
        self.errors = 0
        self.last_error: Optional[str] = None
        self.last_flush_at: Optional[datetime] = None
        self.deleted_before: Optional[str] = None
        self.deleted_rows: Optional[int] = None

    # ---- health
    def health(self) -> dict:
        return {"state": "on", "rows_saved": self.rows_saved, "errors": self.errors,
                "last_flush": self.last_flush_at.isoformat() if self.last_flush_at else None,
                "last_error": self.last_error, "keep_days": self.keep_days,
                "option_snapshots_held": sum(len(v) for v in self._opts.values()),
                "deleted_before": self.deleted_before, "deleted_rows": self.deleted_rows}

    def _err(self, what: str, e: Any) -> None:
        self.errors += 1
        self.last_error = f"{what}: {e if isinstance(e, str) else type(e).__name__}"

    # ---- collect
    def collect(self, tickers: Sequence[str], now: Optional[datetime] = None) -> int:
        """Remember each ticker's newest option snapshot if it is new. → how many."""
        fn = getattr(self._options, "latest", None)
        if fn is None:
            return 0
        n = 0
        for t in tickers:
            sym = str(t).upper()
            try:
                snap = fn(sym)
                if snap is None or self._seen.get(sym) == snap.at:
                    continue
                self._seen[sym] = snap.at
                if not self._options_live(snap.at):
                    continue                      # before 09:33: last night's quotes
                key = (sym, snap.at.astimezone(ET).date())
                rows = self._opts.setdefault(key, [])
                rows.append(pack_snap(snap))
                del rows[:-MAX_OPTIONS_PER_DAY]
                n += 1
            except Exception as e:                                # noqa: BLE001
                self._err("collect", e)
        return n

    # ---- flush
    def due(self) -> bool:
        return self._last_flush is None or self._mono() - self._last_flush >= self.flush_every_s

    async def flush(self, tickers: Sequence[str], now: Optional[datetime] = None, *,
                    force: bool = False, day: Optional[date] = None,
                    complete: bool = False) -> int:
        """Write each ticker's row for ``day`` (default: today, ET). → rows written.
        Throttled to one run per ``flush_every_s`` unless ``force``. ``complete`` (the
        closeout's last write): each ticker's bars are read once more first
        (``refresh``), so the minutes after the tape stopped polling are in."""
        if not force and not self.due():
            return 0
        now = now or self._clock()
        self._last_flush = self._mono()
        day = day or now.astimezone(ET).date()
        self.collect(tickers, now)
        wrote = 0
        for t in sorted({str(x).upper() for x in tickers}):
            try:
                if complete and self._refresh is not None:
                    try:
                        await self._refresh(t)
                    except Exception as e:                        # noqa: BLE001
                        self._err(f"refresh {t}", e)              # write what we have
                wrote += 1 if await self._flush_one(t, day) else 0
            except Exception as e:                                # noqa: BLE001
                self._err(f"flush {t}", e)
        if wrote:
            self.rows_saved += wrote
            self.last_flush_at = now
        for key in [k for k in self._opts if k[1] < day]:         # earlier days are done
            self._opts.pop(key, None)
            self._merged.discard(key)
            self._bars_n.pop(key, None)
        return wrote

    async def _flush_one(self, sym: str, day: date) -> bool:
        key = (sym, day)
        bars = pack_bars(self._tape.bars(sym) or (), day)
        opts = self._opts.get(key, [])
        if not bars and not opts:
            return False
        if key not in self._merged:
            # first write of the day here (a start or a restart): never shorten a row
            saved = await self._c.select_many(
                TABLE, "bars_n,options",
                {"ticker": f"eq.{sym}", "day": f"eq.{day.isoformat()}"})
            if saved is None:
                self._err(f"read {sym}", "failed")
                return False
            # (collect() may have added a snapshot while the read was awaited: take the
            # list as it is now, not as it was before the await)
            opts = self._opts.get(key, [])
            if saved:
                self._bars_n[key] = int(saved[0].get("bars_n") or 0)
                opts = self._opts[key] = merge_options(saved[0].get("options"), opts)
            self._merged.add(key)
        row: dict = {"ticker": sym, "day": day.isoformat(), "options": opts,
                     "options_n": len(opts)}
        if len(bars) >= self._bars_n.get(key, 0):
            row.update(bars=bars, bars_n=len(bars))               # else keep the longer saved one
        if not await self._c.upsert_row(TABLE, row, "ticker,day"):
            self._err(f"save {sym}", "failed")
            return False
        self._bars_n[key] = max(self._bars_n.get(key, 0), len(bars))
        return True

    # ---- retention
    async def roll_off(self, now: Optional[datetime] = None) -> Optional[bool]:
        """Once per ET day: delete rows older than ``keep_days`` — except a ticker-day
        on which a test-ledger trade was opened, which is kept for good (owner,
        2026-12-29: the test trades must stay re-analysable). The database function
        ``pa_minute_roll_off`` (0066) decides which rows those are; there is no plain
        delete to fall back on, because that would remove them: a call that fails
        deletes nothing and is tried again at the next closeout. None = not due."""
        now = now or self._clock()
        today = now.astimezone(ET).date()
        if self._rolled == today:
            return None
        cutoff = (today - timedelta(days=max(7, self.keep_days))).isoformat()
        try:
            res = await self._c._rpc(ROLL_OFF_RPC, {"p_before": cutoff})
        except Exception as e:                                    # noqa: BLE001
            self._err("roll off", e)
            return False
        if isinstance(res, list):
            res = res[0] if res else None
        if isinstance(res, dict):
            res = next(iter(res.values()), None)
        ok = isinstance(res, int) and not isinstance(res, bool) and res >= 0
        if ok:
            self._rolled = today
            self.deleted_before = cutoff
            self.deleted_rows = res
        else:
            self._err("roll off", "failed")
        return ok
