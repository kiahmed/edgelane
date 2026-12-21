"""Path A recorder — keep the tape (spec §5B, §13 P1; brief rule 7).

Tradier keeps ~7 trading days of 1-min history and tick history is not usable, so
every day's prints (from the stream) and 1-min bars (stream-side polls, plus an
end-of-day timesales backfill) are written to disk for the golden set and replays.
**Market data only** — symbol, time, price, size, NBBO; no account or user data.

Layout (``root`` defaults to the data volume — ``<dir of the configured DuckDB>/
path_a/<env>/recordings/``; refused under ``app/`` or ``tests/``)::

    <root>/YYYY-MM-DD/TICKER.trades.jsonl.gz       finished (atomic: tmp → rename)
    <root>/YYYY-MM-DD/TICKER.bars.jsonl.gz
    <root>/YYYY-MM-DD/TICKER.trades.jsonl.gz.part  today's appends (gzip members)
    <root>/YYYY-MM-DD/TICKER.bars.jsonl.gz.part

One JSON object per line:

- trades: ``{"ts": ISO-8601 ET, "p": price, "s": size, "b": bid?, "a": ask?}``
- bars:   ``{"ts", "open", "high", "low", "close", "volume", "vwap"?}`` (golden's bar
  keys; ``ts`` = bar start, ET)

Writes: ``record_trade`` / ``record_bar`` buffer in memory; a flush (every
``flush_every`` records, or ``flush()`` / ``aflush()``) appends the buffer as **one
gzip member** to the day's ``.part`` file under a per-file lock — safe for concurrent
appends from one process (coroutines and ``to_thread`` flushes). A crash loses at most
the unflushed buffer; a torn last member is skipped by the loader.
``finalize_day(day)`` compacts ``.part`` (+ any finished file) into the finished file
atomically and removes the ``.part``; ``backfill_day`` merges Tradier's 1-min
timesales into the finished bars file the same way (Tradier's bar wins a minute).

Limits: ``retention_days`` (default 120, calendar days; ``prune``) and a disk cap
``max_bytes`` (default 5 GiB): over the cap, the oldest days are removed first (never
the day being written); if that is not enough, new records are dropped and counted
(``status()["dropped_cap"]``) with an ERROR log — the recorder never fills the disk.

Loading: ``load_trades`` / ``load_bars`` (finished + part, deduped, sorted) and
``bar_file`` — a golden-style bar-file dict that ``lab.replay.bars_from_file`` /
``replay_case`` read as-is.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import re
import shutil
import threading
import time as _time
import zlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Iterator, Optional, Protocol, Sequence

from app.path_a.contracts import Bar, Trade
from app.path_a.tape import ET, session_of, to_et

logger = logging.getLogger("path_a.recorder")

KINDS = ("trades", "bars")
DAY_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,14}$")      # no "/", no "..": stays a file name
BACKEND = Path(__file__).resolve().parents[2]
FORBIDDEN_ROOTS = (BACKEND / "app", BACKEND / "tests")


# ------------------------------------------------------------------ paths

def env_tag(settings: Any) -> str:
    """'prod' | 'sandbox' | 'mock' — the same split as ``Settings.db_path_expanded``."""
    mode = str(getattr(settings, "tradier_mode", "") or "")
    return {"mock": "mock", "live": "prod", "live_dev": "sandbox",
            "live_forced": "prod"}.get(mode, "unknown")


def default_data_dir(settings: Any = None) -> Path:
    """``<dir of the configured DuckDB>/path_a/<env>/recordings`` (the data volume)."""
    if settings is None:
        from app.config import load_settings
        settings = load_settings()
    return Path(settings.db_path_expanded).parent / "path_a" / env_tag(settings) / "recordings"


def _check_root(root: Path) -> Path:
    r = root.expanduser().resolve()
    for bad in FORBIDDEN_ROOTS:
        b = bad.resolve()
        if r == b or b in r.parents:
            raise ValueError(f"recordings may not live under {b}")
    return r


def _ticker(t: str) -> str:
    s = str(t).strip().upper()
    if not TICKER_RE.match(s):
        raise ValueError(f"bad ticker {t!r}")
    if ".." in s:
        raise ValueError(f"bad ticker {t!r}")
    return s


# ------------------------------------------------------------------ (de)serialise

def trade_to_dict(t: Trade) -> dict:
    d: dict[str, Any] = {"ts": to_et(t.ts).isoformat(), "p": t.price, "s": int(t.size)}
    if t.bid is not None:
        d["b"] = t.bid
    if t.ask is not None:
        d["a"] = t.ask
    return d


def trade_from_dict(d: dict) -> Trade:
    ts = datetime.fromisoformat(d["ts"])
    to_et(ts)
    return Trade(ts=ts, price=float(d["p"]), size=int(d["s"]),
                 bid=None if d.get("b") is None else float(d["b"]),
                 ask=None if d.get("a") is None else float(d["a"]))


def bar_to_dict(b: Bar) -> dict:
    d: dict[str, Any] = {"ts": to_et(b.ts).isoformat(), "open": b.open, "high": b.high,
                         "low": b.low, "close": b.close, "volume": int(b.volume)}
    if b.vwap is not None:
        d["vwap"] = b.vwap
    return d


def bar_from_dict(d: dict) -> Bar:
    ts = datetime.fromisoformat(d["ts"])
    to_et(ts)
    return Bar(ts=ts, open=float(d["open"]), high=float(d["high"]), low=float(d["low"]),
               close=float(d["close"]), volume=int(d.get("volume") or 0),
               vwap=None if d.get("vwap") is None else float(d["vwap"]))


def _encode(rows: Iterable[dict]) -> bytes:
    return "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows).encode("utf-8")


def iter_gzip_lines(data: bytes) -> Iterator[str]:
    """Lines of a (multi-member) gzip blob. A torn / corrupt tail member (a crash
    mid-write) ends the read quietly; earlier members are kept."""
    pos = 0
    while pos < len(data):
        d = zlib.decompressobj(wbits=31)
        try:
            out = d.decompress(data[pos:])
            out += d.flush()
        except zlib.error:
            return
        if not d.eof:
            return                              # truncated member
        for line in out.decode("utf-8", errors="replace").splitlines():
            if line.strip():
                yield line
        used = len(data) - pos - len(d.unused_data)
        if used <= 0:
            return
        pos += used


def _read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in iter_gzip_lines(path.read_bytes()):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            rows.append(r)
    return rows


def _atomic_write(path: Path, payload: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "wb") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ------------------------------------------------------------------ backfill source

class TimesalesSource(Protocol):
    """Anything with Tradier ``markets/timesales`` semantics (e.g.
    ``lab.sources.tradier_bars.TradierBars``): bars 04:00 ``start`` → 20:00 ``end`` ET."""
    async def timesales(self, symbol: str, start: date, end: date,
                        interval: str) -> list[Bar]: ...


# ------------------------------------------------------------------ the recorder

@dataclass
class RecorderConfig:
    retention_days: int = 120
    max_bytes: int = 5 * 1024 ** 3
    flush_every: int = 2000                 # records per (day, ticker, kind) buffer
    usage_recheck_s: float = 300.0          # re-walk the tree at most this often


class Recorder:
    def __init__(self, root: Optional[Path | str] = None, *,
                 config: Optional[RecorderConfig] = None, settings: Any = None,
                 clock: Callable[[], float] = _time.monotonic):
        self.root = _check_root(Path(root) if root is not None else default_data_dir(settings))
        self.cfg = config or RecorderConfig()
        self._clock = clock
        self._buf: dict[tuple[str, str, str], list[dict]] = {}
        self._buf_lock = threading.Lock()
        self._file_locks: dict[tuple[str, str, str], threading.Lock] = {}
        self._usage: Optional[int] = None
        self._usage_at = -1e18
        self.dropped_cap = 0
        self.written = 0
        self.flushes = 0

    # ---------------------------------------------------------- paths

    def day_dir(self, day: date) -> Path:
        return self.root / day.isoformat()

    def path(self, ticker: str, day: date, kind: str, part: bool = False) -> Path:
        if kind not in KINDS:
            raise ValueError(kind)
        p = self.day_dir(day) / f"{_ticker(ticker)}.{kind}.jsonl.gz"
        return p.with_name(p.name + ".part") if part else p

    def _lock(self, key: tuple[str, str, str]) -> threading.Lock:
        with self._buf_lock:
            lk = self._file_locks.get(key)
            if lk is None:
                lk = self._file_locks[key] = threading.Lock()
            return lk

    # ---------------------------------------------------------- record

    def record_trade(self, ticker: str, trade: Trade) -> None:
        self._add(ticker, to_et(trade.ts).date(), "trades", trade_to_dict(trade))

    def record_bar(self, ticker: str, bar: Bar) -> None:
        self._add(ticker, to_et(bar.ts).date(), "bars", bar_to_dict(bar))

    def _add(self, ticker: str, day: date, kind: str, row: dict) -> None:
        key = (_ticker(ticker), day.isoformat(), kind)
        with self._buf_lock:
            b = self._buf.setdefault(key, [])
            b.append(row)
            full = len(b) >= self.cfg.flush_every
        if full:
            self._flush_key(key)

    def flush(self) -> int:
        """Write every buffer (one gzip member per file). Returns rows written."""
        with self._buf_lock:
            keys = [k for k, v in self._buf.items() if v]
        return sum(self._flush_key(k) for k in keys)

    async def aflush(self) -> int:
        return await asyncio.to_thread(self.flush)

    def _flush_key(self, key: tuple[str, str, str]) -> int:
        with self._lock(key):
            with self._buf_lock:
                rows = self._buf.pop(key, [])
            if not rows:
                return 0
            payload = gzip.compress(_encode(rows), compresslevel=6)
            today = date.fromisoformat(key[1])
            if not self._room_for(len(payload), keep=today):
                self.dropped_cap += len(rows)
                logger.error("Path A recorder: disk cap %d bytes reached — dropped %d %s rows "
                             "for %s", self.cfg.max_bytes, len(rows), key[2], key[0])
                return 0
            p = self.path(key[0], today, key[2], part=True)
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "ab") as f:
                f.write(payload)
                f.flush()
            self._usage = (self._usage or 0) + len(payload)
            self.written += len(rows)
            self.flushes += 1
            return len(rows)

    # ---------------------------------------------------------- disk cap / retention

    def usage_bytes(self, refresh: bool = False) -> int:
        now = self._clock()
        if refresh or self._usage is None or now - self._usage_at >= self.cfg.usage_recheck_s:
            total = 0
            if self.root.exists():
                for p in self.root.rglob("*"):
                    try:
                        if p.is_file():
                            total += p.stat().st_size
                    except OSError:
                        pass
            self._usage, self._usage_at = total, now
        return self._usage or 0

    def days(self) -> list[date]:
        if not self.root.exists():
            return []
        return sorted(date.fromisoformat(p.name) for p in self.root.iterdir()
                      if p.is_dir() and DAY_DIR.match(p.name))

    def _remove_day(self, d: date) -> None:
        p = self.day_dir(d)
        if p.parent.resolve() == self.root and DAY_DIR.match(p.name):
            shutil.rmtree(p, ignore_errors=True)

    def _room_for(self, n: int, keep: date) -> bool:
        if self.usage_bytes() + n <= self.cfg.max_bytes:
            return True
        for d in self.days():
            if d >= keep:
                break
            logger.warning("Path A recorder: over the disk cap — removing %s", d)
            self._remove_day(d)
            if self.usage_bytes(refresh=True) + n <= self.cfg.max_bytes:
                return True
        return self.usage_bytes(refresh=True) + n <= self.cfg.max_bytes

    def prune(self, today: date) -> list[date]:
        """Remove day folders older than ``retention_days`` before ``today``."""
        cut = today - timedelta(days=self.cfg.retention_days)
        gone = [d for d in self.days() if d < cut]
        for d in gone:
            self._remove_day(d)
        if gone:
            self.usage_bytes(refresh=True)
        return gone

    # ---------------------------------------------------------- finish / backfill

    def finalize_day(self, day: date) -> dict[str, int]:
        """Flush, then compact each ``.part`` (with any finished file) into the
        finished file atomically; bars deduped by minute (the later row wins), prints
        sorted by time (stable). Returns {"TICKER.kind": rows}."""
        self.flush()
        out: dict[str, int] = {}
        dd = self.day_dir(day)
        if not dd.exists():
            return out
        for part in sorted(dd.glob("*.jsonl.gz.part")):
            tk, kind = part.name.split(".")[0], part.name.split(".")[1]
            if kind not in KINDS:
                continue
            key = (tk, day.isoformat(), kind)
            with self._lock(key):
                final = self.path(tk, day, kind)
                rows = _read_rows(final) + _read_rows(part)
                rows = _merge(rows, kind)
                _atomic_write(final, gzip.compress(_encode(rows), compresslevel=9, mtime=0))
                part.unlink(missing_ok=True)
                out[f"{tk}.{kind}"] = len(rows)
        self.usage_bytes(refresh=True)
        return out

    def write_bars(self, ticker: str, day: date, bars: Sequence[Bar]) -> int:
        """Merge ``bars`` into the day's finished bars file atomically (they win a
        minute over recorded bars). Bars outside 04:00–20:00 ET of ``day`` are dropped."""
        tk = _ticker(ticker)
        key = (tk, day.isoformat(), "bars")
        keep = [b for b in bars if to_et(b.ts).date() == day and session_of(b.ts) != "closed"]
        with self._lock(key):
            with self._buf_lock:
                pending = self._buf.pop(key, [])
            final = self.path(tk, day, "bars")
            part = self.path(tk, day, "bars", part=True)
            rows = _read_rows(final) + _read_rows(part) + pending + [bar_to_dict(b) for b in keep]
            rows = _merge(rows, "bars")
            payload = gzip.compress(_encode(rows), compresslevel=9, mtime=0)
            if not self._room_for(len(payload), keep=day):
                self.dropped_cap += len(keep)
                logger.error("Path A recorder: disk cap reached — backfill of %s %s dropped",
                             tk, day)
                return 0
            final.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(final, payload)
            part.unlink(missing_ok=True)
        self.usage_bytes(refresh=True)
        return len(keep)

    async def backfill_day(self, source: TimesalesSource, tickers: Iterable[str], day: date, *,
                           rate_per_s: float = 2.0,
                           sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                           clock: Callable[[], float] = _time.monotonic) -> dict[str, Any]:
        """End-of-day 1-min timesales for ``day`` (04:00–20:00 ET), one request per
        ticker, request starts spaced ≥ 1/rate_per_s apart (≤ 2/s by default).
        Returns {ticker: bars written | "error: …"}; one ticker failing never stops
        the rest."""
        gap = 1.0 / rate_per_s if rate_per_s > 0 else 0.0
        out: dict[str, Any] = {}
        last: Optional[float] = None
        for t in dict.fromkeys(_ticker(x) for x in tickers):
            if last is not None:
                wait = gap - (clock() - last)
                if wait > 0:
                    await sleep(wait)
            last = clock()
            try:
                bars = await source.timesales(t, day, day, "1min")
                out[t] = await asyncio.to_thread(self.write_bars, t, day, bars)
            except Exception as e:
                out[t] = f"error: {type(e).__name__}: {str(e)[:120]}"
                logger.warning("Path A backfill %s %s failed: %s", t, day, out[t])
        return out

    # ---------------------------------------------------------- load

    def load_trades(self, ticker: str, day: date) -> list[Trade]:
        rows = (_read_rows(self.path(ticker, day, "trades"))
                + _read_rows(self.path(ticker, day, "trades", part=True)))
        out = []
        for r in _merge(rows, "trades"):
            try:
                out.append(trade_from_dict(r))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def load_bars(self, ticker: str, day: date) -> list[Bar]:
        rows = (_read_rows(self.path(ticker, day, "bars"))
                + _read_rows(self.path(ticker, day, "bars", part=True)))
        out = []
        for r in _merge(rows, "bars"):
            try:
                out.append(bar_from_dict(r))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def tickers(self, day: date) -> list[str]:
        dd = self.day_dir(day)
        if not dd.exists():
            return []
        return sorted({p.name.split(".")[0] for p in dd.iterdir()
                       if p.name.endswith((".jsonl.gz", ".jsonl.gz.part"))})

    def bar_file(self, ticker: str, day: date, *, prev_close: Optional[float] = None,
                 baseline_vol: Optional[dict] = None,
                 baseline_n_days: Optional[int] = None) -> dict:
        """A golden-style bar-file dict (``lab.golden`` format, interval 1min)."""
        tk = _ticker(ticker)
        doc: dict[str, Any] = {"case_id": f"{tk}-{day.strftime('%Y%m%d')}-rec", "ticker": tk,
                               "tz": "America/New_York", "interval": "1min",
                               "bars": [bar_to_dict(b) for b in self.load_bars(tk, day)]}
        if prev_close is not None:
            doc["prev_close"] = prev_close
        if baseline_vol:
            doc["baseline_vol"] = dict(baseline_vol)
            doc["baseline_n_days"] = baseline_n_days or 0
        return doc

    def status(self) -> dict:
        with self._buf_lock:
            buffered = sum(len(v) for v in self._buf.values())
        return {"root": str(self.root), "usage_bytes": self.usage_bytes(),
                "max_bytes": self.cfg.max_bytes, "retention_days": self.cfg.retention_days,
                "buffered": buffered, "written": self.written, "flushes": self.flushes,
                "dropped_cap": self.dropped_cap}


def _merge(rows: list[dict], kind: str) -> list[dict]:
    """Bars: one row per minute (the later row wins), sorted. Trades: sorted by
    time, stable (the arrival order of equal times is kept)."""
    good = [r for r in rows if isinstance(r.get("ts"), str)]

    def key(r: dict) -> datetime:
        try:
            return datetime.fromisoformat(r["ts"])
        except ValueError:
            return datetime.max.replace(tzinfo=ET)
    if kind == "bars":
        by: dict[datetime, dict] = {}
        for r in good:
            by[key(r)] = r
        return [by[k] for k in sorted(by)]
    return sorted(good, key=key)
