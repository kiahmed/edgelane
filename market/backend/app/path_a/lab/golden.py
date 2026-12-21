"""Golden set — storage and deterministic labelling (spec §7.4, §10, §5A step 4).

A golden case is one real past 3 %+ move on a liquid name: ticker, ``move_start``, what
was knowable then (dated headlines only), and what the stock did next. This module is
pure: JSONL load/save for :class:`GoldenCase`, per-case bar files, and the labelling
math over ``list[Bar]``. No network, no Path B imports.

Known limits (golden_v1, built 2026-12-20)
------------------------------------------
* Headline ``event_type`` / ``direction`` / ``relevance`` / ``credibility`` come from
  keyword rules in ``sources/news.py`` — lab labels, not the production classifier.
  ``earnings`` is likely over-counted (55 of 160): earnings-season headlines that merely
  mention results match the keywords.
* Finnhub's free earnings calendar only reaches back to ~2026-11-21; earlier earnings
  days are found from headlines alone.
* The 25 ``15min`` positives are too coarse for a 10-minute tape trigger, so the
  negative set (``golden_v1_neg.jsonl``) uses 1-min and 5-min bars only.
* Only 11 "big move, no headline before it" cases arose naturally; none were
  hand-picked (the spec's Elon-type cases are still to add).

Files (under ``market/backend/tests/research/path_a/``):

* ``golden_v1.jsonl`` — one :class:`GoldenCase` per line. Datetimes are ISO-8601 with an
  offset, in ET; enums are stored by value.
* ``bars/<case_id>.json.gz`` — the bars a case was labelled from (gzipped JSON; read it
  only through :func:`load_bar_file` / :func:`load_bars`, which also accept a plain
  ``.json`` from older builds)::

      {"case_id", "ticker", "tz": "America/New_York", "interval": "1min"|"5min"|"15min",
       "prev_close", "anchor_price", "start_price", "move_start",
       "bars": [{"ts", "open", "high", "low", "close", "volume", "vwap"?}, ...],
       "baseline_vol": {"HH:MM": median volume}?, "baseline_n_days": int?}

Labelling rules (all deterministic; constants below)
---------------------------------------------------
Prices are bar **closes** unless stated, so a single bad print can't start a move. Only
bars from 04:00 to 20:00 ET are used (:func:`extended_hours_only`): Tradier also serves
thin overnight-session bars (20:00–04:00, even Sunday evenings); a move made overnight
shows up as a gap already in place at the 04:00 print.

*Move start (gap detector, :func:`find_gap_move`)* — scanning from the prior regular
close (after-hours of the prior day, then pre-market, then the session): the move
**crosses** at the first bar whose close is ≥ ``THRESHOLD_PCT`` from ``prev_close``. The
move **starts** at the bar after the last bar that was still "near" the prior close
(within ``THRESHOLD_PCT × NEAR_FRAC``); if no bar was near (the stock was already gapped
at the first print — e.g. a jump across the 20:00–04:00 hole), it starts at the first
scanned bar and the anchor is the prior close. The crossing must come within
``MAX_BUILD_MIN`` of the start when it crosses in the regular session or after-hours,
else it is a slow grind, not a news impulse, and no gap move is returned. A crossing in
**pre-market** has no build limit: pre-market prints are thin and an overnight news gap
often drifts in from 04:00, yet the move still started at the first bar off the prior
close.

*Move start (intraday detector, :func:`find_intraday_move`)* — for a move inside a
window: the first bar whose close is ≥ ``THRESHOLD_PCT`` above the lowest close (or below
the highest close) of the previous ``INTRADAY_LOOKBACK_MIN``; the move starts at the bar
after that extreme, and the extreme close is the anchor.

*Prices.* ``anchor_price`` = the pre-move price (above). ``start_price`` = the open of the
``move_start`` bar (the first price a trader could act on). ``price_at(t)`` = the close
of the last bar that has **ended** by ``t`` (bar end = start + interval).

*Labels* (:func:`label_move`):

* ``fwd_ret_pct[h]`` for h in 15m/30m/60m = ``price_at(move_start + h) / start_price − 1``
  (%, signed). ``fwd_ret_pct["close"]`` uses the **regular close of the case's trading
  day**: the same day for pre-market / regular moves, the **next** session's 16:00 close
  for an after-hours move (an earnings print at 16:05 is traded the next day).
* Impulse peak = the highest high (up) / lowest low (down) of bars starting in
  ``[move_start, move_start + IMPULSE_WINDOW_MIN)``. ``move_pct`` = |peak / anchor − 1|
  (%, always ≥ 0; ``direction`` carries the sign). ``peak_min`` = whole minutes from
  ``move_start`` to the peak bar's start.
* ``giveback_pct`` = how much of the move (anchor → peak) was handed back at
  ``price_at(peak bar end + GIVEBACK_AFTER_MIN)``, as % of the move. Negative = it kept
  going past the window's peak. ``None`` when the bars end before then.
* ``character`` — with ``retained`` = (close − anchor) / (peak − anchor), signed by the
  direction (the share of the impulse still held at the case's close):

  - ``trend_day`` if ``retained ≥ TREND_RETAINED_MIN`` and the 30-min give-back is at
    most ``TREND_GIVEBACK_MAX`` % (or unknown) — the move held or extended all day;
  - else ``impulse`` if the peak came within ``IMPULSE_PEAK_MAX_MIN`` minutes and either
    the give-back is ≥ ``IMPULSE_GIVEBACK_MIN`` % or ``retained ≤ IMPULSE_RETAINED_MAX`` —
    a sharp burst that faded;
  - else ``unclear``.

*Regime* (:func:`regime_at`, no look-ahead): QQQ's move from its last regular close
before ``move_start`` to ``price_at(move_start)`` (pre-market = the last pre-market
print): ≥ +``REGIME_BAND_PCT`` → ``up``, ≤ −``REGIME_BAND_PCT`` → ``down``, else
``none`` (:func:`regime_from_return`). The day's close-to-close label is kept in
``notes`` as ``regime_close=…`` for analysis only — it is not knowable at the decision.

*Negative cases* (:func:`find_false_breakout`, ``golden_v1_neg.jsonl``,
``source="negative"``) — stretches whose early tape looked like a breakout but did not
become a 3 % move, so a scorecard can measure false alarms. The **trigger**: the first
bar whose close is ≥ ``NEG_TRIGGER_PCT`` from the price ``NEG_WINDOW_MIN`` minutes earlier
(the open of the window's first bar = the anchor) with the window's volume ≥
``NEG_VOL_MULT`` × normal (the time-of-day baseline when given, else the same day's mean
per-bar volume over the prior 60 min). It is a negative only if, over
``NEG_FOLLOW_MIN`` minutes from the window start, the price never got ``THRESHOLD_PCT``
from the anchor in the trigger's direction. ``move_start`` = the window's first bar;
``move_pct`` / ``peak_min`` / ``giveback_pct`` / ``character`` are measured in the
**trigger's** direction (``trigger_dir=`` in ``notes``); ``direction`` is what actually
happened: the sign of ``fwd_ret_pct["60m"]`` beyond ±``NEG_DIRECTION_BAND_PCT`` %, else
``none``. ``cross=`` in ``notes`` is the trigger bar (when a tape would fire).

*No look-ahead* (:func:`validate_case`): every ``knowable`` item must carry a tz-aware
``published_at`` strictly before ``move_start``; :func:`save_cases` refuses otherwise.
"""
from __future__ import annotations

import gzip
import json
import statistics
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Literal, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.contracts import (
    Bar, Character, Direction, EventType, GoldenCase, NewsItem, Source)

ET = ZoneInfo("America/New_York")

RESEARCH_DIR = Path(__file__).resolve().parents[3] / "tests" / "research" / "path_a"
GOLDEN_V1 = RESEARCH_DIR / "golden_v1.jsonl"
GOLDEN_V1_NEG = RESEARCH_DIR / "golden_v1_neg.jsonl"
BARS_DIR = RESEARCH_DIR / "bars"

# ── labelling constants (documented in the module docstring) ─────────────────
NEG_TRIGGER_PCT = 1.5
NEG_WINDOW_MIN = 10
NEG_VOL_MULT = 2.0
NEG_FOLLOW_MIN = 60
NEG_DIRECTION_BAND_PCT = 0.5
THRESHOLD_PCT = 3.0
NEAR_FRAC = 1.0 / 3.0
MAX_BUILD_MIN = 90
INTRADAY_LOOKBACK_MIN = 60
IMPULSE_WINDOW_MIN = 60
GIVEBACK_AFTER_MIN = 30
HORIZONS_MIN = {"15m": 15, "30m": 30, "60m": 60}

TREND_RETAINED_MIN = 0.90
TREND_GIVEBACK_MAX = 35.0
IMPULSE_PEAK_MAX_MIN = 30
IMPULSE_GIVEBACK_MIN = 40.0
IMPULSE_RETAINED_MAX = 0.50

REGIME_BAND_PCT = 0.4

REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)

Session = Literal["premarket", "regular", "after"]


# ═════════════════════════════════════════════════════════════════════════════
# Time helpers
# ═════════════════════════════════════════════════════════════════════════════

def to_et(dt: datetime) -> datetime:
    """Tz-aware → ET. A naive datetime is refused (the golden set never guesses a zone)."""
    if dt.tzinfo is None:
        raise ValueError(f"naive datetime not allowed: {dt!r}")
    return dt.astimezone(ET)


def parse_dt(raw: Optional[str]) -> Optional[datetime]:
    if raw is None or raw == "":
        return None
    return to_et(datetime.fromisoformat(str(raw)))


def fmt_dt(dt: Optional[datetime]) -> Optional[str]:
    return None if dt is None else to_et(dt).isoformat()


def session_of(ts: datetime) -> Session:
    """Pre-market before 09:30 ET, regular until 16:00, after-hours from 16:00."""
    t = to_et(ts).time()
    if t < REGULAR_OPEN:
        return "premarket"
    if t < REGULAR_CLOSE:
        return "regular"
    return "after"


def in_extended_hours(ts: datetime) -> bool:
    """04:00 ≤ ET time < 20:00 on a weekday (pre-market, regular, after-hours)."""
    t = to_et(ts)
    return t.weekday() < 5 and time(4, 0) <= t.time() < time(20, 0)


def extended_hours_only(bars: Iterable[Bar]) -> list[Bar]:
    """Drop overnight-session bars (20:00–04:00 ET and weekends)."""
    return [b for b in bars if in_extended_hours(b.ts)]


def regular_close_at(day) -> datetime:
    """16:00 ET on ``day`` (a ``date``)."""
    return datetime.combine(day, REGULAR_CLOSE, tzinfo=ET)


def infer_interval_min(bars: Sequence[Bar]) -> int:
    """Smallest positive gap between consecutive bar starts, in minutes (≥ 1)."""
    best: Optional[float] = None
    for a, b in zip(bars, bars[1:]):
        d = (b.ts - a.ts).total_seconds() / 60.0
        if d > 0 and (best is None or d < best):
            best = d
    return max(1, int(round(best))) if best else 1


# ═════════════════════════════════════════════════════════════════════════════
# Serialisation — GoldenCase JSONL
# ═════════════════════════════════════════════════════════════════════════════

def _source_to_dict(s: Source) -> dict:
    return {"url": s.url, "publisher": s.publisher, "published_at": fmt_dt(s.published_at),
            "quote": s.quote, "verified": bool(s.verified)}


def _source_from_dict(d: dict) -> Source:
    return Source(url=d.get("url", ""), publisher=d.get("publisher", ""),
                  published_at=parse_dt(d.get("published_at")), quote=d.get("quote", ""),
                  verified=bool(d.get("verified", False)))


def news_to_dict(n: NewsItem) -> dict:
    return {"ticker": n.ticker, "event_type": n.event_type.value, "headline": n.headline,
            "published_at": fmt_dt(n.published_at), "direction": n.direction,
            "relevance": n.relevance, "novelty": n.novelty, "credibility": n.credibility,
            "sources": [_source_to_dict(s) for s in n.sources], "origin": n.origin}


def news_from_dict(d: dict) -> NewsItem:
    return NewsItem(ticker=d["ticker"], event_type=EventType(d["event_type"]),
                    headline=d["headline"], published_at=parse_dt(d.get("published_at")),
                    direction=d.get("direction", "none"),
                    relevance=float(d.get("relevance", 0.0)),
                    novelty=float(d.get("novelty", 0.0)),
                    credibility=float(d.get("credibility", 0.0)),
                    sources=[_source_from_dict(s) for s in d.get("sources") or []],
                    origin=d.get("origin", "golden"))


def case_to_dict(c: GoldenCase) -> dict:
    return {
        "case_id": c.case_id, "ticker": c.ticker, "move_start": fmt_dt(c.move_start),
        "session": c.session, "direction": c.direction, "move_pct": c.move_pct,
        "knowable": [news_to_dict(n) for n in c.knowable],
        "fwd_ret_pct": dict(c.fwd_ret_pct), "peak_min": c.peak_min,
        "giveback_pct": c.giveback_pct, "character": c.character,
        "event_type": c.event_type.value if isinstance(c.event_type, Enum) else c.event_type,
        "regime": c.regime, "source": c.source, "notes": c.notes,
    }


def case_from_dict(d: dict) -> GoldenCase:
    return GoldenCase(
        case_id=d["case_id"], ticker=d["ticker"], move_start=parse_dt(d["move_start"]),
        session=d["session"], direction=d["direction"], move_pct=float(d["move_pct"]),
        knowable=[news_from_dict(n) for n in d.get("knowable") or []],
        fwd_ret_pct={k: float(v) for k, v in (d.get("fwd_ret_pct") or {}).items()},
        peak_min=d.get("peak_min"), giveback_pct=d.get("giveback_pct"),
        character=d["character"], event_type=EventType(d["event_type"]),
        regime=d.get("regime"), source=d.get("source", ""), notes=d.get("notes", ""))


def validate_case(c: GoldenCase) -> None:
    """The no-look-ahead rule (spec §7.3/§7.4): every knowable item is dated, tz-aware,
    and published strictly before ``move_start``. Raises ``ValueError``."""
    if c.move_start.tzinfo is None:
        raise ValueError(f"{c.case_id}: move_start is naive")
    for n in c.knowable:
        if n.published_at is None:
            raise ValueError(f"{c.case_id}: knowable item without published_at: {n.headline!r}")
        if n.published_at.tzinfo is None:
            raise ValueError(f"{c.case_id}: knowable item with naive published_at")
        if not n.published_at < c.move_start:
            raise ValueError(f"{c.case_id}: knowable item at {n.published_at.isoformat()} "
                             f"is not before move_start {c.move_start.isoformat()}")
    if c.direction not in ("up", "down", "none"):
        raise ValueError(f"{c.case_id}: bad direction {c.direction!r}")
    if c.character not in ("impulse", "trend_day", "unclear"):
        raise ValueError(f"{c.case_id}: bad character {c.character!r}")


def dumps_case(c: GoldenCase) -> str:
    return json.dumps(case_to_dict(c), sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))


def save_cases(cases: Iterable[GoldenCase], path: Path | str = GOLDEN_V1) -> int:
    """Write cases as JSONL, ordered by (move_start, case_id). Validates each case
    first (no look-ahead). Returns the count written."""
    rows = sorted(cases, key=lambda c: (c.move_start, c.case_id))
    for c in rows:
        validate_case(c)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8", newline="\n") as f:
        for c in rows:
            f.write(dumps_case(c) + "\n")
    return len(rows)


def load_golden(include_negative: bool = True) -> list[GoldenCase]:
    """Positives (``GOLDEN_V1``) plus, by default, negatives (``GOLDEN_V1_NEG``,
    ``source="negative"``) when that file exists — what a false-alarm rate needs."""
    out = load_cases(GOLDEN_V1)
    if include_negative and GOLDEN_V1_NEG.exists():
        out += load_cases(GOLDEN_V1_NEG)
    return sorted(out, key=lambda c: (c.move_start, c.case_id))


def is_negative(case: GoldenCase) -> bool:
    return case.source == "negative"


def load_cases(path: Path | str | None = None) -> list[GoldenCase]:
    """Read a golden JSONL file (default ``GOLDEN_V1``). Blank lines are skipped."""
    p = Path(path) if path is not None else GOLDEN_V1
    out: list[GoldenCase] = []
    with p.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(case_from_dict(json.loads(line)))
    return out


# ═════════════════════════════════════════════════════════════════════════════
# Serialisation — bar files
# ═════════════════════════════════════════════════════════════════════════════

def _r(x: Optional[float], nd: int = 4) -> Optional[float]:
    return None if x is None else round(float(x), nd)


def bar_to_dict(b: Bar) -> dict:
    d = {"ts": fmt_dt(b.ts), "open": _r(b.open), "high": _r(b.high), "low": _r(b.low),
         "close": _r(b.close), "volume": int(b.volume)}
    if b.vwap is not None:
        d["vwap"] = _r(b.vwap)
    return d


def bar_from_dict(d: dict) -> Bar:
    return Bar(ts=parse_dt(d["ts"]), open=float(d["open"]), high=float(d["high"]),
               low=float(d["low"]), close=float(d["close"]), volume=int(d.get("volume") or 0),
               vwap=None if d.get("vwap") is None else float(d["vwap"]))


def bar_file_path(case_id: str, bars_dir: Path | str = BARS_DIR) -> Optional[Path]:
    """The case's bar file on disk — ``<id>.json.gz`` (current) or ``<id>.json`` (older
    builds) — or ``None`` when there is neither."""
    for name in (f"{case_id}.json.gz", f"{case_id}.json"):
        p = Path(bars_dir) / name
        if p.exists():
            return p
    return None


def save_bar_file(case_id: str, ticker: str, bars: Sequence[Bar], interval: str,
                  meta: Optional[dict] = None, bars_dir: Path | str = BARS_DIR) -> Path:
    """Write ``bars/<case_id>.json.gz`` (gzipped compact JSON, ascending bars; gzip
    ``mtime=0`` so a rebuild is byte-identical) and remove a plain ``.json`` twin."""
    doc: dict[str, Any] = {"case_id": case_id, "ticker": ticker, "tz": "America/New_York",
                           "interval": interval}
    doc.update(meta or {})
    doc["bars"] = [bar_to_dict(b) for b in sorted(bars, key=lambda b: b.ts)]
    p = Path(bars_dir) / f"{case_id}.json.gz"
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    p.write_bytes(gzip.compress(raw, compresslevel=9, mtime=0))
    (Path(bars_dir) / f"{case_id}.json").unlink(missing_ok=True)
    return p


def load_bar_file(case_id: str, bars_dir: Path | str = BARS_DIR) -> dict:
    """The raw bar-file dict (with ``interval``, ``prev_close``, ``baseline_vol`` …).
    Reads ``.json.gz`` or plain ``.json``; the only supported way to read bar files.
    Raises ``FileNotFoundError`` when the case has none."""
    p = bar_file_path(case_id, bars_dir)
    if p is None:
        raise FileNotFoundError(f"no bar file for {case_id} in {bars_dir}")
    data = p.read_bytes()
    if p.suffix == ".gz":
        data = gzip.decompress(data)
    return json.loads(data.decode("utf-8"))


def load_bars(case_id: str, bars_dir: Path | str = BARS_DIR) -> list[Bar]:
    """A case's bars as :class:`Bar` (ET, ascending)."""
    return [bar_from_dict(d) for d in load_bar_file(case_id, bars_dir)["bars"]]


def baseline_volume(prior_days: Sequence[Sequence[Bar]]) -> dict[str, int]:
    """Per time-of-day (``HH:MM``) median volume over prior sessions' bars (§5B)."""
    by_min: dict[str, list[int]] = {}
    for day in prior_days:
        for b in day:
            by_min.setdefault(to_et(b.ts).strftime("%H:%M"), []).append(int(b.volume))
    return {k: int(statistics.median(v)) for k, v in sorted(by_min.items())}


# ═════════════════════════════════════════════════════════════════════════════
# Labelling — pure functions over list[Bar]
# ═════════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Move:
    """A detected move (docstring rules)."""
    move_start: datetime
    direction: Direction
    anchor_price: float
    start_price: float
    cross_ts: datetime
    kind: Literal["gap", "intraday", "trigger"]


@dataclass(frozen=True)
class Labels:
    move_pct: float
    fwd_ret_pct: dict[str, float]
    peak_min: Optional[int]
    giveback_pct: Optional[float]
    character: Character
    retained: Optional[float]
    peak_price: float


def _pct(a: float, b: float) -> float:
    """(a / b − 1) × 100."""
    return (a / b - 1.0) * 100.0


def _in_window(bars: Sequence[Bar], start: Optional[datetime], end: Optional[datetime]) -> list[Bar]:
    return [b for b in bars if (start is None or b.ts >= start) and (end is None or b.ts < end)]


def price_at(bars: Sequence[Bar], t: datetime, interval_min: int) -> Optional[float]:
    """Close of the last bar that has ended by ``t`` (bar end = ts + interval)."""
    step = timedelta(minutes=interval_min)
    px: Optional[float] = None
    for b in bars:
        if b.ts + step <= t:
            px = b.close
        else:
            break
    return px


def find_gap_move(bars: Sequence[Bar], prev_close: float, *,
                  scan_from: Optional[datetime] = None, scan_to: Optional[datetime] = None,
                  threshold_pct: float = THRESHOLD_PCT,
                  max_build_min: int = MAX_BUILD_MIN) -> Optional[Move]:
    """First ≥ ``threshold_pct`` move vs the prior regular close (docstring rule).
    ``None`` when no bar crosses, or a regular/after-hours crossing built slower than
    ``max_build_min``."""
    if prev_close <= 0:
        return None
    scan = _in_window(sorted(bars, key=lambda b: b.ts), scan_from, scan_to)
    near_band = threshold_pct * NEAR_FRAC
    last_near: Optional[int] = None
    for i, b in enumerate(scan):
        r = _pct(b.close, prev_close)
        if abs(r) < near_band:
            last_near = i
            continue
        if abs(r) >= threshold_pct:
            start_idx = last_near + 1 if last_near is not None else 0
            anchor = scan[last_near].close if last_near is not None else prev_close
            start = scan[start_idx]
            if session_of(b.ts) != "premarket" and \
                    (b.ts - start.ts) > timedelta(minutes=max_build_min):
                return None
            return Move(move_start=start.ts, direction="up" if r > 0 else "down",
                        anchor_price=anchor, start_price=start.open, cross_ts=b.ts, kind="gap")
    return None


def find_intraday_move(bars: Sequence[Bar], *, scan_from: Optional[datetime] = None,
                       scan_to: Optional[datetime] = None,
                       threshold_pct: float = THRESHOLD_PCT,
                       lookback_min: int = INTRADAY_LOOKBACK_MIN) -> Optional[Move]:
    """First ≥ ``threshold_pct`` move off the extreme close of the prior
    ``lookback_min`` minutes, inside the scan window (docstring rule)."""
    scan = _in_window(sorted(bars, key=lambda b: b.ts), scan_from, scan_to)
    look = timedelta(minutes=lookback_min)
    for i, b in enumerate(scan):
        lo_i = hi_i = None
        for j in range(i - 1, -1, -1):
            if scan[j].ts < b.ts - look:
                break
            if lo_i is None or scan[j].close < scan[lo_i].close:
                lo_i = j
            if hi_i is None or scan[j].close > scan[hi_i].close:
                hi_i = j
        if lo_i is None:
            continue
        up = _pct(b.close, scan[lo_i].close)
        dn = _pct(b.close, scan[hi_i].close)
        if up >= threshold_pct or dn <= -threshold_pct:
            ext = lo_i if up >= threshold_pct else hi_i
            start = scan[ext + 1]
            return Move(move_start=start.ts, direction="up" if up >= threshold_pct else "down",
                        anchor_price=scan[ext].close, start_price=start.open,
                        cross_ts=b.ts, kind="intraday")
    return None


def find_false_breakout(bars: Sequence[Bar], *, scan_from: Optional[datetime] = None,
                        scan_to: Optional[datetime] = None,
                        baseline_vol: Optional[dict[str, float]] = None,
                        interval_min: Optional[int] = None,
                        trigger_pct: float = NEG_TRIGGER_PCT,
                        window_min: int = NEG_WINDOW_MIN, vol_mult: float = NEG_VOL_MULT,
                        follow_pct: float = THRESHOLD_PCT,
                        follow_min: int = NEG_FOLLOW_MIN) -> Optional[Move]:
    """The first breakout-looking trigger in the scan window (docstring rule). Returns it
    as a ``kind="trigger"`` :class:`Move` when it did **not** follow through, ``None``
    when there was no trigger or the first trigger became a real ≥ ``follow_pct`` move."""
    bars = sorted(bars, key=lambda b: b.ts)
    iv = interval_min or infer_interval_min(bars)
    n_win = max(1, window_min // iv)
    idx = [i for i, b in enumerate(bars) if (scan_from is None or b.ts >= scan_from)
           and (scan_to is None or b.ts < scan_to)]
    for i in idx:
        j = i - n_win + 1
        if j < 0 or (scan_from is not None and bars[j].ts < scan_from):
            continue
        win = bars[j:i + 1]
        if (win[-1].ts - win[0].ts) > timedelta(minutes=window_min - iv) or \
                win[0].ts.date() != win[-1].ts.date():
            continue                              # a hole in the prints, not 10 minutes
        anchor = win[0].open
        r = _pct(bars[i].close, anchor)
        if abs(r) < trigger_pct:
            continue
        vol = sum(b.volume for b in win)
        normal: Optional[float] = None
        if baseline_vol:
            keys = [to_et(b.ts).strftime("%H:%M") for b in win]
            if all(k in baseline_vol for k in keys):
                normal = float(sum(baseline_vol[k] for k in keys))
        if normal is None:
            prior = [b for b in bars[:j] if b.ts >= win[0].ts - timedelta(minutes=60)
                     and b.ts.date() == win[0].ts.date()]
            if len(prior) < max(3, n_win):
                continue
            normal = sum(b.volume for b in prior) / len(prior) * len(win)
        if normal <= 0 or vol < vol_mult * normal:
            continue
        up = r > 0
        follow = [b for b in bars if win[0].ts <= b.ts < win[0].ts + timedelta(minutes=follow_min)]
        best = max(b.high for b in follow) if up else min(b.low for b in follow)
        if abs(_pct(best, anchor)) >= follow_pct:
            return None                           # it became a real move
        return Move(move_start=win[0].ts, direction="up" if up else "down",
                    anchor_price=anchor, start_price=win[0].open, cross_ts=bars[i].ts,
                    kind="trigger")
    return None


def actual_direction(fwd_ret_pct: dict[str, float], horizon: str = "60m",
                     band: float = NEG_DIRECTION_BAND_PCT) -> Direction:
    """What the stock actually did by ``horizon`` (negative cases)."""
    r = fwd_ret_pct.get(horizon)
    if r is None or abs(r) < band:
        return "none"
    return "up" if r > 0 else "down"


def classify_character(move_pct: float, retained: Optional[float],
                       giveback_pct: Optional[float], peak_min: Optional[int]) -> Character:
    """The documented character rule (module docstring, spec §5A step 4)."""
    if retained is None or move_pct <= 0:
        return "unclear"
    if retained >= TREND_RETAINED_MIN and (giveback_pct is None
                                           or giveback_pct <= TREND_GIVEBACK_MAX):
        return "trend_day"
    if peak_min is not None and peak_min <= IMPULSE_PEAK_MAX_MIN and (
            (giveback_pct is not None and giveback_pct >= IMPULSE_GIVEBACK_MIN)
            or retained <= IMPULSE_RETAINED_MAX):
        return "impulse"
    return "unclear"


def label_move(bars: Sequence[Bar], move: Move, close_ts: datetime,
               interval_min: Optional[int] = None) -> Labels:
    """Forward returns, impulse peak, give-back and character for one move."""
    bars = sorted(bars, key=lambda b: b.ts)
    iv = interval_min or infer_interval_min(bars)
    t0 = move.move_start
    sp = move.start_price
    sign = 1.0 if move.direction == "up" else -1.0

    fwd: dict[str, float] = {}
    for key, mins in HORIZONS_MIN.items():
        px = price_at(bars, t0 + timedelta(minutes=mins), iv)
        if px is not None:
            fwd[key] = round(_pct(px, sp), 3)
    close_px = price_at(bars, close_ts, iv)
    if close_px is not None and close_ts > t0:
        fwd["close"] = round(_pct(close_px, sp), 3)

    window = _in_window(bars, t0, t0 + timedelta(minutes=IMPULSE_WINDOW_MIN))
    if not window:
        raise ValueError("no bars in the impulse window")
    peak_bar = max(window, key=lambda b: b.high) if sign > 0 else min(window, key=lambda b: b.low)
    peak = peak_bar.high if sign > 0 else peak_bar.low
    move_pct = abs(_pct(peak, move.anchor_price))
    peak_min = int((peak_bar.ts - t0).total_seconds() // 60)
    span = peak - move.anchor_price

    giveback: Optional[float] = None
    gb_t = peak_bar.ts + timedelta(minutes=iv + GIVEBACK_AFTER_MIN)
    if span != 0 and bars[-1].ts + timedelta(minutes=iv) >= gb_t:
        p30 = price_at(bars, gb_t, iv)
        if p30 is not None:
            giveback = round((peak - p30) / span * 100.0, 2)

    retained: Optional[float] = None
    if close_px is not None and span != 0 and close_ts > t0:
        retained = round((close_px - move.anchor_price) / span, 3)

    character = classify_character(move_pct, retained, giveback, peak_min)
    return Labels(move_pct=round(move_pct, 3), fwd_ret_pct=fwd, peak_min=peak_min,
                  giveback_pct=giveback, character=character, retained=retained,
                  peak_price=peak)


def regime_from_return(ret_pct: Optional[float], band: float = REGIME_BAND_PCT) -> Optional[Direction]:
    """QQQ's day return → ``up`` / ``down`` / ``none`` (``None`` when unknown)."""
    if ret_pct is None:
        return None
    if ret_pct >= band:
        return "up"
    if ret_pct <= -band:
        return "down"
    return "none"


def regime_at(qqq_bars: Sequence[Bar], qqq_prev_close: Optional[float],
              prev_close_ts: datetime, move_start: datetime,
              interval_min: Optional[int] = None,
              band: float = REGIME_BAND_PCT) -> Optional[Direction]:
    """Market direction knowable at ``move_start``: QQQ's last completed bar vs its last
    regular close before ``move_start`` (``qqq_prev_close``, struck at ``prev_close_ts``).
    No QQQ print since that close counts as flat. ``None`` when QQQ data is missing."""
    if not qqq_prev_close or not qqq_bars:
        return None
    bars = sorted(qqq_bars, key=lambda b: b.ts)
    iv = interval_min or infer_interval_min(bars)
    step = timedelta(minutes=iv)
    done = [b for b in bars if b.ts + step <= move_start]
    if not done:
        return None
    last = done[-1]
    ret = _pct(last.close, qqq_prev_close) if last.ts + step > prev_close_ts else 0.0
    return regime_from_return(ret, band)


def knowable_before(items: Iterable[NewsItem], move_start: datetime) -> list[NewsItem]:
    """Only dated items published strictly before ``move_start`` (no look-ahead)."""
    return [n for n in items
            if n.published_at is not None and n.published_at.tzinfo is not None
            and n.published_at < move_start]


def case_prices(case: GoldenCase) -> dict[str, float]:
    """``prev_close`` / ``anchor`` / ``start`` parsed from a built case's ``notes``
    (``key=value; …``). ``move_pct`` is measured from ``anchor``; ``fwd_ret_pct`` from
    ``start``. Missing keys are simply absent."""
    out: dict[str, float] = {}
    for part in (case.notes or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k in ("prev_close", "anchor", "start"):
            try:
                out[k] = float(v)
            except ValueError:
                pass
    return out


def trigger_direction(case: GoldenCase) -> Direction:
    """The direction the move was *measured* in: ``direction`` for a positive case, the
    breakout's ``trigger_dir`` for a negative one (whose ``direction`` is what actually
    happened afterwards)."""
    for part in (case.notes or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == "trigger_dir" and v in ("up", "down"):
            return v  # type: ignore[return-value]
    return case.direction


def held_fraction(case: GoldenCase, horizon: str = "60m") -> Optional[float]:
    """Share of the impulse (anchor → peak) still held at ``horizon``, signed by the
    measured direction (:func:`trigger_direction`): 1 = at the peak, 0 = back at the
    anchor. ``None`` if unknown."""
    px = case_prices(case)
    r = case.fwd_ret_pct.get(horizon)
    if r is None or "anchor" not in px or "start" not in px or case.move_pct <= 0:
        return None
    sign = 1.0 if trigger_direction(case) == "up" else -1.0
    price = px["start"] * (1 + r / 100.0)
    return round(sign * _pct(price, px["anchor"]) / case.move_pct, 3)


def make_case_id(ticker: str, move_start: datetime, negative: bool = False) -> str:
    """Deterministic id: ``TICKER-YYYYMMDD-HHMM`` (ET), ``…-N`` for a negative case."""
    t = to_et(move_start)
    return f"{ticker.upper()}-{t:%Y%m%d}-{t:%H%M}" + ("-N" if negative else "")
