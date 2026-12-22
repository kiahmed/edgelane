"""One analyst per watched ticker (spec §18.3–§18.5). Stage 1: listen only.

``TickerAnalyst`` owns one asyncio.Queue and one task: items are processed one at a
time per ticker (the day story stays consistent), tickers run concurrently. The
confirm half of an item (it waits ``confirm_after_s``) runs as a child task so the
queue keeps moving.

Steps, each a ``models.Step`` on the item's ``FlowItem``, saved after every step:

1. **filter** (code) — empty headline → dropped; published longer ago than
   ``fresh_max_min`` → dropped (no publish time → heard_at, noted); a near-duplicate
   (normalized headline 3-shingle Jaccard ≥ ``DUP_JACCARD``) of an earlier item today →
   ``repeat`` (adds weight to that story line; no LLM). A tape item while a live story
   line already explains the move (same direction) → ``repeat``.
2. **judge** (free tier) — pass = relevant ∧ new ∧ direction ∧ |sentiment| ≥ min ∧
   materiality ≥ min. Not new → ``repeat``; else a fail → ``weak``. Relevant ∧ new adds a
   story line even when weak.
3. **verdict** (paid tier) — only after the judge passed; same rule; fail → ``weak``.
   *Tape items* skip 1-judge/2-verdict: a grounded ``why`` replaces them — no dated
   reason → ``dropped`` ("could be a fund"), else continue with that verdict.
4. **stock** — after ``confirm_after_s``: ``tape.stock_confirms``.
5. **options** — the pre-news baseline (``options.baseline(before=published/heard)``)
   vs a fresh snapshot; with no baseline, a snapshot is taken when the confirm task
   starts and compared with the one after ``confirm_after_s``. Outside regular hours
   the options market is closed → the step fails with that reason.
6. **decision** — stock ∧ options → ``would_trade`` (a text "play" only — Stage 1
   never trades; nothing here imports plays / paper / a broker); else ``unconfirmed``.

Momentum window (§18.4): a story line stays live while 1-min volume stays above the
pre-story baseline; ``momentum_quiet_min`` minutes back at/below it → spent.

The day story resets when the ET date changes. The last ``KEEP_ITEMS`` FlowItems stay in
memory for the API (``snapshot()``). A failing step → outcome ``error`` with the reason;
the task never dies.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.listen.grading import Grader
from app.path_a.listen.listeners.base import utcnow
from app.path_a.listen.listeners.tape import baseline_volume, stock_confirms
from app.path_a.listen.market import is_regular_hours, options_confirms
from app.path_a.listen.models import (FlowItem, RawItem, Step, StoryLine, Verdict, flow_id,
                                      item_row)
from app.path_a.listen.ports import JudgeLLM, OptionSnap, OptionsSource, TapeSource
from app.path_a.listen.settings import ListenSettings
from app.simmer_news import jaccard, normalize_headline, shingles

log = logging.getLogger("edgelane.path_a.listen.analyst")
ET = ZoneInfo("America/New_York")

DUP_JACCARD = 0.70
KEEP_ITEMS = 200
QUEUE_MAX = 500
RELATED_MAX = 10
TAPE_WHY_LOOKBACK_MIN = 30


def et_day(t: datetime) -> date:
    return t.astimezone(ET).date()


def passes(v: Verdict, s: ListenSettings) -> tuple[bool, str]:
    fails = []
    if not v.relevant:
        fails.append("not relevant")
    if not v.is_new:
        fails.append("not new")
    if v.direction not in ("up", "down"):
        fails.append("no clear direction")
    if abs(v.sentiment) < s.min_sentiment:
        fails.append(f"sentiment {v.sentiment:+.2f} weaker than ±{s.min_sentiment:g}")
    if v.materiality < s.min_materiality:
        fails.append(f"materiality {v.materiality:.2f} < {s.min_materiality:g}")
    if fails:
        return False, "; ".join(fails)
    return True, f"{v.direction}, sentiment {v.sentiment:+.2f}, materiality {v.materiality:.2f}"


# ---------------------------------------------------------------- day story --

@dataclass
class _Line:
    line: StoryLine
    weight: int = 1
    baseline_vol: Optional[float] = None
    quiet_since: Optional[datetime] = None


class DayStory:
    """Today's story for one ticker: the lines, and every headline heard today (for
    the near-duplicate check)."""

    def __init__(self, day: date):
        self.day = day
        self._lines: list[_Line] = []
        self._seen: list[tuple[frozenset, str]] = []    # (shingles, item id)

    @property
    def lines(self) -> list[StoryLine]:
        return [x.line for x in self._lines]

    def line_for(self, item_id: str) -> Optional[_Line]:
        return next((x for x in self._lines if x.line.item_id == item_id), None)

    def duplicate_of(self, headline: str) -> Optional[str]:
        """The id of an earlier item today this headline repeats, if any."""
        sh = shingles(normalize_headline(headline))
        if not sh:
            return None
        best, best_id = 0.0, None
        for other, iid in self._seen:
            j = jaccard(sh, other)
            if j > best:
                best, best_id = j, iid
        return best_id if best >= DUP_JACCARD else None

    def remember(self, headline: str, item_id: str) -> None:
        sh = shingles(normalize_headline(headline))
        if sh:
            self._seen.append((sh, item_id))

    def add_line(self, line: StoryLine, baseline_vol: Optional[float]) -> None:
        if self.line_for(line.item_id) is None:
            self._lines.append(_Line(line, baseline_vol=baseline_vol))

    def bump(self, item_id: str) -> Optional[_Line]:
        x = self.line_for(item_id)
        if x is not None:
            x.weight += 1
        return x

    def live_lines(self, direction: Optional[str] = None) -> list[StoryLine]:
        return [x.line for x in self._lines if x.line.live
                and (direction is None or x.line.direction == direction)]

    def update_momentum(self, bars: Sequence[Any], now: datetime, quiet_min: float) -> None:
        """A live line is spent once every 1-min bar of the last ``quiet_min`` minutes
        is at/below its pre-story baseline (no bars in that time counts as quiet)."""
        for x in self._lines:
            if not x.line.live:
                continue
            if now - x.line.at < timedelta(minutes=quiet_min):
                continue
            base = x.baseline_vol
            recent = [b for b in bars if b.ts >= now - timedelta(minutes=quiet_min)
                      and b.ts >= x.line.at - timedelta(minutes=1)]
            if base is None:
                quiet = not recent
            else:
                quiet = all(b.volume <= base for b in recent)
            if quiet:
                x.line.live = False

    def public(self) -> list[dict]:
        return [{"at": x.line.at.isoformat(), "platform": x.line.platform,
                 "gist": x.line.gist, "direction": x.line.direction,
                 "materiality": x.line.materiality, "item_id": x.line.item_id,
                 "live": x.line.live, "weight": x.weight} for x in self._lines]


# ---------------------------------------------------------------- the analyst --

@dataclass
class AnalystDeps:
    settings: Callable[[], ListenSettings]
    llm: JudgeLLM
    tape: TapeSource
    options: OptionsSource
    store: Any                                    # .save_item(FlowItem) → bool
    clock: Callable[[], datetime] = utcnow
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    grader: Optional[Grader] = None
    is_regular: Callable[[datetime], bool] = is_regular_hours
    on_update: Optional[Callable[[FlowItem], None]] = None


class TickerAnalyst:
    def __init__(self, ticker: str, company: str, deps: AnalystDeps, *,
                 keep: int = KEEP_ITEMS):
        self.ticker = ticker.upper()
        self.company = company or self.ticker
        self.d = deps
        self.queue: asyncio.Queue[RawItem] = asyncio.Queue(maxsize=QUEUE_MAX)
        self.items: deque[FlowItem] = deque(maxlen=keep)
        self.story = DayStory(et_day(deps.clock()))
        self.counters: dict[str, int] = {}
        self.dropped_full = 0
        self._task: Optional[asyncio.Task] = None
        self._children: set[asyncio.Task] = set()

    # ------------------------------------------------------------ lifecycle --

    def submit(self, item: RawItem) -> bool:
        try:
            self.queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            self.dropped_full += 1
            return False

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name=f"pa.analyst.{self.ticker}")
        return self._task

    async def stop(self) -> None:
        for f in list(self.items):                 # cut off mid-confirm (review LOW 15)
            if f.outcome == "pending" and f.step("filter") is not None:
                f.grading = {**(f.grading or {}), "status": "cut_off"}
                try:
                    await self.d.store.save_item(f)
                except Exception:                                 # noqa: BLE001
                    pass
        tasks = list(self._children) + ([self._task] if self._task else [])
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._children.clear()
        self._task = None

    async def run(self) -> None:
        while True:
            item = await self.queue.get()
            try:
                await self.process(item)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                log.warning("path_a.listen analyst %s: %s", self.ticker, type(e).__name__)
            finally:
                self.queue.task_done()

    def _spawn(self, coro: Awaitable[Any], name: str) -> asyncio.Task:
        t = asyncio.create_task(coro, name=name)
        self._children.add(t)
        t.add_done_callback(self._children.discard)
        return t

    async def drain(self) -> None:
        """Tests: wait until the queue and every child task are done."""
        await self.queue.join()
        while self._children:
            await asyncio.gather(*list(self._children), return_exceptions=True)

    # ----------------------------------------------------------------- steps --

    def _roll(self, now: datetime) -> None:
        d = et_day(now)
        if d != self.story.day:
            self.story = DayStory(d)
            self.counters = {}

    async def _saved_today(self, fid: str, now: datetime) -> bool:
        """True when the store already has this item from an earlier run today (a
        restart), so it is never judged — or billed — twice. Unknown → False."""
        fn = getattr(self.d.store, "has_item", None)
        if fn is None:
            return False
        try:
            return bool(await fn(fid))
        except Exception:                                         # noqa: BLE001
            return False

    async def _save(self, f: FlowItem) -> None:
        try:
            await self.d.store.save_item(f)
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a.listen analyst: save failed: %s", type(e).__name__)
        if self.d.on_update is not None:
            try:
                self.d.on_update(f)
            except Exception:                                     # noqa: BLE001
                pass

    def _finish(self, f: FlowItem, outcome: str) -> None:
        f.outcome = outcome
        self.counters[outcome] = self.counters.get(outcome, 0) + 1

    def _step(self, f: FlowItem, name: str, ok: Optional[bool], reason: str,
              data: Optional[dict] = None, **kw: Any) -> Step:
        st = Step(name=name, ok=ok, reason=reason[:300], at=self.d.clock(),
                  data=data or {}, **kw)
        f.steps.append(st)
        return st

    def _related(self, f: FlowItem) -> list[RawItem]:
        out = [x.item for x in reversed(self.items)
               if x is not f and x.day == f.day and x.outcome != "dropped"]
        return out[:RELATED_MAX]

    async def process(self, item: RawItem) -> FlowItem:
        now = self.d.clock()
        self._roll(now)
        s = self.d.settings()
        fid = flow_id(self.ticker, item.platform, item.item_key)
        prior = next((x for x in self.items if x.id == fid and x.day == et_day(now)), None)
        if prior is not None:
            return prior                    # already handled today (e.g. desk + router)
        if await self._saved_today(fid, now):
            self.counters["skipped_saved"] = self.counters.get("skipped_saved", 0) + 1
            return FlowItem(id=fid, ticker=self.ticker, day=et_day(now), item=item,
                            outcome="repeat")
        f = FlowItem(id=fid, ticker=self.ticker, day=et_day(now), item=item)
        self.items.append(f)
        current = "filter"
        try:
            if not self._filter(f, now, s):
                await self._save(f)
                return f
            await self._save(f)
            if self.d.grader is not None:
                self.d.grader.track(f)
            if item.platform == "tape":
                current = "verdict"
                v = await self._why(f, now)
            else:
                current = "judge"
                v = await self._judge(f, now, s)
                if v is not None:
                    current = "verdict"
                    v = await self._verdict(f, now, s)
            await self._save(f)
            if v is None:
                return f
            f.verdict, f.direction = v, v.direction
            pre: Optional[OptionSnap] = None
            since = item.published_at or item.heard_at
            if self.d.options.baseline(self.ticker, since) is None and self.d.is_regular(now):
                pre = await self.d.options.snapshot(self.ticker)
            self._spawn(self._confirm(f, v, pre), f"pa.confirm.{self.ticker}")
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self._step(f, current, False, f"{type(e).__name__}: {e}")
            self._finish(f, "error")
            await self._save(f)
        return f

    def _filter(self, f: FlowItem, now: datetime, s: ListenSettings) -> bool:
        it = f.item
        if not (it.headline or "").strip():
            self._step(f, "filter", False, "empty headline")
            self._finish(f, "dropped")
            return False
        ref = it.published_at or it.heard_at
        age_min = (now - ref).total_seconds() / 60.0
        note = "" if it.published_at else " (no publish time — heard time used)"
        data = {"age_min": round(age_min, 2)}
        if age_min > s.fresh_max_min:
            self._step(f, "filter", False,
                       f"stale: {age_min:.0f} min old > {s.fresh_max_min:g}{note}", data)
            self._finish(f, "dropped")
            self.story.remember(it.headline, f.id)
            return False
        if it.platform == "tape":
            direction = (it.meta or {}).get("direction")
            live = self.story.live_lines(direction)
            if live:
                self.story.bump(live[-1].item_id)
                self._step(f, "filter", False,
                           f"move already explained by today's story: {live[-1].gist}", data)
                self._finish(f, "repeat")
                return False
        else:
            dup = self.story.duplicate_of(it.headline)
            if dup is not None:
                line = self.story.bump(dup)
                why = f"repeat of {line.line.gist}" if line else "repeat of an earlier item today"
                self._step(f, "filter", False, why, {**data, "repeat_of": dup})
                self._finish(f, "repeat")
                self.story.remember(it.headline, f.id)
                return False
            self.story.remember(it.headline, f.id)
        self._step(f, "filter", True, f"fresh: {age_min:.1f} min old{note}", data)
        return True

    def _add_line(self, f: FlowItem, v: Verdict, now: datetime) -> None:
        bars = self.d.tape.bars(self.ticker)
        since = f.item.published_at or f.item.heard_at
        self.story.add_line(StoryLine(at=since, platform=f.item.platform, gist=v.gist,
                                      direction=v.direction, materiality=v.materiality,
                                      item_id=f.id),
                            baseline_volume(bars, since.replace(second=0, microsecond=0)))

    async def _judge(self, f: FlowItem, now: datetime, s: ListenSettings) -> Optional[Verdict]:
        v, st = await self.d.llm.judge(self.ticker, self.company, f.item, self.story.lines, now)
        st.name = "judge"
        f.steps.append(st)
        f.cost_usd += st.cost_usd or 0.0
        if v is None:
            st.ok = False
            self._finish(f, "error")
            return None
        f.verdict, f.direction = v, v.direction
        if v.relevant and v.is_new:
            self._add_line(f, v, now)
        ok, why = passes(v, s)
        st.ok, st.reason = ok, why
        if not ok:
            self._finish(f, "repeat" if (v.relevant and not v.is_new) else "weak")
            return None
        return v

    async def _verdict(self, f: FlowItem, now: datetime, s: ListenSettings) -> Optional[Verdict]:
        # The judge already added this item's own line; the paid read must see the
        # story WITHOUT it, or it reads the item as old news (review HIGH 1).
        story = [ln for ln in self.story.lines if ln.item_id != f.id]
        v, st = await self.d.llm.verdict(self.ticker, self.company, f.item, story,
                                         self._related(f), now)
        st.name = "verdict"
        f.steps.append(st)
        f.cost_usd += st.cost_usd or 0.0
        if v is None:
            st.ok = False
            self._finish(f, "error")
            return None
        f.verdict, f.direction = v, v.direction
        ok, why = passes(v, s)
        st.ok, st.reason = ok, why
        if not ok:
            self._finish(f, "weak")
            return None
        line = self.story.line_for(f.id)
        if line is not None:                       # the paid read refines the story line
            line.line.gist, line.line.direction = v.gist, v.direction
            line.line.materiality = v.materiality
        return v

    async def _why(self, f: FlowItem, now: datetime) -> Optional[Verdict]:
        since = (f.item.published_at or f.item.heard_at) - timedelta(minutes=TAPE_WHY_LOOKBACK_MIN)
        res = await self.d.llm.why(self.ticker, self.company, f.item.headline, since, now)
        st = res.step
        st.name = "verdict"
        st.data = {**(st.data or {}), "why": True, "sources": list(res.sources)[:5]}
        f.steps.append(st)
        f.cost_usd += st.cost_usd or 0.0
        v = res.verdict
        if v is None or v.direction not in ("up", "down"):
            detail = st.reason if st.ok is False and st.reason else ""
            st.ok = False
            st.reason = "no reason found (could be a fund)" + (f" — {detail}" if detail else "")
            self._finish(f, "dropped")
            return None
        st.ok = True
        st.reason = f"reason: {v.gist}"
        f.verdict, f.direction = v, v.direction
        self._add_line(f, v, now)
        return v

    async def _confirm(self, f: FlowItem, v: Verdict, pre: Optional[OptionSnap]) -> None:
        s = self.d.settings()
        current = "stock"
        try:
            due = f.item.heard_at + timedelta(seconds=s.confirm_after_s)
            wait = (due - self.d.clock()).total_seconds()
            if wait > 0:
                await self.d.sleep(wait)
            since = f.item.published_at or f.item.heard_at
            bars = self.d.tape.bars(self.ticker)
            ok_s, why_s, data_s = stock_confirms(bars, since, v.direction, s.volume_surge_x,
                                                 s.move_min_pct)
            self._step(f, "stock", ok_s, why_s, data_s)
            self.story.update_momentum(bars, self.d.clock(), s.momentum_quiet_min)
            await self._save(f)

            current = "options"
            now = self.d.clock()
            snap_now: Optional[OptionSnap] = None
            if not self.d.is_regular(now):
                ok_o, why_o, data_o = False, "options market closed (outside 09:30–16:00 ET)", {}
            else:
                base = self.d.options.baseline(self.ticker, since) or pre
                snap_now = await self.d.options.snapshot(self.ticker)
                ok_o, why_o, data_o = options_confirms(base, snap_now, v.direction)
                if base is pre and pre is not None:
                    data_o = {**data_o, "baseline": "taken when heard"}
            self._step(f, "options", ok_o, why_o, data_o)
            await self._save(f)

            current = "decision"
            if ok_s and ok_o:
                play = "long call" if v.direction == "up" else "long put"
                data: dict = {"play": play, "note": "Stage 1 — listen only, not traded"}
                if snap_now is not None:
                    legs = snap_now.calls if v.direction == "up" else snap_now.puts
                    if legs:
                        atm = min(legs, key=lambda x: abs(x.strike - snap_now.spot))
                        data.update({"expiration": snap_now.expiration, "strike": atm.strike,
                                     "symbol": atm.symbol, "mid": round(atm.mid, 2)})
                self._step(f, "decision", True, f"would trade: {play}", data)
                self._finish(f, "would_trade")
            else:
                fails = [x for x, ok in (("stock", ok_s), ("options", ok_o)) if not ok]
                self._step(f, "decision", False, "not confirmed by " + " and ".join(fails))
                self._finish(f, "unconfirmed")
            await self._save(f)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self._step(f, current, False, f"{type(e).__name__}: {e}")
            self._finish(f, "error")
            await self._save(f)

    # ------------------------------------------------------------------ API --

    def tick(self) -> None:
        """Periodic upkeep (the service calls it ~every minute): day roll + momentum."""
        now = self.d.clock()
        self._roll(now)
        self.story.update_momentum(self.d.tape.bars(self.ticker), now,
                                   self.d.settings().momentum_quiet_min)

    def snapshot(self, limit: int = KEEP_ITEMS) -> dict:
        items = list(self.items)[-limit:]
        return {"ticker": self.ticker, "company": self.company,
                "day": self.story.day.isoformat(), "story": self.story.public(),
                "items": [item_row(x) for x in reversed(items)],
                "counters": dict(self.counters), "queue": self.queue.qsize(),
                "dropped_full": self.dropped_full, "confirming": len(self._children)}
