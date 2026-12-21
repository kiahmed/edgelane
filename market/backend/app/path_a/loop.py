"""Path A v2 — the move-catcher orchestrator (spec §4, §5A, §5C, §8, §10, §11, C2/C4).

One `PathALoop` per process. Inputs arrive on one async queue:
- **Breakouts** from the live tape (stream member's `LiveTape(on_breakout=...)`
  callback, plus what `LiveTape.tick(now)` returns), and
- **matched webhook events** (intake member's `submit_event`), and
- the **04:00 replay** of events stored off-hours.

Per ticker, one pipeline run (§5A): explain (research, priority "breaking", the
window from the move) → decide (code) → playbook trigger + pre-trade checks →
Path A **paper** (simulated fills) or a shadow log → grading at the close (§10).

Gates, in order — any one closed means nothing new happens:
1. **Lease** (reviewer rule 6): `may_act()` (injected, modelled on
   `simmer_runner.may_act`). Lost mid-run → no new evaluation, no paper write,
   the stream is stopped; nothing is flattened (paper only, nothing live).
2. **Kill switch** `settings.enabled` (fail closed, rule 5) and **auto-off**
   (§5C: N consecutive paper losses, or a data/feed fault) — sticky for the
   ET day, cleared at the next day's pre-market start or by `reset_auto_off()`.
3. **Session** from Tradier's market calendar (§4): holiday → off, half day →
   early close; 04:00–open pre-market, open–close regular; paper flattened at
   close − 5 min; grading close → close + 30 min; nothing nights/weekends.

Load rules: per-ticker debounce (`debounce_s`), a global ticker concurrency
limit and a separate LLM limit (§5), the research cost cap with per-priority
headroom (§11 — `research.Researcher` owns the ledger; the loop sets its policy
and seeds it from `pa_llm_calls` so the cap survives a restart — no research
call runs until that seed has succeeded for the ledger day; retried every tick), the OpenAI
09:20–09:45 blackout (enforced inside research), and C4: **no Tradier REST call
07:00–09:30 ET** — the loop's only REST users (option chains / quotes for paper)
run in the regular session only; the calendar is read once per day.

Shadow (`settings.shadow`, default True) labels every signal and paper trade as
not acted on. Paper opens only when `settings.paper_enabled` (default False);
otherwise the would-be play is logged in the signal's detail.

Nothing runs at import. `start(app_state)` / `stop()` are for the lead to wire
into main.py behind `enabled` — this module never touches main.py (C2).
No Path B imports (C1); writes only pa_* tables through the injected store (C7).
"""
from __future__ import annotations

import asyncio
import logging
import time as _time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping, Optional, Protocol, Sequence
from zoneinfo import ZoneInfo

from app.path_a.contracts import (
    Bar, Breakout, Decision, Direction, EventType, Explanation, NewsItem,
)
from app.path_a.decide import decide
from app.path_a.playbook import all_passed, exit_plan_for, get_playbook, pretrade_checks
from app.path_a.prompts import move_line
from app.path_a.settings import FAIL_CLOSED, LoadResult, PathASettings, load_settings

log = logging.getLogger("edgelane.path_a.loop")
ET = ZoneInfo("America/New_York")

Phase = str   # "closed" | "premarket" | "regular" | "grading" | "after"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(ts: Optional[datetime]) -> Optional[str]:
    return ts.isoformat() if isinstance(ts, datetime) else None


# =============================================================== calendar (§4)

@dataclass(frozen=True)
class DaySession:
    """One ET day's schedule. Every datetime is tz-aware ET (DST-correct)."""
    day: date
    trading: bool
    premarket_start: Optional[datetime] = None
    open: Optional[datetime] = None
    close: Optional[datetime] = None
    half_day: bool = False
    source: str = "calendar"              # "calendar" | "fallback" | "weekend"

    def flatten_at(self, before_min: int) -> Optional[datetime]:
        return self.close - timedelta(minutes=before_min) if self.close else None

    def grading_end(self, window_min: int) -> Optional[datetime]:
        return self.close + timedelta(minutes=window_min) if self.close else None

    def phase(self, now: datetime, grading_window_min: int = 30) -> Phase:
        if not self.trading or self.premarket_start is None:
            return "closed"
        if now < self.premarket_start:
            return "closed"
        if now < self.open:
            return "premarket"
        if now < self.close:
            return "regular"
        if now < self.grading_end(grading_window_min):
            return "grading"
        return "after"

    def public(self) -> dict:
        return {"date": self.day.isoformat(), "trading": self.trading,
                "open": _iso(self.open), "close": _iso(self.close),
                "premarket_start": _iso(self.premarket_start),
                "half_day": self.half_day, "source": self.source}


def _hhmm(v: Any) -> Optional[time]:
    try:
        s = str(v)
        return time(int(s[:2]), int(s[3:5]))
    except (TypeError, ValueError):
        return None


def _at(day: date, t: time) -> datetime:
    return datetime.combine(day, t, tzinfo=ET)


def session_from_calendar(cal: Any, day: date, premarket_start: time,
                          fallback_open: time = time(9, 30),
                          fallback_close: time = time(16, 0)) -> Optional[DaySession]:
    """Tradier `GET /v1/markets/calendar` (one month) → `day`'s session; None
    when the day isn't in the response. Holiday = status != "open". A half day
    shows a shortened `open.end` (13:00)."""
    days = (((cal or {}).get("calendar") or {}).get("days") or {}).get("day") or []
    for d in days if isinstance(days, list) else [days]:
        if not isinstance(d, dict) or d.get("date") != day.isoformat():
            continue
        if d.get("status") != "open":
            return DaySession(day, False, source="calendar")
        o = d.get("open") or {}
        op = _hhmm(o.get("start")) or fallback_open
        cl = _hhmm(o.get("end")) or fallback_close
        return DaySession(day, True, _at(day, min(premarket_start, op)), _at(day, op),
                          _at(day, cl), half_day=cl < time(16, 0), source="calendar")
    return None


class TradingCalendar:
    """Day sessions from Tradier's market calendar, read once per day (C4: a
    single light call, made when the day starts — 04:00 is outside 07:00–09:30).
    Weekends never call Tradier. A failed read → plain weekday 09:30–16:00
    (`source="fallback"`), retried after `retry_s`."""

    def __init__(self, client: Any = None, *, retry_s: float = 600.0,
                 monotonic: Callable[[], float] = _time.monotonic):
        self.client = client
        self.retry_s = retry_s
        self._mono = monotonic
        self._cache: dict[date, DaySession] = {}
        self._retry_at: dict[date, float] = {}

    async def session(self, day: date, s: PathASettings) -> DaySession:
        if day.weekday() >= 5:
            return DaySession(day, False, source="weekend")
        if day in self._cache:
            return self._cache[day]
        fallback = DaySession(day, True, _at(day, s.premarket_start),
                              _at(day, s.regular_open_fallback),
                              _at(day, s.regular_close_fallback), source="fallback")
        if self._mono() < self._retry_at.get(day, 0.0):
            return fallback
        fn = getattr(self.client, "market_calendar", None)
        try:
            if fn is None:
                raise RuntimeError("no market calendar client")
            cal = await fn(day.month, day.year)
            got = session_from_calendar(cal, day, s.premarket_start,
                                        s.regular_open_fallback, s.regular_close_fallback)
            if got is None:
                raise RuntimeError("day not in the calendar")
            self._cache[day] = got
            return got
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a: market calendar unavailable for %s (%s) — 09:30–16:00",
                        day, type(e).__name__)
            self._retry_at[day] = self._mono() + self.retry_s
            return fallback


def in_tradier_quiet(now: datetime, s: PathASettings) -> bool:
    """C4: Path A stays light on Tradier 07:00–09:30 ET (Path B's busiest window)."""
    t = now.astimezone(ET).time()
    return s.tradier_quiet_start <= t < s.tradier_quiet_end


# =============================================================== seams

class MarketData(Protocol):
    """Tradier REST for paper (the lead wraps TradierClient). Regular session only."""
    async def chain(self, ticker: str) -> Optional[tuple[float, list[dict]]]: ...
    async def option_quotes(self, symbols: Sequence[str]) -> dict[str, tuple[float, float]]: ...
    # optional: {ticker: prior regular close} — one batched quote call at day start
    # async def prev_closes(self, tickers: Sequence[str]) -> dict[str, float]: ...


@dataclass
class Deps:
    """Everything the loop talks to. Every field is injected; tests pass fakes."""
    may_act: Callable[[], bool]
    researcher: Any                                  # research.Researcher (or fake: .explain, .ledger, .calls)
    calendar: TradingCalendar = field(default_factory=TradingCalendar)
    settings_loader: Optional[Callable[[], Awaitable[LoadResult]]] = None
    tape: Any = None                                 # live_tape.LiveTape
    stream: Any = None                               # stream.TradierStream
    market: Optional[MarketData] = None
    paper: Any = None                                # paper.PaperAccount
    store: Any = None                                # store.PathAStore
    pick_play: Optional[Callable[..., Any]] = None   # plays.pick_play
    net_quote: Optional[Callable[..., Any]] = None   # plays.net_quote
    grade_signal: Optional[Callable[..., Any]] = None
    grade_trade: Optional[Callable[..., Any]] = None
    write_grades: Optional[Callable[..., Awaitable[Any]]] = None
    news_item_from_row: Optional[Callable[..., Optional[NewsItem]]] = None
    regime: Optional[Callable[[datetime], Awaitable[Optional[Direction]]]] = None
    binary_events: Optional[Callable[[str, datetime], Sequence[tuple[datetime, str]]]] = None
    profiles: Any = None                             # {EventType: ReactionProfile} (lab-learned)
    clock: Callable[[], datetime] = _utcnow


def default_deps(*, may_act: Callable[[], bool], **kw: Any) -> Deps:
    """Deps with the team's real pure functions bound (lazy imports: this module
    imports cleanly before plays/grade/webhook exist). Clients are still injected."""
    from app.path_a import research
    d = Deps(may_act=may_act, researcher=kw.pop("researcher", None) or research.Researcher(), **kw)
    try:
        from app.path_a import plays
        d.pick_play = d.pick_play or plays.pick_play
        d.net_quote = d.net_quote or plays.net_quote
    except ImportError:
        pass
    try:
        from app.path_a import grade
        d.grade_signal = d.grade_signal or grade.grade_signal
        d.grade_trade = d.grade_trade or getattr(grade, "grade_trade", None)
        d.write_grades = d.write_grades or grade.write_grades
    except ImportError:
        pass
    try:
        from app.path_a import webhook
        d.news_item_from_row = d.news_item_from_row or webhook.news_item_from_row
    except ImportError:
        pass
    return d


# =============================================================== state

@dataclass
class Trigger:
    ticker: str
    kind: str                                  # "breakout" | "event" | "replay"
    at: datetime
    breakout: Optional[Breakout] = None
    item: Optional[NewsItem] = None
    event_key: Optional[str] = None


@dataclass
class TickerState:
    state: str = "idle"                        # idle | running | quiet | watch | go
    last_run_at: Optional[datetime] = None
    last_had_breakout: bool = False
    running: bool = False
    pending: Optional[Trigger] = None
    last_decision: Optional[Decision] = None
    last_event_type: Optional[EventType] = None
    last_action: Optional[str] = None
    news: list[NewsItem] = field(default_factory=list)


@dataclass
class Tracked:
    """A signal or paper trade waiting for its close grade (§10)."""
    kind: str                                  # "signal" | "trade"
    ref_id: str
    ticker: str
    decision: Decision
    ref_price: Optional[float]
    shadow: bool
    trade: Any = None


@dataclass
class PendingEntry:
    """A paper entry waiting for a tradable quote (spreads blow out at the start)."""
    idea: Any
    decision: Decision
    plan: Any
    tca: dict
    event_type: EventType
    until: datetime


COUNTERS = ("triggers", "dropped_gate", "dropped_debounce", "dropped_ticker", "coalesced",
            "runs", "explain_errors", "cost_cap_refusals", "signals", "go", "paper_opened",
            "paper_rejected", "paper_closed", "shadow_ideas", "grades_written", "store_failures")


class PathALoop:
    """The orchestrator. Drive it with `start(app_state)` (background tasks), or
    step it deterministically in tests with `tick(now)` and `process(trigger)`."""

    def __init__(self, deps: Deps, settings: PathASettings = FAIL_CLOSED, *,
                 tick_s: float = 1.0, tape_tick_s: float = 5.0,
                 settings_refresh_s: float = 60.0, lease_poll_s: float = 5.0):
        self.d = deps
        self.s = settings
        self.tick_s = tick_s
        self.tape_tick_s = tape_tick_s
        self.settings_refresh_s = settings_refresh_s
        self.lease_poll_s = lease_poll_s
        self.settings_warnings: list[str] = []
        self.settings_source = "code"
        self.tickers: dict[str, TickerState] = {}
        self.auto_off: Optional[dict] = None           # {"reason", "at", "day"}
        self.consecutive_losses = 0
        self.counters = {k: 0 for k in COUNTERS}
        self.tracked: list[Tracked] = []
        self.pending_entries: dict[str, PendingEntry] = {}
        self.session: Optional[DaySession] = None
        self.stream_state: dict = {"running": False, "error": None}
        self._queue: Optional[asyncio.Queue] = None
        self._tasks: list[asyncio.Task] = []
        self._runs: set[asyncio.Task] = set()
        self._ticker_sem: Optional[asyncio.Semaphore] = None
        self._llm_sem: Optional[asyncio.Semaphore] = None
        self._sem_sizes = (0, 0)
        self._seen_breakouts: dict[tuple[str, datetime], None] = {}
        self._day_done: dict[str, date] = {}            # "flatten"/"grade"/"day_start" → day
        self._seeded_day: Optional[date] = None         # ledger day the cost seed succeeded for
        self._prev_close_day: Optional[date] = None     # ET day the tape's prev closes were set
        self._last: dict[str, float] = {}               # monotonic stamps per housekeeping job
        self._running = False
        self._app_state: Any = None
        self._apply_settings(settings)

    # ------------------------------------------------------------ settings --

    def _apply_settings(self, s: PathASettings) -> None:
        self.s = s
        led = getattr(self.d.researcher, "ledger", None)
        pol = getattr(led, "policy", None)
        if pol is not None:
            pol.daily_cap_usd = s.daily_cost_cap_usd
            pol.low_frac, pol.normal_frac, pol.breaking_frac = (
                s.cost_low_frac, s.cost_normal_frac, s.cost_breaking_frac)
        if hasattr(self.d.researcher, "max_concurrent"):
            self.d.researcher.max_concurrent = s.max_concurrent_llm
        for t in s.tickers:
            self.tickers.setdefault(t, TickerState())
        if self.d.stream is not None and hasattr(self.d.stream, "set_symbols"):
            try:
                self.d.stream.set_symbols(list(s.tickers))
            except Exception as e:                                # noqa: BLE001
                log.warning("path_a: set_symbols failed: %s", type(e).__name__)

    async def refresh_settings(self) -> LoadResult:
        """Reload `simmer_engine_settings.path_a` (fail closed on any failure)."""
        loader = self.d.settings_loader or load_settings
        try:
            res = await loader()
        except Exception as e:                                    # noqa: BLE001
            res = LoadResult(FAIL_CLOSED, [f"loader crashed: {type(e).__name__}"], "error")
        self.settings_warnings = list(res.warnings)
        self.settings_source = res.source
        self._apply_settings(res.settings)
        return res

    # ------------------------------------------------------------ gates --

    def _lease(self) -> bool:
        try:
            return bool(self.d.may_act())
        except Exception:                                         # noqa: BLE001
            return False

    def _day(self, now: datetime) -> date:
        return now.astimezone(ET).date()

    def _auto_off_active(self, now: datetime) -> bool:
        return bool(self.auto_off) and self.auto_off.get("day") == self._day(now)

    def trip_auto_off(self, reason: str, now: datetime) -> None:
        if not self._auto_off_active(now):
            log.warning("path_a AUTO-OFF: %s", reason)
            self.auto_off = {"reason": reason, "at": _iso(now), "day": self._day(now)}

    def reset_auto_off(self) -> None:
        """Admin reset (or the next day's pre-market start)."""
        self.auto_off = None
        self.consecutive_losses = 0

    async def _session(self, now: datetime) -> DaySession:
        day = self._day(now)
        if self.session is None or self.session.day != day:
            self.session = await self.d.calendar.session(day, self.s)
        return self.session

    async def gate(self, now: datetime) -> Optional[str]:
        """None when a new evaluation may run now, else the reason it may not."""
        if not self._lease():
            return "no_lease"
        if not self.s.enabled:
            return "disabled"
        if self._auto_off_active(now):
            return f"auto_off: {self.auto_off['reason']}"
        ph = (await self._session(now)).phase(now, self.s.grading_window_min)
        if ph not in ("premarket", "regular"):
            return f"session_{ph}"
        return None

    # ------------------------------------------------------------ inputs --

    def _queue_obj(self) -> asyncio.Queue:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self.s.queue_max)
        return self._queue

    def _accepting(self, ticker: str, now: datetime) -> bool:
        if not self._running or not self._lease() or not self.s.enabled:
            return False
        if self._auto_off_active(now):
            return False
        ph = self.session.phase(now, self.s.grading_window_min) if (
            self.session and self.session.day == self._day(now)) else None
        return ph in ("premarket", "regular") and ticker in self.s.tickers

    def on_breakout(self, b: Breakout) -> None:
        """Sync callback for `LiveTape(on_breakout=...)`. Never blocks or raises."""
        try:
            key = (b.ticker.upper(), b.ts)
            if key in self._seen_breakouts:
                return
            self._seen_breakouts[key] = None
            if len(self._seen_breakouts) > 2048:
                self._seen_breakouts.pop(next(iter(self._seen_breakouts)))
            if not self._accepting(b.ticker.upper(), self.d.clock()):
                self.counters["dropped_gate"] += 1
                return
            self._queue_obj().put_nowait(Trigger(b.ticker.upper(), "breakout", b.ts, breakout=b))
        except asyncio.QueueFull:
            log.warning("path_a: queue full — breakout for %s dropped", b.ticker)
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a: on_breakout failed: %s", type(e).__name__)

    def submit_event(self, ticker: str, item: NewsItem, event_key: str) -> bool:
        """Webhook intake (§9). True = queued for an immediate evaluation; False =
        not now (off-hours, disabled, no lease, unwatched) → intake stores it as
        deferred and the 04:00 replay picks it up."""
        t = (ticker or "").upper()
        now = self.d.clock()
        if not self._accepting(t, now):
            return False
        try:
            self._queue_obj().put_nowait(Trigger(t, "event", now, item=item, event_key=event_key))
            return True
        except asyncio.QueueFull:
            return False

    # ------------------------------------------------------------ dispatch --

    def _sems(self) -> tuple[asyncio.Semaphore, asyncio.Semaphore]:
        want = (self.s.max_concurrent_tickers, self.s.max_concurrent_llm)
        if self._ticker_sem is None or self._sem_sizes != want:
            # new limits apply to runs started from now on
            self._ticker_sem = asyncio.Semaphore(want[0])
            self._llm_sem = asyncio.Semaphore(want[1])
            self._sem_sizes = want
        return self._ticker_sem, self._llm_sem

    def _debounced(self, st: TickerState, trig: Trigger) -> bool:
        if st.last_run_at is None:
            return False
        if (trig.at - st.last_run_at).total_seconds() >= self.s.debounce_s:
            return False
        # a breakout may follow an event-only run: the tape is new evidence
        return not (trig.breakout is not None and not st.last_had_breakout)

    async def dispatch(self, trig: Trigger) -> Optional[asyncio.Task]:
        """Apply debounce / coalescing and start the run (a task), or drop it."""
        self.counters["triggers"] += 1
        if trig.ticker not in self.s.tickers:
            self.counters["dropped_ticker"] += 1
            return None
        st = self.tickers.setdefault(trig.ticker, TickerState())
        if trig.item is not None:
            self._add_news(st, trig.item)
        if st.running:
            # one pending run per ticker; a breakout outranks an event
            if st.pending is None or trig.breakout is not None or st.pending.breakout is None:
                st.pending = trig
            self.counters["coalesced"] += 1
            return None
        if self._debounced(st, trig):
            self.counters["dropped_debounce"] += 1
            return None
        st.running = True
        task = asyncio.create_task(self._run_guarded(trig))
        self._runs.add(task)
        task.add_done_callback(self._runs.discard)
        return task

    async def _run_guarded(self, trig: Trigger) -> None:
        st = self.tickers[trig.ticker]
        try:
            await self.process(trig)
        except Exception as e:                                    # noqa: BLE001
            log.exception("path_a: pipeline crashed for %s: %s", trig.ticker, type(e).__name__)
            self.trip_auto_off(f"pipeline crash ({type(e).__name__})", self.d.clock())
        finally:
            st.running = False
            nxt, st.pending = st.pending, None
            if nxt is not None and self._running:
                # its news item was stored when it was coalesced
                await self.dispatch(replace(nxt, at=self.d.clock(), item=None))

    def _add_news(self, st: TickerState, item: NewsItem) -> None:
        if any(n is item for n in st.news):
            return
        st.news.append(item)
        st.news = st.news[-50:]

    def _news_for(self, st: TickerState, now: datetime) -> list[NewsItem]:
        horizon = now - timedelta(hours=24)
        keep = [n for n in st.news if n.published_at is None or n.published_at >= horizon]
        st.news = keep
        return list(keep)

    # ------------------------------------------------------------ the pipeline --

    @staticmethod
    def move_desc(ticker: str, b: Optional[Breakout], now: datetime) -> str:
        """Code-built, numbers only (prompts.move_line; C5 — webhook text never
        enters a prompt here: webhook items reach research only as `feed`)."""
        if b is None:
            return (f"{ticker}: a breaking headline arrived at "
                    f"{now.astimezone(ET):%H:%M} ET; no tape break yet.")
        f = b.features
        extra = (f"It is {f.session_ret_pct:+.1f} % vs the prior close"
                 if f.session_ret_pct is not None else None)
        mins = max(1.0, (b.ts - b.move_start).total_seconds() / 60)
        return move_line(ticker, f.ret_pct, mins, b.ts, rel_volume=f.rel_volume or None,
                         session=b.session, sector_line=extra)

    async def _explain(self, trig: Trigger, b: Optional[Breakout], news: list[NewsItem],
                       now: datetime) -> Explanation:
        start = b.move_start if b is not None else (
            trig.item.published_at if trig.item and trig.item.published_at else now)
        window_start = min(start, now) - timedelta(minutes=self.s.explain_lookback_min)
        _, llm = self._sems()
        try:
            async with llm:
                return await asyncio.wait_for(
                    self.d.researcher.explain(
                        trig.ticker, self.move_desc(trig.ticker, b, now), window_start,
                        self.s.research_backend, now=now, prompt_version=self.s.prompt_version,
                        priority="breaking", feed=news or None),
                    timeout=self.s.explain_timeout_s)
        except asyncio.TimeoutError:
            err = "timeout"
        except Exception as e:                                    # noqa: BLE001
            err = f"explain_crash: {type(e).__name__}"
        return self._refused(trig.ticker, now, err)

    def _refused(self, ticker: str, now: datetime, err: str) -> Explanation:
        """'Research unavailable' without a call (decide treats it like cost_cap)."""
        return Explanation(ticker=ticker, asked_at=now, event_type=EventType.NONE,
                           cause="research unavailable", direction="none", novelty=0.0,
                           credibility=0.0, sources=[], prompt_version=self.s.prompt_version,
                           backend=self.s.research_backend, latency_s=0.0, error=err)

    async def _regime(self, now: datetime) -> Optional[Direction]:
        if self.d.regime is None:
            return None
        try:
            return await self.d.regime(now)
        except Exception:                                         # noqa: BLE001
            return None

    async def process(self, trig: Trigger) -> Optional[Decision]:
        """One pipeline run for one ticker (§5A steps 2–5). Returns the decision,
        or None when a gate stopped it before deciding."""
        now = self.d.clock()
        reason = await self.gate(now)
        st = self.tickers.setdefault(trig.ticker, TickerState())
        if reason is not None:
            self.counters["dropped_gate"] += 1
            st.last_action = f"skipped: {reason}"
            return None
        tsem, _ = self._sems()
        async with tsem:
            return await self._process(trig, st, now)

    async def _process(self, trig: Trigger, st: TickerState, now: datetime) -> Decision:
        self.counters["runs"] += 1
        st.last_run_at = trig.at
        st.state = "running"
        b = trig.breakout
        if b is None and self.d.tape is not None:
            try:
                b = self.d.tape.latest_breakout_view(trig.ticker, now)
            except Exception:                                     # noqa: BLE001
                b = None
        st.last_had_breakout = trig.breakout is not None
        news = self._news_for(st, now)

        # 2. explain — the "why did it move" call (priority breaking, §11). Fail
        # closed on the cap: no call until today's spend is seeded from the store
        # (a restart must not reset the cap to $0) — the same refusal as cost_cap.
        n_calls = len(getattr(self.d.researcher, "calls", []) or [])
        if not self.ledger_seeded(now):
            await self.seed_cost_ledger(now)
        if self.ledger_seeded(now):
            ex = await self._explain(trig, b, news, now)
        else:
            ex = self._refused(trig.ticker, now, "ledger_unseeded")
        await self._persist_llm_calls(n_calls, now)
        if ex.error:
            self.counters["explain_errors"] += 1
            if ex.error in ("cost_cap", "ledger_unseeded"):
                self.counters["cost_cap_refusals"] += 1

        # 3–4. decide (code)
        now = self.d.clock()
        regime = await self._regime(now)
        dec = decide(b, ex, news, regime, self.d.profiles, now, self.s.decide_settings())
        if not dec.ticker:
            dec.ticker = trig.ticker
        event_type = (ex.event_type if not ex.error and ex.event_type != EventType.NONE
                      else trig.item.event_type if trig.item else EventType.NONE)
        st.last_decision, st.last_event_type, st.state = dec, event_type, dec.state
        self.counters["signals"] += 1
        if dec.state == "go":
            self.counters["go"] += 1

        # 5. act — paper or shadow
        action, play = await self._act(trig, st, dec, ex, b, event_type, now)
        st.last_action = action

        sig_id = f"{dec.ticker}|{dec.ts.isoformat()}|{dec.rule_version}"   # = grade.signal_id
        ref = self._last_price(trig.ticker)
        if dec.state in ("go", "watch"):
            self.tracked.append(Tracked("signal", sig_id, trig.ticker, dec, ref, self.s.shadow))
        await self._save("save_signal", self._signal_row(trig, dec, ex, b, event_type, action, play))
        await self._save("save_run", {
            "ticker": trig.ticker, "stage": "pipeline", "started_at": _iso(trig.at),
            "finished_at": _iso(self.d.clock()), "status": "ok",
            "output": {"trigger": trig.kind, "state": dec.state, "action": action,
                       "explain_error": ex.error}})
        return dec

    async def _act(self, trig: Trigger, st: TickerState, dec: Decision, ex: Explanation,
                   b: Optional[Breakout], event_type: EventType, now: datetime
                   ) -> tuple[str, Optional[dict]]:
        if dec.state != "go":
            return f"none ({dec.state})", None
        pb = get_playbook(event_type, self.s.playbooks)
        if not pb.enabled or dec.conviction < pb.min_conviction:
            return f"no trigger ({event_type.value} playbook)", None
        sess = await self._session(now)
        if sess.phase(now, self.s.grading_window_min) != "regular":
            # §8.4: options don't trade pre-market at Tradier; no fill, no REST (C4)
            return "premarket go: no option fill before the open", None
        if now >= sess.flatten_at(self.s.flatten_before_close_min):
            return "after the flatten time: no new trade", None
        if self.d.market is None or self.d.pick_play is None:
            return "no market data / plays wired", None
        if in_tradier_quiet(now, self.s):
            return "tradier quiet window (C4)", None
        try:
            got = await self.d.market.chain(trig.ticker)
        except Exception as e:                                    # noqa: BLE001
            got = None
            log.warning("path_a: chain read failed for %s: %s", trig.ticker, type(e).__name__)
        if not got:
            return "no option chain", None
        spot, chain = got
        rel_vol = b.features.rel_volume if b is not None else None
        idea = self.d.pick_play(dec, chain, spot, today=self._day(now), event_type=event_type,
                                rel_volume=rel_vol,
                                max_loss_per_trade_usd=self.s.risk_limits()["max_loss_per_trade_usd"],
                                settings=dict(self.s.plays) or None,
                                playbook_overrides=self.s.playbooks or None)
        play = idea.to_dict() if idea is not None and hasattr(idea, "to_dict") else None
        if idea is None or getattr(idea, "skip_reason", None):
            return f"no play: {getattr(idea, 'skip_reason', None) or 'none'}", play
        plan = exit_plan_for(event_type, self.s.exit_plan, self.s.playbooks)
        if not self.s.acting or self.d.paper is None:
            self.counters["shadow_ideas"] += 1
            return "shadow: would trade (paper off)", play
        if not self._lease():
            return "no lease: not opened", play
        acct = self.d.paper
        day = self._day(now)
        checks = pretrade_checks(
            bid=idea.bid, ask=idea.ask, ask_size=idea.ask_size, contracts=idea.contracts,
            open_count=len(acct.open_trades()), trades_today_ticker=acct.trades_today(trig.ticker, day),
            pnl_today_usd=acct.pnl_today(day), now=now,
            events=self._binary_events(trig.ticker, now), max_hold_min=plan.max_hold_min,
            limits={**self.s.risk_limits(),
                    **({"max_spread_pct": idea.max_spread_pct}
                       if getattr(idea, "max_spread_pct", None) else {})})
        ok, fails = all_passed(checks)
        if not ok:
            return "risk checks failed: " + "; ".join(fails), play
        tca = {"news_at": _iso(self._news_at(ex, trig)),
               "detected_at": _iso(b.ts if trig.breakout is not None else None),
               "decided_at": _iso(dec.ts)}
        pe = PendingEntry(idea, dec, plan, tca, event_type,
                          until=now + timedelta(seconds=self.s.entry_retry_s))
        opened = await self._try_open(trig.ticker, pe, idea.bid, idea.ask, now)
        if opened:
            return "paper opened" + (" (shadow)" if self.s.shadow else ""), play
        self.pending_entries[trig.ticker] = pe
        return f"paper entry pending: {getattr(acct, 'last_reject', None) or 'not tradable'}", play

    async def _try_open(self, ticker: str, pe: PendingEntry, bid: Optional[float],
                        ask: Optional[float], now: datetime) -> bool:
        if bid is None or ask is None:
            return False
        sess = await self._session(now)
        trade = await self.d.paper.open(pe.idea, pe.decision, bid=bid, ask=ask, ts=now,
                                        plan=pe.plan, session_close=sess.close, tca=pe.tca,
                                        shadow=self.s.shadow, event_type=pe.event_type)
        if trade is None:
            self.counters["paper_rejected"] += 1
            return False
        self.counters["paper_opened"] += 1
        self.tracked.append(Tracked("trade", str(getattr(trade, "trade_id", "")), ticker,
                                    pe.decision, self._last_price(ticker), self.s.shadow, trade))
        return True

    def _news_at(self, ex: Explanation, trig: Trigger) -> Optional[datetime]:
        times = [s.published_at for s in ex.sources if s.verified and s.published_at]
        if trig.item is not None and trig.item.published_at is not None:
            times.append(trig.item.published_at)
        return min(times) if times else None

    def _binary_events(self, ticker: str, now: datetime) -> list:
        if self.d.binary_events is None:
            return []
        try:
            return list(self.d.binary_events(ticker, now) or [])
        except Exception:                                         # noqa: BLE001
            return [(now, "binary-event calendar unavailable")]   # fail closed

    def _last_price(self, ticker: str) -> Optional[float]:
        fn = getattr(self.d.tape, "last_price", None)
        try:
            return fn(ticker) if fn else None
        except Exception:                                         # noqa: BLE001
            return None

    # ------------------------------------------------------------ persistence --

    async def _save(self, method: str, row: dict) -> bool:
        fn = getattr(self.d.store, method, None)
        if fn is None or not self._lease():
            return False
        try:
            ok = bool(await fn(row))
        except Exception:                                         # noqa: BLE001
            ok = False
        if not ok:
            self.counters["store_failures"] += 1
        return ok

    async def _persist_llm_calls(self, since_index: int, now: datetime) -> None:
        calls = list(getattr(self.d.researcher, "calls", []) or [])[since_index:]
        for c in calls:
            await self._save("save_llm_call", {**c, "ts": _iso(now)})

    def _signal_row(self, trig: Trigger, dec: Decision, ex: Explanation,
                    b: Optional[Breakout], event_type: EventType, action: str,
                    play: Optional[dict]) -> dict:
        bo = None
        if b is not None:
            f = b.features
            bo = {"ts": _iso(b.ts), "move_start": _iso(b.move_start), "direction": b.direction,
                  "session": b.session, "ret_pct": f.ret_pct, "session_ret_pct": f.session_ret_pct,
                  "move_z": f.move_z, "rel_volume": f.rel_volume,
                  "rel_volume_premove": f.rel_volume_premove,
                  "imbalance": f.buy_sell_imbalance, "from_detector": trig.breakout is not None}
        return {
            "ticker": dec.ticker, "ts": _iso(dec.ts), "state": dec.state,
            "direction": dec.direction, "conviction": dec.conviction,
            "size": dec.expected_move_pct, "horizon_min": dec.horizon_min,
            "reasons": list(dec.reasons),
            "sources": [{"url": s.url, "publisher": s.publisher,
                         "published_at": _iso(s.published_at), "verified": s.verified,
                         "origin": s.origin} for s in ex.sources],
            "shadow": self.s.shadow, "rule_version": dec.rule_version,
            "detail": {
                "signal_id": f"{dec.ticker}|{dec.ts.isoformat()}|{dec.rule_version}",
                "trigger": trig.kind, "event_key": trig.event_key, "character": dec.character,
                "event_type": event_type.value, "action": action, "play": play, "breakout": bo,
                "explain": {"event_type": ex.event_type.value, "cause": ex.cause,
                            "direction": ex.direction, "novelty": ex.novelty,
                            "credibility": ex.credibility, "backend": ex.backend,
                            "prompt_version": ex.prompt_version, "latency_s": ex.latency_s,
                            "cost_usd": ex.cost_usd, "error": ex.error,
                            "nothing_found": ex.nothing_found, "flags": list(ex.flags)}}}

    def _ledger_day(self, now: datetime) -> Optional[date]:
        led = getattr(self.d.researcher, "ledger", None)
        try:
            return led.day_key(now) if led is not None else None
        except Exception:                                         # noqa: BLE001
            return None

    def ledger_seeded(self, now: datetime) -> bool:
        """True once today's spend (ledger day, 04:00 ET reset) was read from the
        store. Until then every research call is refused (fail closed, §11)."""
        k = self._ledger_day(now)
        return k is not None and self._seeded_day == k

    async def seed_cost_ledger(self, now: datetime) -> Optional[float]:
        """§11 P1: the cap survives a restart — add today's booked spend (since
        the ledger day's 04:00 ET start) from pa_llm_calls to the in-memory ledger.
        None = not seeded (no store / read failed): research stays refused and
        the housekeeper retries on every tick."""
        led = getattr(self.d.researcher, "ledger", None)
        fn = getattr(self.d.store, "llm_spend_since", None)
        if led is None or fn is None:
            return None
        local = now.astimezone(ET)
        start_day = local.date() if local.time() >= time(4, 0) else local.date() - timedelta(days=1)
        try:
            spent = await fn(_at(start_day, time(4, 0)))
        except Exception:                                         # noqa: BLE001
            spent = None
        try:
            spent = float(spent) if spent is not None else None
        except (TypeError, ValueError):
            spent = None
        if spent is None or spent != spent or spent < 0:
            return None
        already = led.spent(now)
        if spent > already:
            led.add(spent - already, now)
        self._seeded_day = self._ledger_day(now)
        return spent

    async def seed_prev_closes(self, day: date, now: Optional[datetime] = None
                               ) -> Optional[int]:
        """The live tape's reference close for the day-move route (§5A step 1):
        one batched REST quote call per day (`market.prev_closes`, optional).
        Deferred inside the Tradier quiet window (C4, e.g. a restart at 08:00 →
        09:30). None = not done yet (deferred or failed; retried next tick)."""
        fn = getattr(self.d.market, "prev_closes", None)
        setter = getattr(self.d.tape, "set_prev_close", None)
        if fn is None or setter is None or not self.s.tickers:
            self._prev_close_day = day
            return 0
        if in_tradier_quiet(now or self.d.clock(), self.s):
            return None
        try:
            got = await fn(list(self.s.tickers)) or {}
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a: prev close read failed: %s", type(e).__name__)
            return None
        self._prev_close_day = day
        n = 0
        for t, px in got.items():
            if isinstance(px, (int, float)) and px > 0:
                setter(str(t).upper(), float(px), day)
                n += 1
        return n

    # ------------------------------------------------------------ housekeeping --

    def _due(self, job: str, every_s: float) -> bool:
        t = _time.monotonic()
        if t - self._last.get(job, -1e18) >= every_s:
            self._last[job] = t
            return True
        return False

    def _once_per_day(self, job: str, day: date) -> bool:
        if self._day_done.get(job) == day:
            return False
        self._day_done[job] = day
        return True

    async def tick(self, now: Optional[datetime] = None, *, force: bool = False) -> dict:
        """One housekeeping step: feed tape clock, feed health, day start (auto-off
        reset, cost seed, 04:00 replay), paper exits, flatten, close grading.
        `force` runs every timed job regardless of its cadence (tests)."""
        now = now or self.d.clock()
        done: dict[str, Any] = {}
        if force or self._due("settings", self.settings_refresh_s):
            await self.refresh_settings()
            done["settings"] = self.settings_source
        if not self._lease():
            await self._stop_stream()
            return {**done, "skipped": "no_lease"}
        sess = await self._session(now)
        ph = sess.phase(now, self.s.grading_window_min)
        day = sess.day
        done["phase"] = ph
        await self._manage_stream(ph)
        if not self.s.enabled:
            return {**done, "skipped": "disabled"}

        if ph in ("premarket", "regular"):
            # retried every tick until they succeed (fail closed / C4-deferred)
            if not self.ledger_seeded(now):
                done["seed"] = await self.seed_cost_ledger(now)
            if self._prev_close_day != day:
                done["prev_close"] = await self.seed_prev_closes(day, now)
        if ph in ("premarket", "regular") and self._once_per_day("day_start", day):
            if self.auto_off and self.auto_off.get("day") != day:
                self.reset_auto_off()
            done["replay"] = await self.replay_deferred(now)

        if ph in ("premarket", "regular") and self.d.tape is not None and (
                force or self._due("tape", self.tape_tick_s)):
            try:
                for b in self.d.tape.tick(now) or []:
                    self.on_breakout(b)
            except Exception as e:                                # noqa: BLE001
                log.warning("path_a: tape tick failed: %s", type(e).__name__)

        if ph in ("premarket", "regular"):
            fault = self.feed_fault(now, ph)
            if fault:
                self.trip_auto_off(f"feed fault: {fault}", now)
                done["feed_fault"] = fault

        if ph == "regular" and (force or self._due("paper", self.s.paper_tick_s)):
            done["paper"] = await self.paper_tick(now)
        if ph in ("regular", "grading", "after") and sess.close is not None \
                and now >= sess.flatten_at(self.s.flatten_before_close_min) \
                and self._once_per_day("flatten", day):
            done["flatten"] = await self.flatten(now)
        if ph == "grading" and self._once_per_day("grade", day):
            done["graded"] = await self.grade_day(now)
        return done

    def feed_fault(self, now: datetime, phase: Phase) -> Optional[str]:
        """A data/feed fault (§5C auto-off): stream fatal/fault, or no message for
        `feed_stale_s` in the regular session (pre-market can be quiet)."""
        if self.d.stream is None or not self.stream_state.get("running"):
            return self.stream_state.get("error")
        try:
            h = self.d.stream.health() or {}
        except Exception as e:                                    # noqa: BLE001
            return f"health() failed: {type(e).__name__}"
        if h.get("fatal"):
            return f"stream fatal: {h.get('fault') or 'unknown'}"
        if h.get("fault"):
            return str(h["fault"])
        if phase == "regular":
            last = h.get("last_msg_at")
            try:
                last_dt = datetime.fromisoformat(last) if isinstance(last, str) else last
            except ValueError:
                last_dt = None
            if last_dt is None:
                return None if self.stream_state.get("since") and (
                    now - self.stream_state["since"]).total_seconds() < self.s.feed_stale_s \
                    else "no stream message yet"
            if (now - last_dt).total_seconds() > self.s.feed_stale_s:
                return f"stream silent {int((now - last_dt).total_seconds())} s"
        return None

    async def _manage_stream(self, phase: Phase) -> None:
        want = (self.s.enabled and self._lease() and phase in ("premarket", "regular", "grading")
                and bool(self.s.tickers))
        if want and not self.stream_state.get("running") and self.d.stream is not None \
                and not self.stream_state.get("fatal"):
            try:
                self.d.stream.set_symbols(list(self.s.tickers))
                await self.d.stream.start()
                self.stream_state = {"running": True, "error": None, "since": self.d.clock()}
            except Exception as e:                                # noqa: BLE001
                # StreamFatal (no dedicated token, session conflict) → no retry today
                self.stream_state = {"running": False, "fatal": True,
                                     "error": f"stream start failed: {type(e).__name__}"}
        elif not want:
            await self._stop_stream()

    async def _stop_stream(self) -> None:
        if self.d.stream is not None and self.stream_state.get("running"):
            try:
                await self.d.stream.stop()
            except Exception:                                     # noqa: BLE001
                pass
        if self.stream_state.get("running"):
            self.stream_state = {"running": False, "error": None}

    async def replay_deferred(self, now: datetime) -> int:
        """§9: events stored off-hours are evaluated at 04:00. Returns triggers queued."""
        fn = getattr(self.d.store, "pending_events", None)
        if fn is None:
            return 0
        rows = await fn(now - timedelta(hours=24))
        if not rows:
            return 0
        queued = 0
        per_ticker: dict[str, Trigger] = {}
        for row in rows:
            for t in row.get("matched_tickers") or []:
                t = str(t).upper()
                if t not in self.s.tickers or self.d.news_item_from_row is None:
                    continue
                try:
                    item = self.d.news_item_from_row(row, t, row.get("credibility", 0.6))
                except Exception:                                 # noqa: BLE001
                    item = None
                if item is None:
                    continue
                self._add_news(self.tickers.setdefault(t, TickerState()), item)
                per_ticker[t] = Trigger(t, "replay", now, item=None,
                                        event_key=f"{row.get('source')}:{row.get('event_id')}")
            mark = getattr(self.d.store, "mark_event_evaluated", None)
            if mark is not None and row.get("source") and row.get("event_id"):
                await mark(row["source"], row["event_id"])
        for trig in per_ticker.values():
            try:
                self._queue_obj().put_nowait(trig)
                queued += 1
            except asyncio.QueueFull:
                break
        return queued

    async def paper_tick(self, now: datetime) -> dict:
        """Mark open paper trades to their premium (exits run inside paper), retry
        pending entries, count consecutive losses (§5C auto-off)."""
        acct = self.d.paper
        if acct is None or self.d.market is None or self.d.net_quote is None:
            return {}
        if in_tradier_quiet(now, self.s):
            return {"skipped": "tradier_quiet"}
        open_trades = list(acct.open_trades())
        symbols = sorted({lg.symbol for t in open_trades for lg in t.legs}
                         | {lg.symbol for pe in self.pending_entries.values() for lg in pe.idea.legs})
        if not symbols:
            return {"open": 0}
        try:
            quotes = await self.d.market.option_quotes(symbols)
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a: option quotes failed: %s", type(e).__name__)
            return {"error": "quotes"}
        closed = []
        for t in open_trades:
            nq = self.d.net_quote(t.legs, quotes)
            if nq is None:
                continue
            dec = self.tickers.get(t.ticker, TickerState()).last_decision
            keep = bool(dec and dec.character == "trend_day" and dec.state in ("go", "watch")
                        and dec.direction == getattr(t, "direction", dec.direction))
            after = await acct.on_premium(t.trade_id, ts=now, bid=nq[0], ask=nq[1],
                                          keep_runner=keep)
            if after is not None and getattr(after, "status", "") == "closed":
                closed.append(after)
        for ticker, pe in list(self.pending_entries.items()):
            if now > pe.until:
                self.pending_entries.pop(ticker)
                continue
            nq = self.d.net_quote(pe.idea.legs, quotes)
            if nq and await self._try_open(ticker, pe, nq[0], nq[1], now):
                self.pending_entries.pop(ticker)
        self.record_closed(closed, now)
        return {"open": len(open_trades), "closed": len(closed)}

    def record_closed(self, closed: Sequence[Any], now: datetime) -> None:
        for t in sorted(closed, key=lambda x: getattr(x, "closed_at", None) or now):
            self.counters["paper_closed"] += 1
            pnl = getattr(t, "net_usd", None)
            if pnl is None:
                pnl = getattr(t, "realised_usd", 0.0) or 0.0
            self.consecutive_losses = self.consecutive_losses + 1 if pnl < 0 else 0
            if self.consecutive_losses >= self.s.auto_off_losses:
                self.trip_auto_off(f"{self.consecutive_losses} consecutive paper losses", now)

    async def flatten(self, now: datetime) -> int:
        """Close every paper position at close − 5 min (15:55; half day 12:55)."""
        self.pending_entries.clear()
        if self.d.paper is None:
            return 0
        marks: dict[str, tuple] = {}
        open_trades = list(self.d.paper.open_trades())
        if open_trades and self.d.market is not None and self.d.net_quote is not None:
            try:
                quotes = await self.d.market.option_quotes(
                    sorted({lg.symbol for t in open_trades for lg in t.legs}))
                for t in open_trades:
                    nq = self.d.net_quote(t.legs, quotes)
                    if nq is not None:
                        marks[t.trade_id] = nq
            except Exception as e:                                # noqa: BLE001
                log.warning("path_a: flatten quotes failed: %s", type(e).__name__)
        closed = await self.d.paper.close_all(now, reason="hard_exit", marks=marks) or []
        self.record_closed(list(closed), now)
        return len(closed)

    async def grade_day(self, now: datetime) -> int:
        """§10: grade the day's go/watch calls and paper trades (+15/+30/+60/close)
        from the live tape's 1-min bars (no Tradier REST). Returns rows written."""
        if self.d.grade_signal is None or self.d.tape is None:
            return 0
        sess = await self._session(now)
        rows: list[dict] = []
        day = sess.day
        keep: list[Tracked] = []
        for tr in self.tracked:
            if self._day(tr.decision.ts) != day:
                continue                                 # an older day's leftover: dropped
            try:
                bars: list[Bar] = list(self.d.tape.bars(tr.ticker, tr.decision.ts, sess.close) or [])
            except Exception:                                     # noqa: BLE001
                bars = []
            try:
                if tr.kind == "signal":
                    got = self.d.grade_signal(tr.decision, bars, now=now, ref_price=tr.ref_price,
                                              close_ts=sess.close, subject_id=tr.ref_id,
                                              shadow=tr.shadow)
                elif self.d.grade_trade is not None:
                    got = self.d.grade_trade(tr.trade, bars, now=now, close_ts=sess.close,
                                             ref_price=tr.ref_price)
                else:
                    got = []
            except Exception as e:                                # noqa: BLE001
                log.warning("path_a: grading %s failed: %s", tr.ref_id, type(e).__name__)
                keep.append(tr)
                continue
            rows.extend(got or [])
        self.tracked = keep
        if rows and self.d.write_grades is not None and self.d.store is not None and self._lease():
            try:
                await self.d.write_grades(self.d.store, rows)
                self.counters["grades_written"] += len(rows)
            except Exception:                                     # noqa: BLE001
                self.counters["store_failures"] += 1
        return len(rows)

    # ------------------------------------------------------------ status --

    def status(self) -> dict:
        """JSON-safe snapshot for GET /simmer/path-a/status."""
        now = self.d.clock()
        led = getattr(self.d.researcher, "ledger", None)
        try:
            spent = round(led.spent(now), 4) if led is not None else None
        except Exception:                                         # noqa: BLE001
            spent = None
        try:
            # no stream wired = webhook-only mode (PATH_A_STREAM_SOURCE=off): never a feed fault
            feed = dict(self.d.stream.health() or {}) if self.d.stream is not None else "off"
        except Exception:                                         # noqa: BLE001
            feed = {"error": "health() failed"}
        tickers = {}
        for t, st in self.tickers.items():
            dec = st.last_decision
            tickers[t] = {
                "state": st.state, "running": st.running,
                "last_run_at": _iso(st.last_run_at), "last_action": st.last_action,
                "debounced_until": _iso(st.last_run_at + timedelta(seconds=self.s.debounce_s))
                if st.last_run_at else None,
                "pending_entry": t in self.pending_entries,
                "last_decision": None if dec is None else {
                    "ts": _iso(dec.ts), "state": dec.state, "direction": dec.direction,
                    "conviction": dec.conviction, "character": dec.character,
                    "expected_move_pct": dec.expected_move_pct, "horizon_min": dec.horizon_min,
                    "event_type": st.last_event_type.value if st.last_event_type else None,
                    "reasons": list(dec.reasons[:6])}}
        ao = None if not self.auto_off else {k: (v.isoformat() if isinstance(v, date) else v)
                                              for k, v in self.auto_off.items()}
        return {
            "running": self._running, "lease": self._lease(),
            "settings": self.s.public(), "settings_source": self.settings_source,
            "settings_warnings": list(self.settings_warnings),
            "session": self.session.public() if self.session else None,
            "phase": self.session.phase(now, self.s.grading_window_min) if self.session
            and self.session.day == self._day(now) else None,
            "auto_off": ao, "consecutive_losses": self.consecutive_losses,
            "paper_mode": self.s.paper_mode,
            "costs": {"spent_usd": spent, "cap_usd": self.s.daily_cost_cap_usd,
                      "seeded": self.ledger_seeded(now)},
            "feed": feed, "stream": {k: v for k, v in self.stream_state.items() if k != "since"},
            "queue": self._queue.qsize() if self._queue is not None else 0,
            "tracked_for_grading": len(self.tracked),
            "counters": dict(self.counters), "tickers": tickers,
        }

    # ------------------------------------------------------------ lifecycle --

    async def start(self, app_state: Any = None, *, background: bool = True) -> None:
        """Start the background tasks (idempotent). Registers `app_state.path_a_loop`
        so the API can reach `submit_event` / `status`. Nothing else is touched.
        `background=False` (tests) accepts inputs but starts no task: drive it
        with `tick()` and `drain()`."""
        if self._running:
            return
        self._running = True
        self._app_state = app_state
        if app_state is not None:
            try:
                setattr(app_state, "path_a_loop", self)
            except Exception:                                     # noqa: BLE001
                pass
        await self.refresh_settings()
        self._last["settings"] = _time.monotonic()
        self._queue_obj()
        if background:
            self._tasks = [asyncio.create_task(self._consume(), name="path_a.consume"),
                           asyncio.create_task(self._housekeep(), name="path_a.housekeep")]

    async def stop(self) -> None:
        """Cancel tasks and in-flight runs, stop the stream. Paper positions are
        left as they are (simulated; the next start manages them again)."""
        self._running = False
        tasks = self._tasks + list(self._runs)
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):           # noqa: BLE001
                pass
        self._tasks.clear()
        await self._stop_stream()
        if self._app_state is not None and getattr(self._app_state, "path_a_loop", None) is self:
            try:
                delattr(self._app_state, "path_a_loop")
            except Exception:                                     # noqa: BLE001
                pass

    async def _consume(self) -> None:
        q = self._queue_obj()
        while self._running:
            trig = await q.get()
            try:
                await self.dispatch(trig)
            except Exception as e:                                # noqa: BLE001
                log.warning("path_a: dispatch failed: %s", type(e).__name__)

    async def _housekeep(self) -> None:
        while self._running:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                log.warning("path_a: housekeeping failed: %s", type(e).__name__)
            await asyncio.sleep(self.tick_s)

    async def drain(self) -> None:
        """Tests: dispatch everything queued and wait for every run to finish."""
        q = self._queue_obj()
        while True:
            while not q.empty():
                await self.dispatch(q.get_nowait())
            live = [t for t in self._runs if not t.done()]
            if not live:
                await asyncio.sleep(0)            # let done-callbacks / follow-ups run
                if q.empty() and not any(not t.done() for t in self._runs):
                    return
                continue
            await asyncio.gather(*live, return_exceptions=True)
