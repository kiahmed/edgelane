"""One analyst per watched ticker (spec §18.3–§18.5). Stage 1: listen only.

``TickerAnalyst`` owns one asyncio.Queue and one task: items are processed one at a
time per ticker (the day story stays consistent), tickers run concurrently. The
confirm half of an item (early fire: it watches up to ``confirm_window_s``) runs as a
child task so the queue keeps moving.

Steps, each a ``models.Step`` on the item's ``FlowItem``, saved after every step:

1. **filter** (code) — empty headline → dropped; published longer ago than
   ``fresh_max_min`` → dropped (no publish time → heard_at, noted); a near-duplicate
   (normalized headline 3-shingle Jaccard ≥ ``DUP_JACCARD``) of an earlier item today →
   ``repeat`` (adds weight to that story line; no LLM). A tape item while a live story
   line already explains the move (same direction) → ``repeat``.
2. **verdict** — the ONE LLM read (owner, 2026-12-24; until then a free "judge" screened
   each item and a paid "verdict" re-read the ones that passed). The cheapest Gemini model
   (``llm.read_model``) sees the item, the day's story and the other items heard today.
   Pass = relevant ∧ new ∧ direction ∧ |sentiment| ≥ min ∧ materiality ≥ min. Not new →
   ``repeat``; else a fail → ``weak``. Relevant ∧ new adds a story line even when weak.
   Old rows keep their ``judge`` step. Without Gemini (``llm.one_read`` False) the two
   reads remain: the free models screen, the paid tier re-reads what passed.
3. *Tape items* skip the read: a grounded ``why`` replaces it — no dated
   reason → ``dropped`` ("could be a fund"), else continue with that verdict.
4. **stock** + 5. **options** — early fire (owner, 2026-12-22; review batch 4 HIGH 1):
   checked right after the verdict, then every ``confirm_every_s`` until
   ``confirm_window_s`` after the item was heard. EVERY pass re-reads the stock and —
   once the stock confirms, in regular hours — the options (``snapshot_shared``: one
   Tradier read per ticker per minute at most), and the watch ends at the first pass
   that reaches a tier or at the deadline (a weak first pass no longer ends it). An
   options contradiction is re-checked on the next pass before it is final.
   ``data.confirm_s`` = seconds from heard to the deciding pass; ``data.passes`` = the
   last passes, compact. Options: the pre-news baseline
   (``options.baseline(before=published/heard)``) vs a fresh snapshot (no baseline →
   the one taken when the item passed the verdict, or on the first regular pass).
   Outside regular hours the options market is closed → neutral (``ok`` None).
6. **decision** — tiers (``data.tier``), outcome ``would_trade`` / ``unconfirmed``:
   ``strong`` = stock ∧ options confirm; ``stock_only`` = a *big* stock confirm
   (``tape.big_confirm``: volume AND move on finished bars, holding on a second bar,
   share + dollar floors, same-session baseline, stricter premarket thresholds) with
   options neutral / closed / unavailable — options then only pick the entry;
   ``flow_lead`` = an options-first item whose stock then broke its way. Options
   contradicting (twice) or a weak stock confirm with neutral options →
   ``unconfirmed``. A second would-trade for the same ticker + direction within
   ``same_move_min`` → outcome ``repeat``, linked (``data.same_move_of``). Text only —
   Stage 1 never trades; nothing here imports plays / paper / a broker.

**Listening window, no overnight holds** (owner, 2026-12-22): items are heard only
inside ``listen_start`` → ``listen_end`` ET on trading days (``deps.in_window``); one
that reaches the analyst outside it is not heard (counted ``outside_window``, never
judged or saved). The window lies inside the hours the 1-min bars exist, so the old
off-hours hold ("pending_open": wait for 04:00) is gone from the flow; an item that
somehow passes its verdict while the market is shut is closed ``unconfirmed``
("session ended"). Old saved holds are closed by the service (``close_stale``).
``reset_day()`` clears everything the day built (the service's closeout).

*Volume items* (the tape ear) run **move first, reason second** (owner, 2026-12-22):
the ``verdict`` step waits (``ok`` None, ``data.move_first``) while the stock / options
check runs in the move's own direction. Only a move that reaches a tier (``strong`` or
``stock_only``) has the web searched for the news behind it (``_reason``), and it counts
only when a reason is found, points the way the stock moved and passes the same bar as
any news (``passes``); the stock is then re-checked once, since the search took time. A
move that does not qualify is never searched ("not searched: the move did not qualify").
A reason that points neither way is a reason (``fail`` "no_direction"), not "none".
A qualifying move with no reason ends ``unconfirmed`` with ``decision.data.unexplained``.
It is never a signal. When both the stock and the options confirmed it (``strong``) and
the search ran and found nothing, it books a TEST trade (``deps.on_unexplained`` — the
listeners' own test ledger, no user's account; step ``test``; owner, 2026-12-24) so the
results show what the "needs a public reason" rule keeps out. One per move
(``same_move_min``); switch ``paper_test_unexplained``.
After the last time a trade can open today (``deps.after_cutoff`` — the trader's
``booking_cutoff``) a volume or options item is recorded and not analysed.

*Options items* (the reverse ear, ``listeners/options_flow``) start with
a grounded ``why`` (its own small daily budget, ``flow_why_daily``); with no public
reason — or not searched (budget / cost cap / LLM error, recorded as such) — they are
still watched for ``confirm_window_s`` — a stock break in the flow's direction →
``flow_lead``.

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
from app.path_a.listen.budget import CONFIRM_MAX_AGE_S, NOW, fresh as data_age, priority
from app.path_a.listen.hours import DEFAULT_HOURS, options_gate
from app.path_a.listen.listeners.base import utcnow
from app.path_a.listen.listeners.tape import (ET as TAPE_ET, REG_CLOSE_T, REG_OPEN_T,
                                              big_confirm,
                                              is_regular_bar, session_baseline,
                                              stock_confirms)
from app.path_a.listen.market import (is_regular_hours, options_confirms, options_contradicts,
                                      pick_entry)
from app.path_a.listen.llm import CURRENT_ITEM
from app.path_a.listen.models import (FlowItem, RawItem, Step, StoryLine, Verdict, flow_id,
                                      item_row)
from app.path_a.listen.ports import JudgeLLM, OptionSnap, OptionsSource, TapeSource
from app.path_a.listen.settings import ListenSettings, big_thresholds
from app.path_a.listen.trader import MOVE_TIER, TEST_TIER
from app.path_a.listen.trial import Trials

NO_REASON_FOUND = "no reason found (could be a fund)"   # the search ran and found nothing
from app.simmer_news import jaccard, normalize_headline, shingles

log = logging.getLogger("edgelane.path_a.listen.analyst")
ET = ZoneInfo("America/New_York")

DUP_JACCARD = 0.70
KEEP_ITEMS = 200
QUEUE_MAX = 500
RELATED_MAX = 10
TAPE_WHY_LOOKBACK_MIN = 30
QUIET_X = 1.5                       # momentum: bars below this × baseline = quiet
PASSES_KEPT = 12
#: Items that come from the tape / the options-first ear (no text to judge): a grounded
#: "why" replaces judge + verdict.
MARKET_ITEMS = frozenset({"tape", "options"})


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
    baseline_regular: Optional[bool] = None       # the session the baseline came from


class DayStory:
    """Today's story for one ticker: the lines, and every headline heard today (for
    the near-duplicate check)."""

    def __init__(self, day: date):
        self.day = day
        self._lines: list[_Line] = []
        self._seen: list[tuple[frozenset, str]] = []    # (shingles, item id)
        self._replies: dict[str, str] = {}              # desk.reply_key → item id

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

    def reply_dup(self, key: str) -> Optional[str]:
        """The id of an earlier reply today with this exact ``desk.reply_key``."""
        return self._replies.get(key)

    def remember_reply(self, key: str, item_id: str) -> None:
        self._replies.setdefault(key, item_id)

    def remember(self, headline: str, item_id: str) -> None:
        sh = shingles(normalize_headline(headline))
        if sh:
            self._seen.append((sh, item_id))

    def add_line(self, line: StoryLine, baseline_vol: Optional[float],
                 baseline_regular: Optional[bool] = None) -> None:
        if self.line_for(line.item_id) is None:
            self._lines.append(_Line(line, baseline_vol=baseline_vol,
                                     baseline_regular=baseline_regular))

    def bump(self, item_id: str) -> Optional[_Line]:
        x = self.line_for(item_id)
        if x is not None:
            x.weight += 1
        return x

    def live_lines(self, direction: Optional[str] = None,
                   min_materiality: float = 0.0) -> list[StoryLine]:
        return [x.line for x in self._lines if x.line.live
                and (direction is None or x.line.direction == direction)
                and x.line.materiality >= min_materiality]

    def update_momentum(self, bars: Sequence[Any], now: datetime, quiet_min: float,
                        exempt: frozenset = frozenset()) -> None:
        """A live line is spent once every 1-min bar of the last ``quiet_min`` minutes
        is below ``QUIET_X`` × its pre-story baseline — the surge is over (no bars in
        that time counts as quiet). Not "at/below the baseline": ordinary minute-to-
        minute noise sits above a median half the time, and a line then never ended
        (E2E sim, 2026-12-22).
        Each bar is judged against a baseline of ITS OWN session: a line heard
        premarket is not kept alive all day just because regular-hours volume is
        always far above a premarket median (replay of 2025-06-05: a 07:13 line
        hid the 12:02 surge on Trump's remarks). A regular bar under a line whose
        baseline is premarket uses the regular session's own median from before the
        quiet window (not judged — stays live — until there are enough regular bars).
        ``exempt`` lines are never spent here."""
        start = now - timedelta(minutes=quiet_min)
        own: dict[bool, Optional[float]] = {}

        def session_base(regular: bool) -> Optional[float]:
            if regular not in own:
                own[regular] = session_baseline(bars, regular, start)[0]
            return own[regular]
        for x in self._lines:
            if not x.line.live or x.line.item_id in exempt:
                continue
            if now - x.line.at < timedelta(minutes=quiet_min):
                continue
            recent = [b for b in bars if b.ts >= start
                      and b.ts >= x.line.at - timedelta(minutes=1)]
            if x.baseline_vol is None and x.baseline_regular is None:
                quiet = not recent
            else:
                quiet = True
                for b in recent:
                    reg = is_regular_bar(b)
                    base = (x.baseline_vol if x.baseline_regular in (None, reg)
                            else session_base(reg))
                    if base is None or b.volume >= QUIET_X * base:
                        quiet = False
                        break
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
    in_session: Callable[[datetime], bool] = DEFAULT_HOURS.in_session
    flow_whys: Optional["DailyBudget"] = None     # shared across analysts
    in_window: Optional[Callable[[datetime], bool]] = None   # the listening window
    # Stage 2 (owner, 2026-12-22): a would_trade books paper trades. Called as
    # on_would_trade(ticker, direction, gist=, confidence=, tier=, heard_at=, item_id=)
    # → {"booked": n, "entry": $, "contract": {...}} or {"booked": 0, "reason": ...}.
    on_would_trade: Optional[Callable[..., Awaitable[dict]]] = None
    # The test ledger's ``book`` (same call): a confirmed volume move with no public
    # reason. Never a user's account, never a signal.
    on_unexplained: Optional[Callable[..., Awaitable[dict]]] = None
    # True once no new trade can open today (trader.booking_cutoff — the calendar's
    # close minus the gap). After it a volume / options item is recorded, not analysed.
    after_cutoff: Optional[Callable[[datetime], bool]] = None
    # Trial rules (§18.29, ``trial.py``): on_trial(label, ticker, direction, …the same
    # call as on_would_trade) books into that label's own test-ledger partition. None =
    # no trial runs. ``trial_whys``: the trials' own daily reason-search count.
    on_trial: Optional[Callable[..., Awaitable[dict]]] = None
    # The confirmed-move signal (§18.35 c): on_move(ticker, direction, …the same call as
    # on_would_trade) books a paper trade for every watching user under origin "move";
    # move_live() says whether the rule has passed its bar and may act on it NOW (no
    # fault, not held). Either None, or move_live() false → no step, nothing at all.
    on_move: Optional[Callable[..., Awaitable[dict]]] = None
    move_live: Optional[Callable[[], bool]] = None
    # trial_room(label, ticker, direction) → why that label could not book now, or None
    trial_room: Optional[Callable[..., Awaitable[Optional[str]]]] = None
    trial_whys: Optional["DailyBudget"] = None


class DailyBudget:
    """A per-ET-day counter shared by every analyst (the options items' grounded
    searches, LOW 8). ``take(now)`` → True and counts, or False when used up."""

    def __init__(self, limit: Callable[[], float]):
        self._limit = limit
        self._day: Optional[date] = None
        self.used = 0

    def take(self, now: datetime) -> bool:
        d = et_day(now)
        if d != self._day:
            self._day, self.used = d, 0
        try:
            lim = int(self._limit())
        except Exception:                                         # noqa: BLE001
            lim = 0
        if self.used >= lim:
            return False
        self.used += 1
        return True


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
        self._fires: deque[tuple[datetime, str, str, str]] = deque(maxlen=50)
        # test trades booked: (at, direction, item id)
        self._test_fires: deque[tuple[datetime, str, str]] = deque(maxlen=50)
        # confirmed-move signals booked today: (at, direction, item id) — a guard of its
        # own, because this signal never enters ``_fires`` (a news signal on the same
        # move is still a signal, not a "repeat")
        self._move_fires: deque[tuple[datetime, str, str]] = deque(maxlen=50)
        self._trials = Trials(self)                 # after-the-fact only (§18.29)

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
            await asyncio.sleep(0)          # let done-callbacks drop finished children

    # ----------------------------------------------------------------- steps --

    def _roll(self, now: datetime) -> None:
        d = et_day(now)
        if d != self.story.day:
            self.story = DayStory(d)
            self.counters = {}

    def reset_day(self) -> int:
        """Forget the day (the service's closeout, and a new day's first start): the
        queue, the items, the story, the counters, the same-move memory. Only while
        stopped. → queued items dropped."""
        n = 0
        while True:
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self.queue.task_done()
            n += 1
        self.items.clear()
        self.story = DayStory(et_day(self.d.clock()))
        self.counters = {}
        self._fires.clear()
        self._test_fires.clear()
        self._move_fires.clear()
        self._trials.reset()
        self.dropped_full = 0
        return n

    def _open_window(self, now: datetime) -> bool:
        if self.d.in_window is None:
            return True
        try:
            return bool(self.d.in_window(now))
        except Exception:                                         # noqa: BLE001
            return False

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
        # (a volume move with no reason found is not news: it never fills these slots)
        out = [x.item for x in reversed(self.items)
               if x is not f and x.day == f.day and x.outcome != "dropped"
               and not (x.item.platform == "tape" and x.verdict is None)]
        return out[:RELATED_MAX]

    async def process(self, item: RawItem) -> FlowItem:
        """Run one item; every LLM call made for it (here and in the confirm / hold
        tasks it spawns, which copy the context) is saved with its id."""
        tok = CURRENT_ITEM.set(flow_id(self.ticker, item.platform, item.item_key))
        try:
            return await self._process(item)
        finally:
            CURRENT_ITEM.reset(tok)

    async def _process(self, item: RawItem) -> FlowItem:
        now = self.d.clock()
        self._roll(now)
        s = self.d.settings()
        fid = flow_id(self.ticker, item.platform, item.item_key)
        if not self._open_window(now):
            # outside the listening window nothing is heard: no step, no LLM, no row
            self.counters["outside_window"] = self.counters.get("outside_window", 0) + 1
            return FlowItem(id=fid, ticker=self.ticker, day=et_day(now), item=item,
                            outcome="dropped")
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
                by = (f.step("filter").data or {}).get("explained_by") if f.step("filter") else None
                if f.outcome == "repeat" and by:
                    self._trial(lambda: self._trials.after_repeat(f, by))
                return f
            await self._save(f)
            open_now = self._in_session(now)
            if self.d.grader is not None and open_now:
                self.d.grader.track(f)
            flow_lead = False
            move_first = False
            if item.platform in MARKET_ITEMS and self._after_cutoff(now):
                # nothing can open any more today: recorded, no search, no watch
                current = "verdict"
                self._step(f, "verdict", False, "not searched: after the last time a "
                           "trade can open today",
                           {"why": True, "searched": False, "sources": [], "cutoff": True})
                self._finish(f, "dropped")
                await self._save(f)
                return f
            if item.platform == "tape":
                # The volume watch (owner, 2026-12-22): the move has to qualify first —
                # the free stock / options check, in the move's own direction. Only
                # then is the web searched for the news behind it (``_reason``).
                current = "verdict"
                d = (item.meta or {}).get("direction")
                if d not in ("up", "down"):
                    self._step(f, "verdict", False, "no direction on the move",
                               {"why": True, "searched": False, "sources": []})
                    self._finish(f, "dropped")
                    await self._save(f)
                    return f
                move_first = True
                self._step(f, "verdict", None, "the move is checked first — a reason is "
                           "looked up only if it qualifies",
                           {"why": True, "searched": False, "sources": [],
                            "move_first": True})
                v = Verdict(relevant=True, is_new=True, direction=d, sentiment=0.0,
                            materiality=0.0, gist=item.headline[:120],
                            event_type="other", model="tape", tier="fake")
                f.direction = d
            elif item.platform in MARKET_ITEMS:
                current = "verdict"
                v = await self._why(f, now, drop=False)
                if v is None and item.platform == "options":
                    d = (item.meta or {}).get("direction")
                    if d not in ("up", "down"):
                        self._finish(f, "dropped")
                        await self._save(f)
                        return f
                    flow_lead = True
                    v = Verdict(relevant=True, is_new=True, direction=d, sentiment=0.0,
                                materiality=0.0, gist=item.headline[:120],
                                event_type="other", model="options_flow", tier="fake")
                    f.direction = d
            elif getattr(self.d.llm, "one_read", True):
                current = "verdict"
                v = await self._read(f, now, s)
            else:
                # no Gemini: the free models screen, the paid tier re-reads survivors
                current = "judge"
                v = await self._judge(f, now, s)
                if v is not None:
                    current = "verdict"
                    v = await self._verdict(f, now, s)
            await self._save(f)
            if v is None:
                return f
            if not flow_lead and not move_first:
                f.verdict, f.direction = v, v.direction
            if not open_now:
                # no 1-min bars now: nothing is held overnight (owner, 2026-12-22)
                current = "stock"
                self._step(f, "stock", None, "session ended: the market is shut — "
                           "nothing is held overnight")
                self._finish(f, "unconfirmed")
                await self._save(f)
                return f
            pre: Optional[OptionSnap] = None
            since = item.published_at or item.heard_at
            if self.d.options.baseline(self.ticker, since) is None and self._options_live(now):
                shared = getattr(self.d.options, "snapshot_shared", None)
                pre = await (shared(self.ticker) if shared is not None
                             else self.d.options.snapshot(self.ticker))
            self._spawn(self._confirm(f, v, pre, flow_lead=flow_lead, move_first=move_first),
                        f"pa.confirm.{self.ticker}")
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self._step(f, current, False, f"{type(e).__name__}: {e}")
            self._finish(f, "error")
            await self._save(f)
        return f

    def _in_session(self, now: datetime) -> bool:
        try:
            return bool(self.d.in_session(now))
        except Exception:                                         # noqa: BLE001
            return True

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
            if not isinstance((it.meta or {}).get("parent"), dict):
                self.story.remember(it.headline, f.id)
            return False
        if it.platform in MARKET_ITEMS:
            direction = (it.meta or {}).get("direction")
            # only a MATERIAL live line explains a move — "Tesla makes great cars"
            # (weak) must not hide the next real surge (E2E sim, 2026-12-22)
            live = self.story.live_lines(direction, min_materiality=s.min_materiality)
            if live:
                self.story.bump(live[-1].item_id)
                self._step(f, "filter", False,
                           f"move already explained by today's story: {live[-1].gist}",
                           {**data, "explained_by": live[-1].item_id})
                self._finish(f, "repeat")
                return False
        else:
            if it.platform == "x" and not (it.meta or {}).get("desk"):
                # the desk's substance filter for X posts (one-emoji replies, "True",
                # links only) — an active account posts 100+ a day and every one
                # would spend a free-tier judge call (replay, 2026-12-22)
                from app.path_a.listen.desk import prefilter
                hot = any(x.platform == "x" for x in
                          self.story.live_lines(min_materiality=s.min_materiality))
                keep, why = prefilter(it, (), s.desk, hot=hot)
                if not keep:
                    self._step(f, "filter", False, why, data)
                    self._finish(f, "dropped")
                    return False
            # A reply read with its parent repeats only the SAME author's same words
            # under the same post — never by the parent's text (review batch 12, MED).
            from app.path_a.listen.desk import reply_key
            rk = reply_key(it)
            dup = (self.story.reply_dup(rk) if rk is not None
                   else self.story.duplicate_of(it.headline))
            if dup is not None:
                line = self.story.bump(dup)
                why = f"repeat of {line.line.gist}" if line else "repeat of an earlier item today"
                self._step(f, "filter", False, why, {**data, "repeat_of": dup})
                self._finish(f, "repeat")
                if rk is None:
                    self.story.remember(it.headline, f.id)
                return False
            if rk is not None:
                self.story.remember_reply(rk, f.id)
            else:
                self.story.remember(it.headline, f.id)
        self._step(f, "filter", True, f"fresh: {age_min:.1f} min old{note}", data)
        return True

    def _add_line(self, f: FlowItem, v: Verdict, now: datetime) -> None:
        bars = self.d.tape.bars(self.ticker)
        since = f.item.published_at or f.item.heard_at
        regular = REG_OPEN_T <= since.astimezone(TAPE_ET).time() < REG_CLOSE_T
        base, _ = session_baseline(bars, regular, since.replace(second=0, microsecond=0))
        self.story.add_line(StoryLine(at=since, platform=f.item.platform, gist=v.gist,
                                      direction=v.direction, materiality=v.materiality,
                                      item_id=f.id), base, regular)

    async def _read(self, f: FlowItem, now: datetime, s: ListenSettings) -> Optional[Verdict]:
        """The ONE read of a news item (owner, 2026-12-24): the LLM sees the item, the
        day's story so far and the other items heard today, and its answer decides.
        (Until then a free model screened each item and a second model re-read the
        ones that passed: two reads, more delay, and they could disagree.)"""
        v, st = await self.d.llm.verdict(self.ticker, self.company, f.item, self.story.lines,
                                         self._related(f), now)
        st.name = "verdict"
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

    # ---- the two-read path: only without Gemini (``llm.one_read`` False) ----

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

    def _trial(self, start: Callable[[], None]) -> None:
        """Hand an item to the trial rules. Never part of the item's own path: whatever
        goes wrong there stays there."""
        try:
            start()
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a.listen trial start %s: %s", self.ticker, type(e).__name__)

    def _after_cutoff(self, now: datetime) -> bool:
        fn = self.d.after_cutoff
        if fn is None:
            return False
        try:
            return bool(fn(now))
        except Exception:                                         # noqa: BLE001
            return False

    async def _reason(self, f: FlowItem, direction: str, into: Step, now: datetime,
                      s: ListenSettings) -> tuple[Optional[Verdict], str]:
        """The volume watch's second half: the move qualified — search the web for the
        news behind it. The result is written into the item's waiting ``verdict`` step
        (``into``). It counts only when a reason was found, points the way the stock
        moved, and passes the same bar as any news (``passes``: sentiment,
        materiality). → (verdict, "") or (None, why not)."""
        since = (f.item.published_at or f.item.heard_at) - timedelta(minutes=TAPE_WHY_LOOKBACK_MIN)
        res = await self.d.llm.why(self.ticker, self.company, f.item.headline, since, now)
        st = res.step
        reason = str(st.reason or "")
        searched = st.ok is True or reason.startswith("no reason found") \
            or reason.startswith("bad llm output")
        into.at, into.cost_usd, into.latency_s = st.at, st.cost_usd, st.latency_s
        into.data = {**(st.data or {}), "why": True, "searched": searched,
                     "sources": list(res.sources)[:5], "move_first": True}
        f.cost_usd += st.cost_usd or 0.0
        v = res.verdict
        if v is None:
            detail = reason if st.ok is False and reason and not reason.startswith(
                "no reason found") else ""
            into.ok = False
            into.reason = ((NO_REASON_FOUND if searched else "not searched")
                           + (f" — {detail}" if detail else ""))[:300]
            into.data["fail"] = "none" if searched else "not_searched"
            # the search itself said so (not an unreadable answer, not a verdict
            # without one): the only case the test ledger books
            into.data["found_nothing"] = reason.startswith("no reason found")
            return None, ("no public reason found for the move" if searched
                          else "the reason could not be looked up")
        # What the reason was rated, for the record (spec §18.31: the trial rules and
        # the replay read it; nothing below is decided from these fields).
        into.data["rating"] = {"sentiment": v.sentiment, "materiality": v.materiality,
                               "confidence": v.confidence,
                               "min_sentiment": s.min_sentiment,
                               "min_materiality": s.min_materiality}
        into.data["gist"] = (v.gist or "")[:300]
        into.data["unrated"] = (st.data or {}).get("rated") is False
        if v.direction not in ("up", "down"):
            # news WAS found, it just points neither way (mixed / unclear): never
            # "no reason found" (review 2026-12-24, MED)
            into.ok = False
            into.reason = f"the reason found points neither way: {v.gist}"[:300]
            into.data["fail"] = "no_direction"
            return None, "the reason found points neither way"
        if v.direction != direction:
            into.ok = False
            into.reason = f"the reason found points {v.direction}, the move is {direction}: {v.gist}"[:300]
            into.data["fail"] = "direction"
            return None, "the reason found points the other way"
        ok, why = passes(v, s)
        if not ok:
            into.ok = False
            into.reason = f"the reason found is too weak ({why}): {v.gist}"[:300]
            into.data["fail"] = "weak"
            return None, "the reason found is too weak"
        into.ok = True
        into.reason = f"reason: {v.gist}"[:300]
        f.verdict, f.direction = v, v.direction
        self._add_line(f, v, now)
        return v, ""

    async def _why(self, f: FlowItem, now: datetime, drop: bool = True) -> Optional[Verdict]:
        since = (f.item.published_at or f.item.heard_at) - timedelta(minutes=TAPE_WHY_LOOKBACK_MIN)
        if not drop and self.d.flow_whys is not None and not self.d.flow_whys.take(now):
            # options items: their own small daily search budget (LOW 8)
            self._step(f, "verdict", None, "not searched (daily options-search budget used) "
                       "— watching the stock (options lead)",
                       {"why": True, "searched": False, "sources": []})
            return None
        res = await self.d.llm.why(self.ticker, self.company, f.item.headline, since, now)
        st = res.step
        st.name = "verdict"
        reason = str(st.reason or "")
        # searched and found nothing ≠ not searched (cost cap, no LLM, an error) — LOW 8
        searched = st.ok is True or reason.startswith("no reason found") \
            or reason.startswith("bad llm output")
        st.data = {**(st.data or {}), "why": True, "searched": searched,
                   "sources": list(res.sources)[:5]}
        f.steps.append(st)
        f.cost_usd += st.cost_usd or 0.0
        v = res.verdict
        if v is None or v.direction not in ("up", "down"):
            detail = reason if st.ok is False and reason and not reason.startswith(
                "no reason found") else ""
            st.ok = False
            if drop:
                st.reason = ("no reason found (could be a fund)" if searched
                             else "not searched") + (f" — {detail}" if detail else "")
                self._finish(f, "dropped")
            else:
                st.ok = None                      # not a fail: the flow item goes on
                st.reason = ("no public reason yet" if searched else "not searched") \
                    + " — watching the stock (options lead)" + (f" — {detail}" if detail else "")
            return None
        st.ok = True
        st.reason = f"reason: {v.gist}"
        f.verdict, f.direction = v, v.direction
        self._add_line(f, v, now)
        return v

    def _options_open(self) -> str:
        return self.d.settings().options_open

    def _options_live(self, now: datetime) -> bool:
        """Option data counts — the one gate (``hours.options_gate``): the regular
        session from ``settings.options_open`` (09:33 ET, owner 2026-12-22). Before
        it the options read is "closed" and the stock_only rules apply."""
        return options_gate(now, self.d.is_regular(now), self._options_open())

    async def _snap(self) -> Optional[OptionSnap]:
        shared = getattr(self.d.options, "snapshot_shared", None)
        return await (shared(self.ticker) if shared is not None
                      else self.d.options.snapshot(self.ticker))

    async def _options_read(self, v: Verdict, since: datetime, pre: Optional[OptionSnap],
                            now: datetime, need: bool
                            ) -> tuple[Optional[bool], str, dict, bool, Optional[OptionSnap]]:
        """One options read for a confirm pass. → (ok, reason, data, contradicts, snap).
        Read only in regular hours and only once the stock confirms (no tier is
        possible before — saves Tradier calls)."""
        if not self._options_live(now):
            return (None, f"options market closed — options open {self._options_open()} ET",
                    {}, False, None)
        if not need:
            return None, "not read yet (stock not confirmed)", {}, False, None
        base = self.d.options.baseline(self.ticker, since) or pre
        snap_now = await self._snap()
        if snap_now is None:
            return None, "no option snapshot (neutral)", {}, False, None
        if base is None:
            return (None, "no option baseline before the item — taken now (neutral)",
                    {"baseline": "taken now"}, False, snap_now)
        ok_o, why_o, data_o = options_confirms(base, snap_now, v.direction)
        contradict, cdata = options_contradicts(base, snap_now, v.direction)
        if contradict:
            ok_o = False
            why_o = (f"options contradict: {cdata.get('side')} mid "
                     f"{cdata.get('mid_change_pct'):+}% on volume +{cdata.get('side_vol_delta')}")
            data_o = {**data_o, "contradict": cdata}
        elif not ok_o:
            ok_o = None                                   # not confirming ≠ against
            why_o = f"neutral: {why_o}"
        if base is pre and pre is not None:
            data_o = {**data_o, "baseline": "taken when heard"}
        return ok_o, why_o, data_o, contradict, snap_now

    @staticmethod
    def _tier(ok_s: bool, ok_o: Optional[bool], contradict: bool, big: bool,
              flow_lead: bool) -> Optional[str]:
        if not ok_s or contradict:
            return None
        if flow_lead:
            return "flow_lead"
        if ok_o:
            return "strong"
        if big:
            return "stock_only"
        return None

    def _same_move(self, direction: str, now: datetime, s: ListenSettings
                   ) -> Optional[tuple[str, str]]:
        """An earlier would-trade for this ticker + direction within ``same_move_min``
        → (its item id, its gist)."""
        win = timedelta(minutes=float(s.same_move_min))
        for at, d, fid, gist in reversed(self._fires):
            if d == direction and now - at < win:
                return fid, gist
        return None

    async def _confirm(self, f: FlowItem, v: Verdict, pre: Optional[OptionSnap], *,
                       flow_lead: bool = False, move_first: bool = False) -> None:
        # market data read while a news item is confirmed is urgent and recent
        with priority("confirm"), data_age(CONFIRM_MAX_AGE_S):
            await self._confirm_run(f, v, pre, flow_lead=flow_lead, move_first=move_first)

    async def _confirm_run(self, f: FlowItem, v: Verdict, pre: Optional[OptionSnap], *,
                           flow_lead: bool = False, move_first: bool = False) -> None:
        s = self.d.settings()
        current = "stock"
        try:
            since = f.item.published_at or f.item.heard_at
            t0 = f.item.heard_at
            window = s.confirm_window_s
            deadline = t0 + timedelta(seconds=window)
            big_x, big_m = big_thresholds(s)
            pre_x, pre_m = big_thresholds(s, premarket=True)
            big_kw = dict(volume_x=big_x, move_pct=big_m, pre_volume_x=pre_x,
                          pre_move_pct=pre_m, min_shares=s.big_min_shares,
                          min_dollars=s.big_min_dollars, min_regular=int(s.min_regular_bars))
            checks = contradicted = 0
            passes: list[dict] = []
            while True:
                checks += 1
                current = "stock"
                now = self.d.clock()
                # only bars inside the window are judged (review batch 6, MED 1)
                bars = [b for b in self.d.tape.bars(self.ticker) if b.ts < deadline]
                ok_s, why_s, data_s = stock_confirms(bars, since, v.direction,
                                                     s.volume_surge_x, s.move_min_pct,
                                                     min_regular=int(s.min_regular_bars))
                big = False
                if ok_s and data_s.get("baseline") != "open":
                    big, big_why, _bd = big_confirm(bars, since, v.direction, now, **big_kw)
                    data_s = {**data_s, "big_check": big_why[:160]}
                current = "options"
                ok_o, why_o, data_o, contradict, snap_now = await self._options_read(
                    v, since, pre, now, ok_s)
                if pre is None and data_o.get("baseline") == "taken now":
                    pre = snap_now
                tier = self._tier(ok_s, ok_o, contradict, big, flow_lead)
                passes.append({"s": round((now - t0).total_seconds()), "stock": ok_s,
                               "big": big, "options": ok_o, "contra": contradict,
                               "move": data_s.get("move_pct"), "x": data_s.get("surge_x")})
                if contradict:
                    contradicted += 1
                    if contradicted >= 2:
                        break                 # re-checked once: final
                else:
                    contradicted = 0
                    if tier is not None:
                        break
                if now >= deadline:
                    break
                await self.d.sleep(max(1.0, min(s.confirm_every_s,
                                                (deadline - now).total_seconds())))
            current = "stock"
            # what the stock and the options reached, before any reason search — and how
            # that search ended (for the trial rules only; nothing below reads them)
            tier0, searched = tier, None
            data_s = {**data_s, "checks": checks, "big": big,
                      "confirm_s": round((now - t0).total_seconds(), 1),
                      "passes": passes[-PASSES_KEPT:]}
            if not ok_s:
                why_s = f"{why_s} (window {window:g} s)"
            st_stock = self._step(f, "stock", ok_s, why_s, data_s)
            self.story.update_momentum(bars, now, s.momentum_quiet_min)
            await self._save(f)

            current = "options"
            self._step(f, "options", ok_o, why_o, data_o)
            await self._save(f)

            no_reason: Optional[str] = None
            test_trade = False        # a confirmed move the search found no reason for
            if move_first:
                # the volume watch: the move was checked first; now the reason
                current = "verdict"
                wait = next((x for x in f.steps if x.name == "verdict"), None)
                if wait is None:
                    wait = self._step(f, "verdict", None, "", {})
                if tier is None:
                    wait.reason = "not searched: the move did not qualify"
                    searched = "unqualified"
                elif self._same_move(v.direction, now, s) is not None:
                    # already called today: no search is paid for a repeat (the
                    # decision below links it to the earlier would-trade)
                    wait.reason = "not searched: the same move was already called"
                    searched = "same_move"
                else:
                    v2, no_reason = await self._reason(f, v.direction, wait, now, s)
                    await self._save(f)
                    if v2 is None:
                        fail = (wait.data or {}).get("fail")
                        searched = fail if fail in ("none", "not_searched", "weak") else "other"
                        # stock AND options confirmed, searched, nothing found
                        test_trade = (tier == "strong"
                                      and (wait.data or {}).get("found_nothing") is True)
                        tier = None
                    else:
                        v = v2
                        # The search took time: the entry test must hold NOW, on prices
                        # read after it — the same test the tier was reached on (the
                        # big bar for stock_only), with no window deadline.
                        current = "stock"
                        fresh = getattr(self.d.tape, "refresh_bars", None)
                        reread = True
                        if fresh is not None:
                            try:
                                with data_age(NOW):
                                    reread = bool(await fresh(self.ticker))
                            except asyncio.CancelledError:
                                raise
                            except Exception:                     # noqa: BLE001
                                reread = False
                        now = self.d.clock()
                        bars = list(self.d.tape.bars(self.ticker))
                        ok_s, why_s, d2 = stock_confirms(bars, since, v.direction,
                                                         s.volume_surge_x, s.move_min_pct,
                                                         min_regular=int(s.min_regular_bars))
                        if not reread:
                            # never judged on the bars from before the search
                            ok_s, why_s, d2 = False, "prices could not be re-read", {}
                        if ok_s and tier == "stock_only":
                            ok_s, why_s, _bd = big_confirm(bars, since, v.direction, now,
                                                           **big_kw)
                            why_s = f"big move no longer holds: {why_s}" if not ok_s else why_s
                        if not ok_s:
                            tier = None
                            no_reason = None
                            st_stock.ok = False
                            st_stock.reason = (f"{why_s} (re-checked after the reason "
                                               "was found)")[:300]
                            st_stock.data = {**st_stock.data, **d2, "rechecked": True}

            current = "decision"
            if tier is not None:
                play = "long call" if v.direction == "up" else "long put"
                data: dict = {"play": play, "tier": tier,
                              "note": ("paper trade (simulated)"
                                       if self.d.on_would_trade is not None
                                       else "Stage 1 — listen only, not traded"),
                              "confirm_s": data_s["confirm_s"]}
                entry = pick_entry(snap_now, v.direction)
                if entry:
                    data.update(entry)
                elif not self._options_live(now):
                    data["entry_note"] = f"options open {self._options_open()} ET"
                prior = self._same_move(v.direction, now, s)
                if prior is not None:
                    data["same_move_of"] = prior[0]
                    self._step(f, "decision", True,
                               f"same move as an earlier would-trade ({prior[1][:80]}) — "
                               "not counted again", data)
                    self._finish(f, "repeat")
                else:
                    tested = self._test_move(v.direction, now, s)
                    if tested is not None:
                        # the same move is in the test ledger too: its test trade is
                        # not a clean "no reason" case any more
                        data["test_trade_of"] = tested
                    self._fires.append((now, v.direction, f.id, v.gist or f.item.headline))
                    self._step(f, "decision", True, f"would trade ({tier}): {play}", data)
                    self._finish(f, "would_trade")
                    if self.d.on_would_trade is not None:
                        current = "paper"
                        await self._save(f)
                        await self._paper(f, v, tier)
            else:
                if no_reason:
                    why = no_reason
                elif ok_s and contradict:
                    why = "options contradict the stock move (checked twice)"
                elif not ok_s:
                    why = "stock did not confirm"
                else:
                    why = "stock confirm too small without options backing"
                self._step(f, "decision", False, f"not confirmed: {why}",
                           {"tier": None, **({"unexplained": True} if no_reason else {})})
                self._finish(f, "unconfirmed")
                if test_trade:
                    current = "test"
                    await self._save(f)
                    await self._test_trade(f, v, s)
            await self._save(f)
            # the item's own outcome is final and saved: only now may a trial look at it
            self._trial(lambda: self._trials.after_confirm(
                f, v, pre, ok_s=bool(ok_s), ok_o=ok_o, contradict=bool(contradict),
                big=bool(big), tier0=tier0, move_first=move_first, flow_lead=flow_lead,
                searched=searched, snap=snap_now, passes=passes))
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self._step(f, current, False, f"{type(e).__name__}: {e}")
            self._finish(f, "error")
            await self._save(f)

    def _test_move(self, direction: str, now: datetime, s: ListenSettings) -> Optional[str]:
        """The item id of a test trade booked for this ticker + direction within
        ``same_move_min``, if any."""
        win = timedelta(minutes=float(s.same_move_min))
        for at, d, fid in reversed(self._test_fires):
            if d == direction and now - at < win:
                return fid
        return None

    async def _test_trade(self, f: FlowItem, v: Verdict, s: ListenSettings) -> None:
        """A confirmed volume move with no public reason: book it in the test ledger
        (the item's ``test`` step). Not a signal — the item stays ``unconfirmed``.
        One per move. Never raises past here."""
        fn = self.d.on_unexplained
        if fn is None or not s.paper_test_unexplained:
            return
        now = self.d.clock()
        if self._test_move(v.direction, now, s) is not None:
            self._step(f, "test", None, "no test trade: this move already has one",
                       {"booked": 0, "reason": "the same move already has a test trade"})
            return
        # claimed BEFORE the booking is awaited, given back if nothing booked: two items
        # of one move can be in flight at once (§18.34; review 2026-12-29)
        claim = (now, v.direction, f.id)
        self._test_fires.append(claim)
        booked = False
        try:
            try:
                res = await fn(self.ticker, v.direction, gist=f.item.headline,
                               confidence=None, tier=TEST_TIER, heard_at=f.item.heard_at,
                               item_id=f.id)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                res = {"booked": 0, "reason": f"booking failed ({type(e).__name__})"}
            res = dict(res or {})
            booked = int(res.get("booked") or 0) > 0
        finally:
            if not booked:
                try:
                    self._test_fires.remove(claim)
                except ValueError:
                    pass
        if booked:
            entry = res.get("entry")
            at = f" @ ${float(entry):.2f}" if isinstance(entry, (int, float)) else ""
            why = f"test trade booked{at} — a volume move with no news (not a signal)"
        else:
            why = f"no test trade: {res.get('reason') or 'not booked'}"
        self._step(f, "test", booked, why, {**res, "test": True})
        if booked:                       # only a move that is being measured is signalled
            await self._move_signal(f, v.direction, f.item.headline)

    async def _move_signal(self, f: FlowItem, direction: str, gist: str) -> None:
        """The confirmed-move signal (§18.35 c). Called only after this item's test or
        weak-reason trade was really booked, and after the item's own outcome is final —
        which it never changes. While the rule has not passed its bar (or is held, or
        has a fault) this does NOTHING: no step, no write. When it is live: one paper
        trade per move (ticker + direction within ``same_move_min``, claimed before the
        booking is awaited), booked for every watching user under origin "move" —
        paper only. The result is the item's ``move_signal`` step. Never raises."""
        fn, live = self.d.on_move, self.d.move_live
        if fn is None or live is None:
            return
        try:
            if not live() or any(st.name == "move_signal" for st in f.steps):
                return
            s = self.d.settings()
            now = self.d.clock()
            win = timedelta(minutes=float(s.same_move_min))
            for at, d, fid in reversed(self._move_fires):
                if d == direction and now - at < win:
                    self._step(f, "move_signal", None, "no signal: this move already has one",
                               {"booked": 0, "same_move_of": fid, "move_signal": True})
                    await self._save(f)
                    return
            claim = (now, direction, f.id)
            self._move_fires.append(claim)
            booked = 0
            try:
                try:
                    res = await fn(self.ticker, direction, gist=gist, confidence=None,
                                   tier=MOVE_TIER, heard_at=f.item.heard_at, item_id=f.id)
                except asyncio.CancelledError:
                    raise
                except Exception as e:                            # noqa: BLE001
                    res = {"booked": 0, "reason": f"booking failed ({type(e).__name__})"}
                res = dict(res or {})
                booked = int(res.get("booked") or 0)
            finally:
                if booked <= 0:
                    try:
                        self._move_fires.remove(claim)
                    except ValueError:
                        pass
            if booked > 0:
                entry = res.get("entry")
                at_ = f" @ ${float(entry):.2f}" if isinstance(entry, (int, float)) else ""
                why = (f"confirmed-move paper trade booked for {booked} user"
                       f"{'s' if booked != 1 else ''}{at_} — paper only, never sent to a broker")
            else:
                why = f"no confirmed-move trade: {res.get('reason') or 'not booked'}"
            self._step(f, "move_signal", booked > 0, why, {**res, "move_signal": True})
            await self._save(f)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a.listen move signal %s: %s", self.ticker, type(e).__name__)

    async def _paper(self, f: FlowItem, v: Verdict, tier: str) -> None:
        """Stage 2: book the would_trade's paper trades; the result is the item's
        ``paper`` step (booked or why not). Never raises past here."""
        try:
            res = await self.d.on_would_trade(
                self.ticker, v.direction, gist=v.gist or f.item.headline,
                confidence=v.confidence, tier=tier, heard_at=f.item.heard_at, item_id=f.id)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            res = {"booked": 0, "reason": f"booking failed ({type(e).__name__})"}
        res = dict(res or {})
        n = int(res.get("booked") or 0)
        if n > 0:
            entry = res.get("entry")
            at = f" @ ${float(entry):.2f}" if isinstance(entry, (int, float)) else ""
            why = f"paper trade booked for {n} user{'s' if n != 1 else ''}{at}"
        else:
            why = f"no paper trade: {res.get('reason') or 'not booked'}"
        self._step(f, "paper", n > 0, why, res)

    # ------------------------------------------------------------------ API --

    def tick(self) -> None:
        """Periodic upkeep (the service calls it ~every minute): day roll + momentum."""
        now = self.d.clock()
        self._roll(now)
        self.story.update_momentum(self.d.tape.bars(self.ticker), now,
                                   self.d.settings().momentum_quiet_min)

    def has_news_today(self) -> bool:
        """News (not the tape / options ears) past the filter today, or a live story
        line — the options-first ear's focus (LOW 4)."""
        today = et_day(self.d.clock())
        if self.story.day == today and self.story.live_lines():
            return True
        return any(x.day == today and x.item.platform not in MARKET_ITEMS
                   and x.outcome not in ("dropped",) and x.step("filter") is not None
                   and x.step("filter").ok for x in self.items)

    def snapshot(self, limit: int = KEEP_ITEMS) -> dict:
        items = list(self.items)[-limit:]
        return {"ticker": self.ticker, "company": self.company,
                "day": self.story.day.isoformat(), "story": self.story.public(),
                "items": [item_row(x) for x in reversed(items)],
                "counters": dict(self.counters), "queue": self.queue.qsize(),
                "dropped_full": self.dropped_full,
                # live confirms only: a trial watching on is not "confirming"
                "confirming": max(0, len(self._children) - self._trials.running),
                "trials": self._trials.running}
