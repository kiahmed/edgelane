"""Stage 1 grading (spec §18.8): what we heard, when, and what the price did after.

``Grader.track(flow_item)`` follows an item that got past the filter: at +1, +3, +5,
+10, +15, +20 min after ``heard_at`` it reads the tape and fills ``FlowItem.grading``,
saving after each update:

    px0            last close before the item was heard
    px             {"1": …, "3": …, …}        price at each follow-up
    fav_pct / adv_pct  {"1": …, …}           best move for / against the direction so far, %
    max_fav_pct / max_adv_pct               the same over the whole window
    stages         {"before": {minutes: 3, move_pct, vol_x}, "at": {move_pct, vol_x}} —
                   the 3 minutes before the news minute and the news minute itself
                   (``tape.move_stages``); with ``px`` below these are the three stages
    first_move_at  first bar from published_at − 10 min with a surge + a move
    lead_s         heard_at − published_at  (how late we heard it)
    move_lead_s    heard_at − first_move_at (negative = we heard it before the move)

Direction "down" counts a fall as favourable; no direction (filter-only items) uses
"up" for fav/adv and says so (``dir_assumed``).

``summarize(rows)`` is the pure Stage 1 report over pa_listen_items rows.
"""
from __future__ import annotations

import asyncio
import logging
import statistics
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional, Sequence

from app.path_a.contracts import Bar
from app.path_a.listen.listeners.base import utcnow
from app.path_a.listen.listeners.tape import baseline_volume, move_stages
from app.path_a.listen.models import FlowItem
from app.path_a.listen.ports import TapeSource
from app.path_a.listen.settings import DEFAULTS as LISTEN_DEFAULTS, ListenSettings

log = logging.getLogger("edgelane.path_a.listen.grading")

FOLLOW_UPS_MIN: tuple[int, ...] = (1, 3, 5, 10, 15, 20)
FIRST_MOVE_LOOKBACK_MIN = 10
HEARD_FAST_S = 120.0             # §18.8: heard ≤ 2 min after the original
HIT_FAV_PCT = 1.0                # a would-trade "kept running": ≥ 1 % for by +20 …
FALSE_ALARM_FAV_PCT = 0.5        # … a false alarm: < 0.5 % for, or more against than for
PASS_HEARD_SHARE = 0.5           # "most" material items heard fast
PASS_HIT_SHARE = 0.5


def _median(xs: Sequence[float]) -> Optional[float]:
    xs = [x for x in xs if x is not None]
    return round(float(statistics.median(xs)), 3) if xs else None


def first_move_at(bars: Sequence[Bar], published_at: Optional[datetime], surge_x: float,
                  move_min_pct: float) -> Optional[datetime]:
    """The first bar from ``published_at − 10 min`` whose volume ≥ ``surge_x`` × the
    baseline before the window AND whose close moved ≥ ``move_min_pct`` vs the close
    before the window. None without a publish time / enough bars / such a bar."""
    if published_at is None:
        return None
    start = published_at - timedelta(minutes=FIRST_MOVE_LOOKBACK_MIN)
    pre = [b for b in bars if b.ts < start]
    base = baseline_volume(pre, start)
    if base is None or not pre or pre[-1].close <= 0:
        return None
    ref = pre[-1].close
    for b in bars:
        if b.ts < start:
            continue
        if b.volume >= surge_x * max(base, 1.0) and abs(b.close / ref - 1.0) * 100.0 >= move_min_pct:
            return b.ts
    return None


def excursions(bars: Sequence[Bar], since: datetime, until: datetime, px0: float,
               direction: Optional[str]) -> tuple[Optional[float], Optional[float]]:
    """(best move for, best move against) the direction over bars in [since, until], %."""
    win = [b for b in bars if since.replace(second=0, microsecond=0) <= b.ts <= until]
    if not win or px0 <= 0:
        return None, None
    hi = max(b.high for b in win)
    lo = min(b.low for b in win)
    up = (hi / px0 - 1.0) * 100.0
    down = (1.0 - lo / px0) * 100.0
    if direction == "down":
        return round(down, 3), round(up, 3)
    return round(up, 3), round(down, 3)


def price_before(bars: Sequence[Bar], at: datetime) -> Optional[float]:
    prior = [b for b in bars if b.ts + timedelta(minutes=1) <= at]
    return prior[-1].close if prior else (bars[0].open if bars else None)


def item_direction(f: FlowItem) -> Optional[str]:
    """The item's own direction: the flow's, else the verdict's, else the listener's
    (an options-flow item carries one in ``meta``). None = no direction yet."""
    for d in (f.direction, getattr(f.verdict, "direction", None),
              (f.item.meta or {}).get("direction")):
        if d in ("up", "down"):
            return d
    return None


def fill(grading: dict, f: FlowItem, bars: Sequence[Bar], now: datetime, minute: Optional[int],
         last_price: Optional[float], s: ListenSettings,
         anchor: Optional[datetime] = None) -> dict:
    """Update ``grading`` in place for a follow-up at ``minute`` (None = the initial fill).
    ``anchor`` (default heard_at) is where the follow-ups count from — an off-hours
    item held for the open is graded from its release (``held_from``)."""
    it = f.item
    anchor = anchor or it.heard_at
    direction = item_direction(f)
    if direction is None:
        grading["dir_assumed"] = "up"
    else:
        # Tracking starts at the filter step, before the verdict sets a direction —
        # a later fill must drop the early assumption (owner, 2026-12-22: NVDA's
        # downgrade showed "assumed up").
        grading.pop("dir_assumed", None)
    if anchor != it.heard_at:
        grading["held_from"] = anchor.isoformat()
    if grading.get("px0") is None:
        grading["px0"] = (price_before(bars, anchor) if anchor == it.heard_at
                          else (last_price or price_before(bars, anchor))) or last_price
    if it.published_at is not None:
        grading["lead_s"] = round((it.heard_at - it.published_at).total_seconds(), 1)
    fm = first_move_at(bars, it.published_at or it.heard_at, s.volume_surge_x, s.move_min_pct)
    if fm is not None:
        grading["first_move_at"] = fm.isoformat()
        grading["move_lead_s"] = round((it.heard_at - fm).total_seconds(), 1)
    # how much of the move was there before the news (record only; refreshed on each
    # follow-up, since the news minute's own bar is still forming at first)
    stages = move_stages(bars, it.published_at or it.heard_at, direction,
                         min_regular=int(s.min_regular_bars))
    if stages:
        grading["stages"] = stages
    if minute is None:
        return grading
    grading.setdefault("px", {})[str(minute)] = last_price
    px0 = grading.get("px0")
    if px0:
        fav, adv = excursions(bars, anchor, now, float(px0), direction)
        grading.setdefault("fav_pct", {})[str(minute)] = fav
        grading.setdefault("adv_pct", {})[str(minute)] = adv
        favs = [v for v in grading["fav_pct"].values() if v is not None]
        advs = [v for v in grading["adv_pct"].values() if v is not None]
        grading["max_fav_pct"] = max(favs) if favs else None
        grading["max_adv_pct"] = max(advs) if advs else None
    return grading


class Grader:
    def __init__(self, tape: TapeSource, store: Any, *,
                 settings: Callable[[], ListenSettings] = lambda: LISTEN_DEFAULTS,
                 clock: Callable[[], datetime] = utcnow,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 follow_ups: Sequence[int] = FOLLOW_UPS_MIN,
                 fresh_bars: Optional[Callable[[str], Awaitable[Any]]] = None):
        self.tape = tape
        # After the listening window closes the tape poller is stopped; the last items'
        # follow-ups (to +20 min) read their prices through this instead (one 1-min
        # bars read per follow-up — a price read, never an LLM).
        self._fresh_bars = fresh_bars
        self.store = store
        self._settings = settings
        self._clock = clock
        self._sleep = sleep
        self.follow_ups = tuple(follow_ups)
        self._tasks: set[asyncio.Task] = set()
        self._open: dict[asyncio.Task, FlowItem] = {}

    def track(self, f: FlowItem, start: Optional[datetime] = None) -> asyncio.Task:
        t = asyncio.create_task(self.follow(f, start), name=f"pa.grade.{f.ticker}")
        self._tasks.add(t)
        self._open[t] = f
        t.add_done_callback(self._tasks.discard)
        t.add_done_callback(lambda x: self._open.pop(x, None))
        return t

    async def _save(self, f: FlowItem) -> None:
        try:
            await self.store.save_item(f)
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a.listen grading: save failed: %s", type(e).__name__)

    async def follow(self, f: FlowItem, start: Optional[datetime] = None) -> None:
        anchor = start or f.item.heard_at
        try:
            bars = self.tape.bars(f.ticker)
            fill(f.grading, f, bars, self._clock(), None, self.tape.last_price(f.ticker),
                 self._settings(), anchor)
            await self._save(f)
            for m in self.follow_ups:
                due = anchor + timedelta(minutes=m)
                wait = (due - self._clock()).total_seconds()
                if wait > 0:
                    await self._sleep(wait)
                await self._refresh(f.ticker)
                fill(f.grading, f, self.tape.bars(f.ticker), self._clock(), m,
                     self.tape.last_price(f.ticker), self._settings(), anchor)
                await self._save(f)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a.listen grading: %s failed: %s", f.ticker, type(e).__name__)

    async def _refresh(self, ticker: str) -> None:
        if self._fresh_bars is None:
            return
        try:
            await self._fresh_bars(ticker)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a.listen grading: price read for %s failed: %s", ticker,
                        type(e).__name__)

    @property
    def open_count(self) -> int:
        return len(self._open)

    async def stop(self, status: str = "cut_off") -> None:
        # Follow-ups cut off by a stop are marked, so the report can count them
        # (review LOW 15). Saved before cancelling — a cancelled task can't save.
        # The day's closeout stops what is left with status "session_ended".
        for f in list(self._open.values()):
            f.grading["status"] = status
            await self._save(f)
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()


def _step_of(r: dict, name: str) -> dict:
    hit: dict = {}
    for st in r.get("steps") or []:
        if isinstance(st, dict) and st.get("name") == name:
            hit = st                              # the last one of that name
    return hit


def volume_watch_kind(r: dict) -> Optional[str]:
    """A volume item checked move first that ended without a reason: "not_qualified"
    (the move did not qualify, never searched) or "unexplained" (it qualified, no
    usable reason was found). None for anything else. These are not news we heard —
    they must not count as material items or as failed confirms (review batch 14)."""
    if r.get("platform") != "tape" or r.get("outcome") != "unconfirmed":
        return None
    v = _step_of(r, "verdict")
    if not (isinstance(v.get("data"), dict) and v["data"].get("move_first")):
        return None
    if v.get("ok") is True:
        return None                               # a reason was found: an ordinary item
    return "not_qualified" if v.get("ok") is None else "unexplained"


def _material(r: dict, min_materiality: float) -> bool:
    if volume_watch_kind(r) is not None:
        return False
    if r.get("outcome") in ("would_trade", "unconfirmed"):
        return True
    v = r.get("verdict") or {}
    try:
        return float(v.get("materiality") or 0) >= min_materiality and bool(v.get("relevant"))
    except (TypeError, ValueError):
        return False


def cut_by_close(r: dict) -> bool:
    """Closed "session ended" because it was heard too near the window's end to finish
    its confirm (review LOW 5) — not a failed confirm."""
    return r.get("outcome") == "unconfirmed" and any(
        isinstance(st, dict) and st.get("name") == "decision"
        and isinstance(st.get("data"), dict) and st["data"].get("cut_by_close")
        for st in r.get("steps") or [])


def summarize(rows: Sequence[dict], *, min_materiality: float = 0.6) -> dict:
    """Stage 1 report over pa_listen_items rows (§18.8 pass/fail):

    per platform: items, material items, median lead_s, share heard ≤ 120 s;
    would-trades: count, median fav/adv at +10 / +20, hits (≥ 1 % for by +20 and more
    for than against), false alarms (< 0.5 % for, or more against than for);
    pass flags: most material items heard ≤ 120 s, and most would-trades hit."""
    # The repo watch's items are not news items: they have no lead time, no confirm
    # and no trade, so they are counted on their own line and nowhere else here.
    repo_rows = [r for r in rows if isinstance(r, dict) and r.get("platform") == "github"]
    rows = [r for r in rows if not (isinstance(r, dict) and r.get("platform") == "github")]
    plat: dict[str, dict] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        p = str(r.get("platform") or "?")
        d = plat.setdefault(p, {"items": 0, "material": 0, "_lead": []})
        d["items"] += 1
        if _material(r, min_materiality):
            d["material"] += 1
            lead = (r.get("grading") or {}).get("lead_s")
            if isinstance(lead, (int, float)):
                d["_lead"].append(float(lead))
    platforms = {}
    all_lead: list[float] = []
    for p, d in sorted(plat.items()):
        lead = d.pop("_lead")
        all_lead += lead
        platforms[p] = {**d, "median_lead_s": _median(lead),
                        "heard_fast_share": (round(sum(1 for x in lead if x <= HEARD_FAST_S)
                                                   / len(lead), 3) if lead else None)}
    trades = [r for r in rows if isinstance(r, dict) and r.get("outcome") == "would_trade"]

    def at(r: dict, key: str, m: str) -> Optional[float]:
        v = ((r.get("grading") or {}).get(key) or {}).get(m)
        return float(v) if isinstance(v, (int, float)) else None

    hits = false_alarms = graded = 0
    for r in trades:
        fav, adv = at(r, "fav_pct", "20"), at(r, "adv_pct", "20")
        if fav is None or adv is None:
            continue
        graded += 1
        if fav >= HIT_FAV_PCT and fav > adv:
            hits += 1
        if fav < FALSE_ALARM_FAV_PCT or adv > fav:
            false_alarms += 1
    heard_share = (sum(1 for x in all_lead if x <= HEARD_FAST_S) / len(all_lead)
                   if all_lead else None)
    hit_share = hits / graded if graded else None
    return {
        "items": sum(1 for r in rows if isinstance(r, dict)),
        "platforms": platforms,
        # "unconfirmed" = failed confirms only; items the close cut off are apart
        # … and volume moves that never had a reason are apart too (``volume_watch``)
        "outcomes": {o: sum(1 for r in rows if isinstance(r, dict) and r.get("outcome") == o
                            and not cut_by_close(r) and volume_watch_kind(r) is None)
                     for o in ("dropped", "repeat", "weak", "unconfirmed", "would_trade",
                               "error", "pending", "routed")},
        "repo_watch": {"items": len(repo_rows),
                       **{o: sum(1 for r in repo_rows if r.get("outcome") == o)
                          for o in ("noted", "weak", "dropped", "error")}},
        "volume_watch": {k: sum(1 for r in rows if isinstance(r, dict)
                                and volume_watch_kind(r) == k)
                         for k in ("not_qualified", "unexplained")},
        # confirmed-move signals (§18.35 c): a line of their own — the items they sit
        # on are counted above as the ``unconfirmed`` items they are
        "move_signals": {
            "booked": sum(1 for r in rows if isinstance(r, dict)
                          and _step_of(r, "move_signal").get("ok") is True),
            "not_booked": sum(1 for r in rows if isinstance(r, dict)
                              and _step_of(r, "move_signal").get("ok") is False),
            "same_move": sum(1 for r in rows if isinstance(r, dict)
                             and _step_of(r, "move_signal")
                             and _step_of(r, "move_signal").get("ok") is None)},
        "cut_off_by_close": sum(1 for r in rows if isinstance(r, dict) and cut_by_close(r)),
        "cut_off": sum(1 for r in rows if isinstance(r, dict)
                       and (r.get("grading") or {}).get("status") == "cut_off"),
        "session_ended": sum(1 for r in rows if isinstance(r, dict)
                             and (r.get("grading") or {}).get("status") == "session_ended"),
        "would_trade": {
            "count": len(trades), "graded": graded, "hits": hits,
            "false_alarms": false_alarms,
            "median_fav_10": _median([at(r, "fav_pct", "10") for r in trades]),
            "median_adv_10": _median([at(r, "adv_pct", "10") for r in trades]),
            "median_fav_20": _median([at(r, "fav_pct", "20") for r in trades]),
            "median_adv_20": _median([at(r, "adv_pct", "20") for r in trades]),
        },
        "pass": {
            "heard_fast_share": round(heard_share, 3) if heard_share is not None else None,
            "heard_fast": heard_share is not None and heard_share >= PASS_HEARD_SHARE,
            "hit_share": round(hit_share, 3) if hit_share is not None else None,
            "hits": hit_share is not None and hit_share >= PASS_HIT_SHARE,
        },
        "thresholds": {"heard_fast_s": HEARD_FAST_S, "hit_fav_pct": HIT_FAV_PCT,
                       "false_alarm_fav_pct": FALSE_ALARM_FAV_PCT,
                       "pass_heard_share": PASS_HEARD_SHARE, "pass_hit_share": PASS_HIT_SHARE},
    }
