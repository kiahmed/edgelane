"""ListenService — runs the Path A2 listeners end to end (spec §18). Stage 1: listen only.

One supervisor task (``run``) owns everything:

- **Lease.** Parts run only while this process holds the Simmer lease
  (``may_act``, polled every ``poll_s``), like ``wiring.run_under_lease``.
  Losing the lease stops every listener and analyst, and the paper exits loop (the
  new holder resumes it from the ledger). The exits loop is the one part that runs
  outside the listening window and through a switch-off (only new entries stop).
- **Settings.** ``listen.settings.load()`` every ``refresh_s``. ``enabled`` False
  stops the listeners and analysts but keeps their state for the API. Each
  listener also has its own toggle.
- **Watched tickers.** The distinct symbols of active ``simmer_watchlist`` rows,
  read only and every ``refresh_s``. RQ rows are on users' watchlists, so RQ
  tickers are included.
- **Registry.** ``store.sources()`` every ``refresh_s`` (the switched-on rows are used, every row not removed is listed); the last
  good set is kept if a read fails. Together with the movers map it gives
  ``models.Targets``, which goes to every listener, the router and every other
  target sink.
- **Flow.** Each listener's ``run(emit)`` runs in its own task, restarted with a
  backoff if it ever returns. ``emit`` → ``router.route`` → each matched
  ticker's analyst ``submit``. Items for unknown tickers are dropped and counted.
- **Source map.** ``source_map_tick`` every ``source_map_s``, in its own task
  (never under the supervisor lock), cancelled when the parts stop. The rows it
  returns go to ``store.upsert_auto_sources``, which never overwrites a row.
- **X checks.** Auto X rows wait for an X user lookup (``x_verify``) before they
  become stream rules; also in its own task. The X handle count is capped
  (``x_max_handles``: manual rows first, then the desk's globals, then auto).
- **Market desk.** Posts by the global accounts (``pa_sources`` ticker ``'*'``)
  go to the desk, which may start an analyst on demand for a ticker nobody
  watches (``ensure_analyst``: for the ET day, inside the 60-ticker budget).
- **Listening window** (owner, 2026-12-22). Parts run only inside ``listen_start`` →
  ``listen_end`` ET on trading days (a half day ends at the early close —
  ``hours.MarketHours``). Outside it every listener task is cancelled (the X stream
  connection closes — its rules stay; the Alpaca socket closes; nothing is polled),
  the analysts and the desk stop, no on-demand analyst starts, and the LLM refuses
  every call (``TieredLLM(window_open=…)``). Grading follow-ups already running finish
  (their price reads go through the tape's ``refresh_bars``). The page and healthz
  show "closed until <next start>".
- **Closeout** at ``listen_end`` + 25 min, once per ET day (``pa_runs`` row stage
  ``listen_closeout`` — idempotent across restarts): grading stopped
  ("session_ended"), still-pending items closed ``unconfirmed`` ("session ended"),
  the day's Stage 1 summary written, the in-memory day (stories, on-demand tickers,
  the desk) cleared. A new day's first start clears it again — nothing carries over.
  At a start (inside or outside the window) the last trading day whose closeout is
  missing is closed out too (the engine was down or without the lease after 16:25).
- **Exclude.** The ``path_a_listen_exclude`` row's tickers (read every refresh; a failed
  or malformed read keeps the last good list), plus any old ``exclude`` key inside
  path_a_listen (read only) — never watched, even on a watchlist or RQ, and never
  started on demand; the 60-ticker cap counts after exclusion.

Nothing here raises out of ``run``, and one part failing never stops the others.
The concrete parts (teammates' classes) are assembled by ``build_listen``. The
service itself only sees the duck-typed surface documented on ``Parts``, so every
part tests with a fake.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time as _time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.listen import costs as costs_mod
from app.path_a.listen import coverage as coverage_mod
from app.path_a.listen import settings as listen_settings
from app.path_a.listen.models import BTC, COIN_SYMBOLS, DESK, RawItem, SourceRow, Targets, flow_id, result_of
from app.path_a.listen.etfs import BROAD_ETFS, INDEX_SYMBOLS, is_etf
from app.path_a.listen.hours import CLOSEOUT_AFTER
from app.path_a.listen.settings import FAIL_CLOSED, LISTENERS, ListenSettings

log = logging.getLogger("edgelane.path_a.listen.service")
ET = ZoneInfo("America/New_York")

TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
#: Index / data-only symbols are never watched by the listeners from the watchlist;
#: ETFs (SPY, QQQ, SMH …) may still get an on-demand analyst from the desk.
NOT_WATCHED = INDEX_SYMBOLS | BROAD_ETFS | {BTC}     # Bitcoin has its own listener (btc.py)
MAX_TICKERS = 60
RESTART_BACKOFF_S = (5.0, 15.0, 30.0, 60.0, 120.0)
TEST_EXITS_KEY = "exits:test"       # the test ledger's exits loop (same rule)
MOVE_EXITS_KEY = "exits:move"       # the confirmed-move book's exits loop (§18.35 c)
TRIAL_EXITS_KEY = "exits:trial:"    # + label: each trial rule's own exits loop (§18.29)
TEST_STATS_EVERY_S = 300.0          # the test ledger's totals are re-read this often
REPOS_KEY = "repos"                 # the repo watch: round the clock while the lease is held
BTC_EARS = ("x", "benzinga")         # the stocks' listeners Bitcoin keeps open at night
BTC_KEY = "btc"                     # Bitcoin: market hours, and round the clock when switched on
EXITS_KEY = "exits:paper"           # the news paper trades' exits loop (runs while the lease is held)
CLOSEOUT_RETRY_S = 60.0
STORED_ITEMS_HOLD_S = 60.0          # a ticker panel's stored rows are re-read after this
NUDGE_MIN_GAP_S = 3.0             # watchlist-changed refreshes started right away, at most
HOURS_PREFETCH_MAX_S = 10.0       # the calendar read inside a supervisor step
ROLL_OFF_MAX_S = 60.0             # the 90-day clean-up call
BUDGET_MAIL_RETRY_S = 600.0       # a "budget used up" mail that did not go out: next try
#: A listener in one of these states hears nothing and the admin is mailed (owner,
#: 2026-12-29: a refused key went unnoticed for 75 minutes). "down" reconnects by
#: itself, so it is mailed only once it has not been up for SOURCE_DOWN_GRACE_S; the
#: others need a person and are mailed at once.
SOURCE_FAULT_STATES = frozenset({"down", "no_key", "key_rejected", "no_credit"})
SOURCE_DOWN_GRACE_S = 300.0
SOURCE_MAIL_RETRY_S = 600.0       # a source mail that did not go out: next try
#: Listener key → the name on its pill.
SOURCE_NAMES = {"benzinga": "Benzinga", "x": "X", "edgar": "EDGAR", "wires": "Wires",
                "tape": "Volume watch", "options_flow": "Options flow"}
#: Fault state → (what the subject says, what to do about it).
SOURCE_FAULT_TEXT = {
    "down": ("is down", "It keeps trying to reconnect by itself. Nothing to do unless it "
             "stays down: the reason is below and on the pill."),
    "no_key": ("has no key", "It is switched on but no key is configured for it. Add the "
               "key to the config and restart the engine, or switch the listener off."),
    "key_rejected": ("had its key rejected", "The provider refuses the configured key or "
                     "app. It needs a new key in the config, then an engine restart."),
    "no_credit": ("is out of credit", "The provider's account has no credit left. Top it "
                  "up; the listener then starts again by itself."),
}
ARCHIVE_CLOSE_MAX_S = 300.0       # the closeout's last minute-data write, in all
STATE_CLOSE_MAX_S = 60.0          # the closeout's last ticker-state write, all tries
STATE_CLOSE_TRIES = 3             # a failed last write is tried again this often …
STATE_CLOSE_RETRY_S = 5.0         # … this far apart
STATE_WATCH_KEY = "once:ticker_watch"   # the watched marks of pa_ticker_state
SESSION_ENDED = "session ended — not confirmed inside the listening window"
SESSION_CUT = ("session ended — cut off by the close (heard within the confirm window "
               "of listen_end)")
#: past days the start looks back for a missing closeout (review LOW 3)
CLOSEOUT_LOOKBACK_DAYS = 10
#: pa_llm_calls stage groups in the closeout summary (LIKE patterns)
SPEND_STAGES = {"judge": "listen\\_judge%", "verdict": "listen\\_verdict",
                "why": "listen\\_why", "desk": "listen\\_desk%",
                "source_map": "listen\\_source\\_map%", "total": "listen\\_%"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _maybe(v: Any) -> Any:
    """Await a coroutine a duck-typed part returned; never a Task / Future. A real
    ``TickerAnalyst.start()`` / ``MarketDesk.start()`` returns its RUN task — awaiting
    that hung the supervisor at the first analyst start, so no listener ever started
    (found by the end-to-end sim, 2026-12-22; the unit fakes returned None)."""
    if isinstance(v, asyncio.Future):
        return v
    return await v if inspect.isawaitable(v) else v


def _iso(t: Optional[datetime]) -> Optional[str]:
    return t.isoformat() if t else None


def source_dict(s: SourceRow) -> dict:
    return {"ticker": s.ticker, "platform": s.platform, "handle": s.handle, "origin": s.origin,
            "weight": s.weight, "enabled": s.enabled, "label": s.label, "note": s.note}


def _x_rank(s: SourceRow) -> tuple:
    """Which X rows keep their place under the handle cap: manual, then the desk's
    globals, then auto by weight."""
    return (0 if s.origin == "manual" else 1 if s.ticker == DESK else 2, -float(s.weight or 0),
            s.ticker, s.handle)


def build_targets(symbols: Iterable[str], sources: Sequence[SourceRow],
                  movers: Any = None, *, max_x_handles: Optional[int] = None,
                  dropped: Optional[list] = None,
                  btc: frozenset[str] = frozenset()) -> Targets:
    """Watched symbols + enabled registry rows + the movers map → ``Targets``.

    Only rows for watched tickers count, plus the market desk's global rows
    (ticker ``'*'``, X only) → ``global_handles``. X handles are lower case with
    no @, at most ``max_x_handles`` distinct (the rest go to ``dropped``), Bitcoin's own
    accounts (``btc``) counted once with them. EDGAR
    handles that are CIK digits are zero-padded to 10. Aliases come from the
    movers map (``aliases_for``); without one, the ticker has no aliases."""
    syms = frozenset(s for s in symbols if s and s != DESK)
    x: dict[str, set[str]] = {}
    glob: set[str] = set()
    ciks: dict[str, str] = {}
    for s in sorted((r for r in sources if r.platform == "x"), key=_x_rank):
        if not s.enabled or (s.ticker not in syms and s.ticker != DESK):
            continue
        h = s.handle.strip().lstrip("@").lower()
        if not h:
            continue
        if (max_x_handles is not None and h not in x and h not in glob and h not in btc
                and len(set(x) | glob | btc) >= max_x_handles):
            if dropped is not None:
                dropped.append(f"{s.ticker}:@{h}")
            continue
        if s.ticker == DESK:
            glob.add(h)
        else:
            x.setdefault(h, set()).add(s.ticker)
    for s in sources:
        if not s.enabled or s.ticker not in syms:
            continue
        if s.platform == "x":
            continue
        elif s.platform == "edgar":
            h = s.handle.strip()
            if h.isdigit() and len(h) <= 10:
                ciks[s.ticker] = h.zfill(10)
    aliases: dict[str, tuple[str, ...]] = {}
    if movers is not None:
        for t in sorted(syms):
            try:
                a = tuple(movers.aliases_for(t) or ())
            except Exception:                                     # noqa: BLE001
                a = ()
            if a:
                aliases[t] = a
    return Targets(symbols=syms, x_handles={h: frozenset(ts) for h, ts in x.items()},
                   aliases=aliases, ciks=ciks, global_handles=frozenset(glob), btc_handles=btc)


def company_for(ticker: str, movers: Any = None) -> str:
    disp = getattr(movers, "display_name", None) if movers is not None else None
    if callable(disp):
        try:
            d = disp(ticker)
        except Exception:                                         # noqa: BLE001
            d = ""
        if d:
            return str(d)
    if movers is not None:
        try:
            a = list(movers.aliases_for(ticker) or [])
        except Exception:                                         # noqa: BLE001
            a = []
        if a:
            return str(a[0])
    return ticker


@dataclass
class Parts:
    """The concrete parts, duck-typed. Every field is optional except ``router``.

    listeners        settings key ("benzinga" | "x" | "edgar" | "wires" | "tape" |
                     "options_flow") →
                     a base.Listener (``set_targets``, ``run(emit)``, ``health()``)
    router           ``set_targets(targets)``; ``route(item) -> list[str]`` (sync or async)
    make_analyst     ``(ticker, company) -> analyst``. An analyst has ``submit(item)``
                     (sync or async, must only enqueue), optional ``start()`` / ``stop()``
                     (sync or async), ``snapshot() -> dict`` (keys used: "story",
                     "counts", "items")
    llm              ``health() -> dict``
    background       name → zero-arg coroutine factory run under the lease while
                     enabled (e.g. the options baseline snapshots). Restarted like a
                     listener.
    target_sinks     extra objects that get ``set_targets(targets)`` (e.g. OptionsWatch)
    source_map_tick  ``(companies: {ticker: company}, sources: [SourceRow]) ->
                     awaitable list[dict]`` — the pa_sources rows to add (auto)
    summarize        ``(rows: list[dict]) -> dict`` — the Stage 1 report
    stoppers         zero-arg coroutines awaited whenever the parts stop (e.g. the
                     grader's follow-up tasks)
    desk             the market desk: ``submit(item, already)``, ``start()``,
                     ``stop()``, ``tick()``, ``snapshot()``
    publisher        ``state()`` / ``health()`` (the market-movers publisher)
    x_verify         ``split(sources) -> (usable, pending)``;
                     ``verify(rows, aliases_for, keep_going) -> awaitable dict``
    budget           the shared Tradier budget (``health()``)
    hours            market hours (``prefetch(now)``, awaited once per refresh; the
                     listening window)
    grader           the Grader (``stop(status)``, ``open_count``) — the closeout
                     stops it with status "session_ended"

    Analysts also get ``tick()`` (sync or async) once per refresh while running:
    day roll + momentum upkeep.
    """
    router: Any
    listeners: dict[str, Any] = field(default_factory=dict)
    make_analyst: Optional[Callable[[str, str], Any]] = None
    llm: Any = None
    background: dict[str, Callable[[], Awaitable[Any]]] = field(default_factory=dict)
    target_sinks: list[Any] = field(default_factory=list)
    source_map_tick: Optional[Callable[[dict, list], Awaitable[Optional[list]]]] = None
    summarize: Optional[Callable[[list], dict]] = None
    stoppers: list[Callable[[], Awaitable[Any]]] = field(default_factory=list)
    desk: Any = None
    publisher: Any = None
    x_verify: Any = None
    budget: Any = None                # budget.TradierBudget (health only)
    hours: Any = None                 # hours.MarketHours (``prefetch`` each refresh)
    grader: Any = None                # grading.Grader (closeout)
    trader: Any = None                # trader.ListenTrader (Stage 2 paper): its exits loop
                                      # ``run()`` runs whenever the lease is held (EXITS_KEY)
    test_trader: Any = None           # the test ledger's ListenTrader (volume moves with
                                      # no public reason) — its own exits loop
    # the confirmed-move book (§18.35 c): the paper trades a rule that passed its bar
    # books for every watching user (origin "move", paper only). Its exits loop runs
    # whenever the lease is held — whether or not the rule is live just now
    move_trader: Any = None
    # label → that trial rule's own ListenTrader (§18.29): its own ledger partition,
    # limits and totals; no user account
    trial_traders: dict = field(default_factory=dict)
    trial_alerts: Any = None          # trial_alerts.TrialAlerts: the admin's dashboard alerts
    archive: Any = None               # minute_archive.MinuteArchive (0061): collect / flush
    state: Any = None                 # ticker_state.TickerState (0063): one row per ticker
    #: (subject, detail) -> sent? — the operator's inbox (``_admin_notice``)
    notify_admin: Optional[Callable[[str, str], Awaitable[bool]]] = None
    promotion: Any = None             # promotion.PromotionWatch (§18.35 a): ``tick()`` counts
                                      # the bar and records verdicts — it cannot book or alert
    pending: Any = None               # pending.PendingWatch (§18.32): ``tick()`` makes at
                                      # most one note check / lookup a minute; admin only
    repos: Any = None                 # repo_watch.RepoWatch: ``run()`` round the clock while
                                      # the lease is held (REPOS_KEY) — record only
    btc: Any = None                   # btc.BtcListener: ``run()`` (BTC_KEY)
    x_parent: Any = None              # x_parent.ParentContext: ``enrich(item)`` (a thin
                                      # reply gets the post it answers), ``health()``


SelectMany = Callable[..., Awaitable[Optional[list]]]
LoadSettings = Callable[[], Awaitable[tuple[ListenSettings, list[str], str]]]


class ListenService:
    def __init__(self, *, parts: Parts, store: Any, may_act: Callable[[], bool],
                 select_many: Optional[SelectMany] = None,
                 movers: Callable[[], Any] = lambda: None,
                 names: Any = None,
                 load_settings: Optional[LoadSettings] = None,
                 clock: Callable[[], datetime] = _utcnow,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 monotonic: Callable[[], float] = _time.monotonic,
                 poll_s: float = 5.0, refresh_s: float = 60.0, source_map_s: float = 600.0):
        self.parts = parts
        self.store = store
        self._may_act = may_act
        self._select_many = select_many
        self._movers = movers
        self._names = names                    # names.CompanyNames (Tradier descriptions)
        self._load_settings = load_settings or listen_settings.load
        self.clock = clock
        self._sleep = sleep
        self._mono = monotonic
        self.poll_s = poll_s
        self.refresh_s = refresh_s
        self.source_map_s = source_map_s

        self.settings: ListenSettings = FAIL_CLOSED
        self.settings_source = "none"
        self.warnings: list[str] = []
        self._budget_mailed: Optional[tuple] = None  # (day, cap) the "budget used up" mail went for
        self._budget_tried_at: Optional[float] = None  # monotonic: the last try to send it
        self._source_not_up: dict[str, float] = {}   # listener → monotonic: not up since
        self._source_mailed: set[tuple] = set()      # (ET day, listener, state) mailed
        self._source_tried: dict[tuple, float] = {}  # the same key → monotonic: last try
        self._cost_before: Optional[tuple] = None    # (ET day, model-call totals before that day)
        self.pace_row: dict[str, float] = {}         # the path_a_listen_pace row (last good)
        self._settings_base: Optional[ListenSettings] = None   # the settings row, pace not laid over
        self._poll_default: dict[str, float] = {}    # listener key → the pace it was built with
        self.held = False
        self.active = False                    # held AND enabled: parts running
        self.tickers: dict[str, str] = {}      # watched ticker → company
        self.sources: list[SourceRow] = []          # the switched-on rows: what is used
        #: every saved row the owner has not removed, on or off: what the page lists
        self.all_sources: list[SourceRow] = []
        self.targets = Targets()
        self._archive_closed: Optional[date] = None   # the day whose last minute-data write ran
        self._state_closed: Optional[date] = None     # the day whose last state write ran
        self._tickers_read = False             # the watch list was read at least once
        self._nudged_at: Optional[float] = None       # the last watchlist-changed refresh
        self._rolled_off: Optional[date] = None       # the day the 90-day clean-up last ran
        self.last_roll_off: Optional[dict] = None
        self._test_totals: Optional[dict] = None       # the test ledger's totals
        self._trial_totals: dict[str, dict] = {}       # label → its partition's totals
        self._move_totals: Optional[dict] = None       # the confirmed-move book's totals
        self._test_totals_at = float("-inf")
        self.analysts: dict[str, Any] = {}
        self.dropped_unrouted = 0
        self.dropped_unknown = 0
        self.dropped_etf = 0
        self.emitted = 0
        self.errors: dict[str, int] = {}
        self._tasks: dict[str, asyncio.Task] = {}      # "listener:x" / "bg:options"
        self._restarts: dict[str, int] = {}
        self._refreshed_at: Optional[float] = None
        self._source_map_at: Optional[float] = None
        self._lock = asyncio.Lock()
        self.on_demand: dict[str, date] = {}   # desk-started ticker → its ET day
        # ticker → (day, today's stored rows, read at): what the panel adds to memory's
        # rows, so a restart does not empty a ticker's day. Held for STORED_ITEMS_HOLD_S
        # only — a panel that is polled does not read the database on every look, and
        # nothing shown is older than that.
        self._stored_items: dict[str, tuple[date, list[dict], float]] = {}
        self.dropped_tickers: list[str] = []   # watchlist symbols over MAX_TICKERS
        self.dropped_handles: list[str] = []   # X rows over x_max_handles
        self.pending_x: list[SourceRow] = []   # auto X rows waiting for their check
        # X rows the account check switched off (x_verify.switched_off): all of them, and
        # the ones due to be judged again for a ticker followed now
        self.off_x: list[SourceRow] = []
        self.recheck_x: list[SourceRow] = []
        self._x_verify_lock = asyncio.Lock()
        self._movers_cache: Any = None
        self._od_started: dict[date, int] = {}
        self.tickers_company_od: dict[str, str] = {}
        self.rq_tickers: set[str] = set()      # watchlist rows Path B imported (source rq)
        self.excluded_watched: list[str] = []  # watchlist symbols skipped by settings.exclude
        self.window_open = False               # inside the listening window now
        self._grading_live = False             # follow-ups may still run (stoppers due)
        self._fresh_day: Optional[date] = None # the ET day the parts last started fresh
        self.closed_out: Optional[date] = None # the last ET day closed out
        self._closed_days: set[date] = set()   # every ET day known closed out
        self.exclude_row: tuple[str, ...] = () # the path_a_listen_exclude row (last good)
        self.last_closeout: Optional[dict] = None
        # Bitcoin outside market hours: None = its switch has not been read yet, and
        # then it is not listened to there (a stop must survive a failed read)
        self.btc_all_hours: Optional[bool] = None
        self._targets_mode: Any = None            # for which hours the targets were made
        self._closeout_retry_at = 0.0

    # ------------------------------------------------------------ helpers --

    def _err(self, what: str, e: BaseException) -> None:
        self.errors[what] = self.errors.get(what, 0) + 1
        log.warning("path_a.listen: %s failed: %s", what, type(e).__name__)

    def _today_et(self) -> date:
        return self.clock().astimezone(ET).date()

    def request_refresh(self) -> None:
        """Re-read settings / tickers / registry on the next tick (after a source edit)."""
        self._refreshed_at = None

    def listener_enabled(self, key: str) -> bool:
        return bool(self.settings.enabled and self.settings.listeners.get(key, False))

    @property
    def excluded(self) -> frozenset[str]:
        """Never listened to: the exclude row ∪ an old ``exclude`` key in path_a_listen."""
        return frozenset(self.exclude_row) | frozenset(self.settings.exclude)

    async def refresh_exclude(self) -> None:
        fn = getattr(self.store, "exclude_list", None)
        if fn is None:
            return
        try:
            got = await fn()
        except Exception as e:                                    # noqa: BLE001
            self._err("exclude", e)
            return
        if got is not None:                    # None = failed / malformed: keep the last
            self.exclude_row = tuple(sorted(got))

    async def refresh_btc(self) -> None:
        fn = getattr(self.store, "btc_round_the_clock", None)
        if self.parts.btc is None or fn is None:
            return
        try:
            got = await fn()
        except Exception as e:                                    # noqa: BLE001
            self._err("btc_switch", e)
            return
        if got is not None:                    # None = failed / malformed: keep the last
            self.btc_all_hours = got

    async def set_btc_all_hours(self, on: bool) -> bool:
        """Bitcoin's "stop listening" / "listen round the clock". Market hours are not
        touched by it. → saved?"""
        fn = getattr(self.store, "set_btc_round_the_clock", None)
        if self.parts.btc is None or fn is None:
            return False
        async with self._lock:                 # never between a refresh's read and its use
            if not await fn(on):
                return False
            self.btc_all_hours = bool(on)
            self.push_targets()                # who is followed, before anything connects
            await self._apply_btc()            # at once, not at the next step
        return True

    # ---------------------------------------------------- listening window --

    def _hours(self) -> Any:
        return self.parts.hours

    def in_window(self, now: Optional[datetime] = None) -> bool:
        """Inside the listening window. No ``hours`` part (unit tests of other parts)
        → no window: always open. ``build_listen`` always wires one."""
        s = self.settings
        if self._hours() is None:
            return True
        try:
            return bool(self._hours().in_listen_window(now or self.clock(), s.listen_start,
                                                       s.listen_end))
        except Exception as e:                                    # noqa: BLE001
            self._err("window", e)
            return False

    def next_start(self, now: Optional[datetime] = None) -> Optional[datetime]:
        s = self.settings
        if self._hours() is None:
            return None
        try:
            return self._hours().next_listen_start(now or self.clock(), s.listen_start,
                                                   s.listen_end)
        except Exception:                                         # noqa: BLE001
            return None

    def closed_label(self) -> str:
        nxt = self.next_start()
        when = nxt.astimezone(ET).strftime("%a %b %d %H:%M ET") if nxt else "the next session"
        return f"closed until {when}"

    def window_info(self) -> dict:
        """The listening window for the page / healthz."""
        now = self.clock()
        s = self.settings
        today = None
        try:
            if self._hours() is not None:
                today = self._hours().listen_window(now, s.listen_start, s.listen_end)
        except Exception:                                         # noqa: BLE001
            today = None
        nxt = self.next_start(now)
        return {"open": self.window_open, "start": s.listen_start, "end": s.listen_end,
                "today": [today[0].isoformat(), today[1].isoformat()] if today else None,
                "next_start": nxt.isoformat() if nxt else None,
                "closeout_at": (today[1] + CLOSEOUT_AFTER).isoformat() if today else None,
                "closed_out": self.closed_out.isoformat() if self.closed_out else None,
                "label": "open" if self.window_open else self.closed_label()}

    # ----------------------------------------------------------- refreshes --

    async def refresh_settings(self) -> None:
        """Read the settings row; a failed read is retried once before the parts stop
        (one blip must not stop listening — review LOW 15)."""
        for attempt in (0, 1):
            try:
                s, warn, src = await self._load_settings()
            except Exception as e:                                # noqa: BLE001
                self._err("settings", e)
                s, warn, src = FAIL_CLOSED, [f"read failed: {type(e).__name__}"], "error"
            if src != "error" or attempt:
                break
            await self._sleep(1.0)
        # The page's pace row is read BEFORE the settings are swapped, and they are
        # assigned once with it laid over: a listener starting a cycle meanwhile never
        # sees the row's own pace for a moment (review 2026-12-29).
        await self.refresh_pace()
        self._settings_base = s
        self.settings = listen_settings.with_pace(s, self.pace_row)
        self.warnings, self.settings_source = list(warn), src
        self._apply_pace()

    async def refresh_pace(self) -> None:
        """Read the page's pace row; a failed or malformed read keeps the last good one."""
        fn = getattr(self.store, "pace_row", None)
        if fn is None:
            return
        try:
            got = await fn()
        except Exception as e:                                    # noqa: BLE001
            self._err("pace", e)
            return
        if got is not None:
            self.pace_row = dict(got)

    def _apply_pace(self) -> None:
        """Lay the pace row over the settings, and onto the two listeners whose pace is
        not a settings field (SEC filings, press wires: read at their next wait)."""
        if self._settings_base is not None:
            self.settings = listen_settings.with_pace(self._settings_base, self.pace_row)
        listeners = getattr(self.parts, "listeners", None) or {}
        for setting, key in listen_settings.PACE_LISTENERS.items():
            lst = listeners.get(key)
            cur = getattr(lst, "poll_s", None)
            if lst is None or isinstance(cur, bool) or not isinstance(cur, (int, float)):
                continue
            self._poll_default.setdefault(key, float(cur))
            lst.poll_s = float(self.pace_row.get(setting, self._poll_default[key]))

    async def set_pace(self, setting: str, seconds: Optional[float]) -> Optional[dict[str, float]]:
        """Change how often one polled source is read (None = back to the default).
        → the new pace row; None = not saved."""
        fn = getattr(self.store, "set_pace", None)
        if fn is None:
            return None
        new = await fn(setting, seconds)
        if new is not None:
            self.pace_row = dict(new)
            self._apply_pace()
        return new

    async def read_tickers(self) -> Optional[list[str]]:
        """Distinct active watchlist symbols (read only). None = read failed."""
        if self._select_many is None:
            return None
        try:
            rows = await self._select_many("simmer_watchlist",
                                           "symbol,active,source,overrides",
                                           {"active": "eq.true"})
        except Exception as e:                                    # noqa: BLE001
            self._err("watchlist", e)
            return None
        if not isinstance(rows, list):
            return None
        from app.supabase_admin import has_rq_overlay
        out: set[str] = set()
        rq: set[str] = set()
        excl = set(self.excluded)
        skipped: set[str] = set()
        for r in rows:
            if not isinstance(r, dict):
                continue
            sym = str(r.get("symbol") or "").strip().upper()
            if sym in excl:
                skipped.add(sym)               # the owner said don't listen (before the cap)
                continue
            if TICKER_RE.match(sym) and sym not in NOT_WATCHED:
                out.add(sym)
                # RQ = a row RQ added, or a user's own row carrying today's RQ tag
                # (the one rule: supabase_admin.has_rq_overlay)
                if str(r.get("source") or "") == "rq" or has_rq_overlay(r):
                    rq.add(sym)
        self.rq_tickers = rq
        self.excluded_watched = sorted(skipped)
        ordered = sorted(out)
        dropped = ordered[MAX_TICKERS:]
        if dropped and dropped != self.dropped_tickers:
            log.warning("path_a.listen: %d watchlist tickers over the %d-ticker budget are "
                        "not listened to: %s", len(dropped), MAX_TICKERS, ", ".join(dropped))
        self.dropped_tickers = dropped
        return ordered[:MAX_TICKERS]

    async def refresh_registry(self) -> None:
        syms = await self.read_tickers()
        movers = None
        try:
            movers = self._movers()
        except Exception as e:                                    # noqa: BLE001
            self._err("movers", e)
        if self._names is not None:
            # A company's name is read from Tradier once and saved (names.py); the
            # saved names are loaded at any hour. A ticker that has none yet costs a
            # quote read, and nothing uses a new name outside the listening window
            # (the listeners, the X check and the source map all run inside it) — so
            # that read is made inside it only: no Tradier read on a closed day or
            # overnight (owner, 2026-12-25). A ticker added outside it gets its name
            # at the tick that opens the next window, before anything starts.
            try:
                await self._names.refresh(list(syms or ()) + list(self.on_demand),
                                          read=self.in_window())
            except Exception as e:                                # noqa: BLE001
                self._err("names", e)
            from app.path_a.listen.names import MoversWithNames
            movers = MoversWithNames(movers, self._names)
            for t in self.on_demand:              # a desk-added ticker named since
                c = company_for(t, movers)
                if c and c != t:
                    self.tickers_company_od[t] = c
        self._movers_cache = movers
        if syms is not None:
            self.tickers = {t: company_for(t, movers) for t in syms}
            self._tickers_read = True
        self._roll_on_demand()
        rows = None
        try:
            rows = await self.store.sources()
        except Exception as e:                                    # noqa: BLE001
            self._err("sources", e)
        if rows is not None:
            rows = self._keep(rows)
            # the rows the X account check switched off: a rejection is judged again
            # (x_verify — "A rejection is not for ever")
            rej = getattr(self.parts.x_verify, "switched_off", None)
            try:
                self.off_x = list(rej(rows, due_only=False)) if rej is not None else []
            except Exception as e:                                # noqa: BLE001
                self._err("x_verify_rejected", e)
                self.off_x = []
        self.push_targets()

    def _keep(self, rows: Sequence[SourceRow]) -> list[SourceRow]:
        """Take a fresh read of the saved rows: those the owner removed are dropped
        (they exist only so the automatic list cannot add them back), the rest are
        what the page lists (``all_sources``) and the switched-on ones what is used
        (``sources``). → the kept rows."""
        kept = [s for s in rows if not getattr(s, "removed", False)]
        self.all_sources = kept
        self.sources = [s for s in kept if s.enabled]
        return kept

    def _rows_of(self, t: str) -> list[SourceRow]:
        """A ticker's saved rows as the page lists them: switched on first, then the
        ones switched off (by hand, or by the X account check)."""
        return sorted((s for s in self.all_sources if s.ticker == t),
                      key=lambda s: not s.enabled)

    def patch_source(self, ticker: str, platform: str, handle: str, *,
                     enabled: Optional[bool] = None, note: Optional[str] = None,
                     drop: bool = False) -> None:
        """Apply a change the page just saved to the rows in memory, so the page
        shows it at once (the next refresh reads the saved rows again anyway)."""
        from dataclasses import replace
        t, out = str(ticker).upper(), []
        for s in self.all_sources:
            if (s.ticker, s.platform, s.handle) != (t, platform, handle):
                out.append(s)
            elif not drop:
                out.append(replace(s, enabled=s.enabled if enabled is None else bool(enabled),
                                   note=s.note if note is None else note))
        self.all_sources = out
        self.sources = [s for s in out if s.enabled]

    def _usable_sources(self) -> list[SourceRow]:
        v = self.parts.x_verify
        if v is None:
            self.pending_x = []
            return list(self.sources)
        try:
            usable, pending = v.split(self.sources)
        except Exception as e:                                    # noqa: BLE001
            self._err("x_verify_split", e)
            return [s for s in self.sources if s.platform != "x" or s.origin == "manual"]
        # Only a followed ticker's rows (and the desk's) are looked up: an unwatched
        # ticker's rows are not used, its name was never read — so some could only
        # "wait", and a waiting row is looked up again after every restart. They are
        # judged when it is watched again.
        self.pending_x = [s for s in pending if s.ticker == DESK
                          or s.ticker in self.tickers or s.ticker in self.on_demand]
        try:
            self.recheck_x = [s for s in v.switched_off(self.off_x)
                              if s.ticker in self.tickers or s.ticker in self.on_demand
                              ] if self.off_x else []
        except Exception as e:                                    # noqa: BLE001
            self._err("x_verify_recheck", e)
            self.recheck_x = []
        return list(usable)

    def push_targets(self) -> None:
        """Rebuild ``Targets`` (watched + on-demand tickers, usable sources) and hand
        it to every sink."""
        dropped: list[str] = []
        btc = frozenset(self.settings.btc.x_handles) if self._btc_wanted() else frozenset()
        cap = self.settings.x_max_handles
        self.targets = build_targets([*self.tickers.keys(), *self.on_demand.keys()],
                                     self._usable_sources(), self._movers_cache,
                                     max_x_handles=None if cap is None else int(cap),
                                     dropped=dropped, btc=btc)
        if dropped and dropped != self.dropped_handles:
            log.warning("path_a.listen: %d X handles over the %s-handle cap are not followed",
                        len(dropped), cap)
        self.dropped_handles = dropped
        self._targets_mode = (self.window_open, self._btc_wanted())
        sinks = [self.parts.router, *self.parts.listeners.values(), *self.parts.target_sinks]
        for sink in sinks:
            fn = getattr(sink, "set_targets", None)
            if fn is None:
                continue
            t = self.targets
            if not self.window_open and self._btc_wanted() and any(sink is self.parts.listeners.get(k) for k in BTC_EARS):
                # the stocks' hours are over: only Bitcoin is listened to (the desk's
                # accounts too, which are then read for Bitcoin alone — ``emit``)
                t = replace(t, symbols=frozenset(), x_handles={})
            try:
                fn(t)
            except Exception as e:                                # noqa: BLE001
                self._err(f"set_targets:{type(sink).__name__}", e)

    def may_build(self) -> bool:
        """Checked before each source-map build / X check batch (review MED 2)."""
        if not self.active:
            return False
        try:
            return bool(self._may_act()) and bool(self.settings.enabled)
        except Exception:                                         # noqa: BLE001
            return False

    def nudge(self) -> bool:
        """The watchlist just changed (a ticker added, removed or switched off): follow
        it now instead of at the next ``refresh_s`` (up to a minute later). Called by
        the watchlist routes; cheap and never raises. A burst of changes costs one
        refresh per ``NUDGE_MIN_GAP_S`` — the rest ride the next supervisor tick.
        True = a refresh was started right away."""
        try:
            self._refreshed_at = None             # the next tick re-reads everything
            now = self._mono()
            if self._nudged_at is not None and now - self._nudged_at < NUDGE_MIN_GAP_S:
                return False
            self._nudged_at = now
            return self._spawn_once("once:nudge", self._nudged_step)
        except Exception as e:                                    # noqa: BLE001
            self._err("nudge", e)
            return False

    async def _nudged_step(self) -> None:
        """One step outside the supervisor's own rhythm; a failure is counted like
        the supervisor's (it must not vanish in a task nobody awaits)."""
        try:
            await self.step()
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self._err("nudge", e)

    def _spawn_once(self, key: str, factory: Callable[[], Awaitable[Any]]) -> bool:
        """A one-shot background job (not restarted). False if one is still running."""
        t = self._tasks.get(key)
        if t is not None and not t.done():
            return False
        self._tasks[key] = asyncio.create_task(factory(), name=f"edgelane.path_a.listen.{key}")
        return True

    async def run_x_verify(self) -> dict:
        """Judge the rows waiting for their check, and again the switched-off rows
        that are due (followed tickers only)."""
        # the X listener counts each lookup toward the day's cap and refuses until it
        # has read today's count; it reads it when its stream starts, which can be
        # after this first run
        await self._seed_x_usage()
        return await self._verify_x(list(self.pending_x) + list(self.recheck_x),
                                    self.may_build)

    async def _seed_x_usage(self) -> None:
        seed = getattr((self.parts.listeners or {}).get("x"), "seed_usage", None)
        if seed is None:
            return
        try:
            await seed()
        except Exception as e:                                    # noqa: BLE001
            self._err("x_usage", e)

    async def recheck_x_now(self, dry: bool = False) -> dict:
        """Admin: judge every account the check switched off again, now — any ticker,
        any hour (an X lookup, never a Tradier read). The lease and the kill switch
        still apply. → {"ok", "why", "switched_on": [...], "still_off": [...],
        "waiting": [...]} (handles and the check's reasons only).
        ``dry``: nothing is written and no row changes — "switched_on" is what a real
        run WOULD switch on, each with the profile it was judged on (display name,
        badge, followers), to be read before that run. The lookups are kept, so the
        real run makes none."""
        v = self.parts.x_verify
        if v is None:
            return {"ok": False, "why": "The X account check is not running (no X listener)."}

        def go() -> bool:
            try:
                return bool(self._may_act()) and bool(self.settings.enabled)
            except Exception:                                     # noqa: BLE001
                return False

        if not go():
            return {"ok": False, "why": "This engine is not the one in charge, or the "
                                        "listeners are switched off."}
        try:
            rows = await self.store.sources()
        except Exception as e:                                    # noqa: BLE001
            self._err("sources", e)
            rows = None
        if rows is None:
            return {"ok": False, "why": "The sources could not be read."}
        rows = self._keep(rows)                    # the sites to match come from these
        off = list(v.switched_off(rows, due_only=False))
        await self._seed_x_usage()             # outside the window nothing has read it
        # the admin asked: one try even inside the pause after a failed lookup
        res = await self._verify_x(off, go, force=True, dry=dry) if off else {}
        out: dict = {"ok": not res.get("stopped"), "why": res.get("stopped"),
                     "switched_on": [], "still_off": [], "waiting": []}
        if dry:
            out["dry"] = True
        for r in res.get("results") or []:
            one = {"ticker": r["ticker"], "handle": r["handle"], "why": r["why"]}
            if dry:
                one.update({k: r.get(k) for k in ("name", "label", "badge", "followers")})
            out["switched_on" if r["ok"] else "waiting" if r["ok"] is None
                else "still_off"].append(one)
        judged = {(r["ticker"], r["handle"]) for r in res.get("results") or []}
        for s in off:                                              # never looked up
            if (s.ticker, s.handle.strip().lstrip("@").lower()) not in judged:
                out["waiting"].append({"ticker": s.ticker, "handle": s.handle,
                                       "why": res.get("stopped") or "not looked up"})
        return out

    async def _verify_x(self, rows: list, keep_going: Callable[[], bool], *,
                        force: bool = False, dry: bool = False) -> dict:
        v = self.parts.x_verify
        if v is None or not rows:
            return {}
        # An account is judged against its company's name, and a ticker's name is
        # read inside the window only (refresh_registry). Until a followed ticker has
        # a name — or its name read has had an answer — a row that needs the name
        # waits, so a failed read cannot switch an account off as "does not name the
        # company". A ticker nobody follows has never been asked for its name: its
        # rows can pass (the profile links the company's site) but never fail on it.
        unread = getattr(self._names, "unread", None)

        def can_fail(t: str) -> bool:
            if t not in self.tickers and t not in self.on_demand:
                return False
            return not (unread is not None and unread(t))

        movers = self._movers_cache

        def aliases_for(t: str) -> list[str]:
            out = [self.tickers.get(t) or ""]
            if movers is not None:
                try:
                    out += list(movers.aliases_for(t) or ())
                except Exception:                                 # noqa: BLE001
                    pass
            return [a for a in dict.fromkeys(out) if a and a != t]

        # the company's own sites, from its saved investor-relations / web pages: an
        # account whose profile links one is the company's (x_verify.company_sites)
        try:
            from app.path_a.listen.x_verify import company_sites
            sites = company_sites(self.sources)
        except Exception as e:                                    # noqa: BLE001
            self._err("x_verify_sites", e)
            sites = {}

        def sites_for(t: str) -> list[str]:
            return sorted(sites.get(str(t).upper(), ()))

        # the company's own accepted accounts: a product's or a person's account is
        # tied to the company through one (x_verify.company_tie)
        try:
            from app.path_a.listen.x_verify import company_anchors
            anchors = company_anchors(self.sources)
        except Exception as e:                                    # noqa: BLE001
            self._err("x_verify_anchors", e)
            anchors = {}

        def anchors_for(t: str) -> list[str]:
            return sorted(anchors.get(str(t).upper(), ()))

        try:
            async with self._x_verify_lock:
                kw = {"dry": True} if dry else {}       # (a plain run is called as before)
                res = await v.verify(rows, aliases_for, keep_going, sites_for=sites_for,
                                     can_fail=can_fail, anchors_for=anchors_for, force=force,
                                     **kw)
        except Exception as e:                                    # noqa: BLE001
            self._err("x_verify", e)
            return {}
        if res and res.get("checked") and not dry:
            self.request_refresh()
        return res or {}

    async def close_stale(self) -> int:
        """Nothing carries over (owner, 2026-12-22): on a start, items still ``pending``
        from an earlier day — and any old off-hours hold ("pending_open") — are closed
        ``unconfirmed`` ("session ended"). Today's other pending items belong to the
        analysts (or to the closeout)."""
        fn = getattr(self.store, "pending_items", None)
        close = getattr(self.store, "close_pending", None)
        if fn is None or close is None:
            return 0
        today = self._today_et()
        try:
            rows = await fn(today - timedelta(days=7))
        except Exception as e:                                    # noqa: BLE001
            self._err("close_stale", e)
            return 0
        n = 0
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            held = any(isinstance(st, dict) and isinstance(st.get("data"), dict)
                       and st["data"].get("pending_open") for st in r.get("steps") or [])
            if str(r.get("day") or "") >= today.isoformat() and not held:
                continue
            reason, cut = self._close_args(r)
            try:
                n += 1 if await close(r, reason, self.clock(), cut_by_close=cut) else 0
            except Exception as e:                                # noqa: BLE001
                self._err("close_stale", e)
        if n:
            log.info("path_a.listen: %d stale pending items closed (session ended)", n)
        return n

    async def set_excluded(self, ticker: str, excluded: bool) -> Optional[list[str]]:
        """Stop / resume listening to ``ticker`` (the ``path_a_listen_exclude`` row —
        the path_a_listen row and its kill switch are never written). → the new list;
        None = not saved."""
        fn = getattr(self.store, "set_excluded", None)
        if fn is None:
            return None
        new = await fn(ticker, excluded)
        if new is not None:
            self.exclude_row = tuple(new)
            self.request_refresh()             # re-read settings + tickers on the next tick
        return new

    async def llm_calls(self, item_id: str) -> Optional[list[dict]]:
        """The saved LLM calls (prompt + raw response) for one flow item."""
        fn = getattr(self.store, "llm_calls", None)
        return None if fn is None else await fn(item_id)

    async def run_source_map(self) -> int:
        tick = self.parts.source_map_tick
        if tick is None or not (self.tickers or self.on_demand):
            return 0
        try:
            rows = await tick(self.source_map_order(), list(self.sources))
        except Exception as e:                                    # noqa: BLE001
            self._err("source_map", e)
            return 0
        self.request_refresh()                 # new rows → check + listen soon
        if not rows:
            return 0
        try:
            return int(await self.store.upsert_auto_sources(rows) or 0)
        except Exception as e:                                    # noqa: BLE001
            self._err("source_map_store", e)
            return 0

    # ----------------------------------------------------------- on demand --

    def _roll_on_demand(self) -> None:
        """Desk-started tickers last for their ET day (or until they are watched)."""
        today = self._today_et()
        excl = set(self.excluded)
        for t in [t for t, d in self.on_demand.items()
                  if d != today or t in self.tickers or t in excl]:
            self.on_demand.pop(t, None)
            self.tickers_company_od.pop(t, None)

    def analyst_for(self, ticker: str) -> Any:
        return self.analysts.get(str(ticker or "").upper())

    def on_demand_today(self) -> int:
        return len(self.on_demand)

    async def ensure_analyst(self, ticker: str) -> tuple[Optional[Any], str]:
        """The desk wants ``ticker`` analysed: its analyst (started for the ET day if it
        isn't watched). Capped by ``desk.max_on_demand_daily`` and the 60-ticker
        budget. → (analyst | None, reason)."""
        t = str(ticker or "").strip().upper()
        if not TICKER_RE.match(t) or t in INDEX_SYMBOLS or t == DESK:
            return None, "not a listenable symbol"
        if t in self.excluded:
            return None, "excluded (not listened to)"
        if not self.window_open:
            return None, f"listening window {self.closed_label()}"
        a = self.analysts.get(t)
        if a is not None:
            return a, "watched" if t in self.tickers else "on demand"
        make = self.parts.make_analyst
        if make is None or not self.active:
            return None, "analysts not running"
        async with self._lock:
            a = self.analysts.get(t)
            if a is not None:
                return a, "on demand"
            self._roll_on_demand()
            cap = self.settings.desk.max_on_demand_daily
            if self._od_started_today() >= cap:
                return None, f"on-demand cap ({cap}/day) reached"
            if len(self.tickers) + len(self.on_demand) >= MAX_TICKERS:
                return None, f"{MAX_TICKERS}-ticker budget full"
            if self._names is not None:
                try:
                    await self._names.refresh([t])
                except Exception as e:                            # noqa: BLE001
                    self._err("names", e)
            company = company_for(t, self._movers_cache)
            try:
                a = make(t, company)
            except Exception as e:                                # noqa: BLE001
                self._err(f"analyst:{t}", e)
                return None, "analyst not built"
            self.on_demand[t] = self._today_et()
            self._od_started[self._today_et()] = self._od_started.get(self._today_et(), 0) + 1
            self.analysts[t] = a
            self.tickers_company_od[t] = company
            await self._start_analyst(t, a)
            self.push_targets()                # tape + options start on it now
            log.info("path_a.listen: on-demand analyst for %s (desk)", t)
            return a, "on demand"

    def flow_focus(self) -> list[str]:
        """The options-first ear's tickers (LOW 4): those with news or a live story
        today first, then the RQ tickers; at most ``flow_max_tickers``. ETFs (on
        demand, desk-only) are left out."""
        news: list[str] = []
        for t, a in sorted(self.analysts.items()):
            fn = getattr(a, "has_news_today", None)
            try:
                if fn is not None and fn():
                    news.append(t)
            except Exception:                                     # noqa: BLE001
                continue
        rq = sorted(t for t in self.rq_tickers if t in self.analysts)
        out = [t for t in dict.fromkeys(news + rq) if not is_etf(t)]
        return out[:max(1, int(self.settings.flow_max_tickers))]

    def tape_focus(self) -> list[str]:
        """The tape's fast tier (review MED): tickers with news or a live story today,
        the RQ tickers and the desk's on-demand names — polled every ``tape_poll_s``;
        every other watched name every ``tape_slow_poll_s``."""
        news: list[str] = []
        for t, a in sorted(self.analysts.items()):
            fn = getattr(a, "has_news_today", None)
            try:
                if fn is not None and fn():
                    news.append(t)
            except Exception:                                     # noqa: BLE001
                continue
        return list(dict.fromkeys(news + sorted(self.rq_tickers) + sorted(self.on_demand)))

    def source_map_order(self) -> dict[str, str]:
        """Tickers for the source map, in priority order (owner, 2026-12-22): watched
        RQ names, then the other watched names — each by traded dollar volume today,
        most first — then the desk's on-demand single names. ETFs never (no CEO / IR)."""
        tape = (self.parts.listeners or {}).get("tape")

        def dollars(t: str) -> float:
            try:
                return float(sum(float(b.close) * float(b.volume) for b in tape.bars(t)))
            except Exception:                                     # noqa: BLE001
                return 0.0

        def ranked(names) -> list[str]:
            return sorted(names, key=lambda t: (-dollars(t), t))

        watched = [t for t in self.tickers if not is_etf(t)]
        rq = ranked([t for t in watched if t in self.rq_tickers])
        rest = ranked([t for t in watched if t not in self.rq_tickers])
        od = ranked([t for t in self.on_demand if t not in self.tickers and not is_etf(t)])
        out: dict[str, str] = {}
        for t in rq + rest:
            out[t] = self.tickers.get(t, t)
        for t in od:
            out[t] = self.tickers_company_od.get(t, t)
        return out

    def _od_started_today(self) -> int:
        today = self._today_et()
        for d in [d for d in self._od_started if d != today]:
            self._od_started.pop(d, None)
        return self._od_started.get(today, 0)

    # ------------------------------------------------------------ analysts --

    async def _sync_analysts(self) -> None:
        make = self.parts.make_analyst
        if make is None:
            return
        want = set(self.tickers) | set(self.on_demand)
        for t in sorted(set(self.analysts) - want):
            a = self.analysts.pop(t)
            self._stored_items.pop(t, None)
            await self._stop_analyst(t, a)
        # An analyst is made once and lives for days; its company name is read later
        # (inside the window) or again each day, so keep it in line with the names.
        for t, a in self.analysts.items():
            c = self.tickers.get(t) or self.tickers_company_od.get(t)
            if c and c != t and getattr(a, "company", c) != c:
                a.company = c
        for t in sorted(set(self.tickers) - set(self.analysts)):
            try:
                a = make(t, self.tickers[t])
            except Exception as e:                                # noqa: BLE001
                self._err(f"analyst:{t}", e)
                continue
            self.analysts[t] = a
            if self.active:
                await self._start_analyst(t, a)

    async def _tick_analysts(self) -> None:
        for t, a in list(self.analysts.items()):
            fn = getattr(a, "tick", None)
            if fn is None:
                continue
            try:
                await _maybe(fn())
            except Exception as e:                                # noqa: BLE001
                self._err(f"analyst_tick:{t}", e)

    async def _run_stoppers(self) -> None:
        for fn in self.parts.stoppers:
            try:
                await fn()
            except Exception as e:                                # noqa: BLE001
                self._err("stopper", e)

    async def _start_analyst(self, t: str, a: Any) -> None:
        fn = getattr(a, "start", None)
        if fn is None:
            return
        try:
            await _maybe(fn())
        except Exception as e:                                    # noqa: BLE001
            self._err(f"analyst_start:{t}", e)

    async def _stop_analyst(self, t: str, a: Any) -> None:
        fn = getattr(a, "stop", None)
        if fn is None:
            return
        try:
            await _maybe(fn())
        except Exception as e:                                    # noqa: BLE001
            self._err(f"analyst_stop:{t}", e)

    # ---------------------------------------------------------------- flow --

    async def emit(self, item: RawItem) -> None:
        """A listener heard ``item``: route it to the analysts. Never raises."""
        self.emitted += 1
        b = self.parts.btc
        if b is not None and item.platform in ("x", "benzinga"):
            who = str(item.author or "").lstrip("@").lower()
            tg = self.targets
            if not self.active:                   # only Bitcoin listens now
                b.on_post(item)
                return
            coin = any(x in COIN_SYMBOLS for x in item.symbols)
            own = (item.platform == "x" and who in tg.btc_handles
                   and who not in tg.global_handles)
            if coin or own:
                b.on_post(item)
            if own and who not in tg.x_handles:
                return
        xp = getattr(self.parts, "x_parent", None)
        if xp is not None and item.platform == "x":
            item = await xp.enrich(item)          # never raises; a thin reply gets its parent
        try:
            tickers = await _maybe(self.parts.router.route(item))
        except Exception as e:                                    # noqa: BLE001
            self._err("route", e)
            return
        if not tickers:
            self.dropped_unrouted += 1
            return
        tickers = list(tickers)
        if DESK in tickers:
            tickers.remove(DESK)
            desk = self.parts.desk
            if desk is not None:
                try:
                    # tickers already routed by their own sources get the original;
                    # the desk sends derived copies only to the others
                    await _maybe(desk.submit(item, already=frozenset(tickers)))
                except Exception as e:                            # noqa: BLE001
                    self._err("desk_submit", e)
        for t in tickers:
            a = self.analysts.get(t)
            if a is None:
                self.dropped_unknown += 1
                continue
            if t in self.on_demand and is_etf(t):
                # An on-demand ETF analyst takes desk items only (LOW 7): a Benzinga
                # tag or a tape surge on SPY is not news for it.
                self.dropped_etf += 1
                continue
            try:
                await _maybe(a.submit(item))
            except Exception as e:                                # noqa: BLE001
                self._err(f"submit:{t}", e)

    # --------------------------------------------------------------- tasks --

    def _spawn(self, key: str, factory: Callable[[], Awaitable[Any]]) -> None:
        t = self._tasks.get(key)
        if t is not None and not t.done():
            return
        self._tasks[key] = asyncio.create_task(self._guarded(key, factory),
                                               name=f"edgelane.path_a.listen.{key}")

    async def _guarded(self, key: str, factory: Callable[[], Awaitable[Any]]) -> None:
        """Run a part forever; a return or a crash restarts it after a backoff."""
        while True:
            try:
                await factory()
                log.warning("path_a.listen: %s returned — restarting", key)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self._err(key, e)
            n = self._restarts.get(key, 0)
            self._restarts[key] = n + 1
            await self._sleep(RESTART_BACKOFF_S[min(n, len(RESTART_BACKOFF_S) - 1)])

    async def _cancel(self, key: str) -> None:
        t = self._tasks.pop(key, None)
        if t is None:
            return
        if t is asyncio.current_task():
            return                    # a step never cancels the task it is running in
                                      # (a nudged step that finds the window closed)
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):               # noqa: BLE001
            pass

    async def _apply_exits(self) -> None:
        """The news paper trades' exits (SL / TP / 15:55 flatten) run whenever this
        process holds the lease: a switch-off, an early ``listen_end`` or the window's
        end stop NEW entries only (review batch 9 MED 2). Lease lost → stopped here;
        the new holder's loop re-reads the open positions from the ledger."""
        for key, tr in ((EXITS_KEY, self.parts.trader),
                        (TEST_EXITS_KEY, self.parts.test_trader),
                        # open confirmed-move trades run to their exits whatever the
                        # rule's state is now (a pull-back, a hold or a fault stops
                        # NEW ones only)
                        (MOVE_EXITS_KEY, self.parts.move_trader),
                        *((TRIAL_EXITS_KEY + label, t)
                          for label, t in self.parts.trial_traders.items())):
            run = getattr(tr, "run", None) if tr is not None else None
            if run is None:
                continue
            if self.held:
                self._spawn(key, run)
            else:
                await self._cancel(key)

    async def _apply_repos(self) -> None:
        """The repo watch runs round the clock — it reads no market data and trades
        nothing, so the listening window does not apply to it (owner, 2026-12-27). It
        runs while this process holds the lease and both switches are on."""
        rw = self.parts.repos
        if rw is None:
            return
        if self.held and self.settings.enabled and self.settings.repos.enabled:
            self._spawn(REPOS_KEY, rw.run)
        else:
            await self._cancel(REPOS_KEY)

    def _btc_wanted(self) -> bool:
        return bool(self.parts.btc is not None and self.held and self.settings.enabled
                    and self.settings.btc.enabled
                    and (self.window_open or self.btc_all_hours is True))

    async def _apply_btc(self) -> None:
        """Bitcoin is listened to in market hours always, and outside them while its
        round-the-clock switch is on (owner, 2026-12-31)."""
        b = self.parts.btc
        if b is None:
            return
        wanted = self._btc_wanted()
        if wanted:
            self._spawn(BTC_KEY, b.run)
        else:
            await self._cancel(BTC_KEY)
        if self.active:
            return                                 # the stocks run X and Benzinga themselves
        for key in BTC_EARS:                       # the same ONE connection, kept or opened
            lst = self.parts.listeners.get(key)
            if lst is not None and wanted and self.listener_enabled(key):
                self._spawn(f"listener:{key}", lambda run=lst.run: run(self.emit))
            else:
                await self._cancel(f"listener:{key}")

    def _btc_ear(self, key: str) -> dict:
        """X or Benzinga as Bitcoin hears it: its true state at any hour."""
        name = {"x": "X accounts", "benzinga": "Benzinga headlines"}[key]
        lst = self.parts.listeners.get(key)
        if lst is None or not self.listener_enabled(key):
            return {"key": key, "name": name, "state": "off", "fault": "It is switched off."}
        if not self._btc_wanted():
            return {"key": key, "name": name, "state": "closed"}
        h = lst.health()
        st = str(h.get("state") or "unknown")
        return {"key": key, "name": name, "state": "on" if st == "up" else st,
                "fault": None if st in ("up", "starting") else str(h.get("detail") or st)}

    def btc_block(self) -> Optional[dict]:
        """Bitcoin's entry for the page: price, sources, its switch, its last signal."""
        b = self.parts.btc
        if b is None:
            return None
        out: dict = {"ticker": BTC, "company": "Bitcoin", "round_the_clock": self.btc_all_hours,
                     "window_open": self.window_open, "listening": self._btc_wanted()}
        try:
            out.update(b.health())
            rw = self.parts.repos
            out["fed_by"] = [
                *(self._btc_ear(k) for k in BTC_EARS),
                {"key": "desk", "name": "Market desk",
                 "state": "off" if self.parts.desk is None or not self.settings.desk.enabled
                 else "on" if self.window_open else "market hours only"},
                {"key": "repos", "name": "Repo watch (GitHub)",
                 "state": "off" if rw is None else str(rw.health().get("state"))}]
        except Exception as e:                                    # noqa: BLE001
            self._err("btc", e)
            return {**out, "fault": "Bitcoin's state could not be read."}
        why = None
        if not self.settings.enabled or not self.settings.btc.enabled:
            why = "Bitcoin listening is switched off in the settings."
        elif not self.held:
            why = "This engine does not hold the run lock, so Bitcoin is not listened to here."
        elif self.btc_all_hours is None:
            why = ("Its round-the-clock switch could not be read, so it is listened to in "
                   "market hours only.")
        elif out["listening"] and not b.running:
            why = "It is starting."
        if not out["listening"]:                  # a price kept from before is not a live one
            out["price"] = {**out["price"], "state": "off", "detail": "not listening now"}
        return {**out, "fault": why}

    async def _btc_detail(self) -> dict:
        rows = await self.parts.btc.panel_rows()
        story = [{"at": r["heard_at"], "platform": r.get("platform"), "live": True,
                  "gist": (r.get("verdict") or {}).get("gist") or r.get("headline"),
                  "direction": r.get("direction"), "item_id": r.get("id"),
                  "materiality": (r.get("verdict") or {}).get("materiality"),
                  **result_of(r.get("outcome"), r.get("steps"))}
                 for r in reversed(rows) if r.get("outcome") not in ("weak", "error", "dropped")]
        return {"ticker": BTC, "company": "Bitcoin", "watched": True, "sources": [],
                "coverage": None, "pending": None, "repo_notes": [], "story": story,
                "counts": {"items": len(rows)}, "items": rows, "btc": self.btc_block()}

    def nudge_repos(self) -> None:
        rw = self.parts.repos
        if rw is not None:
            rw.nudge()

    def _promotion_health(self) -> Optional[dict]:
        """Where the "confirmed move" test rule stands against its bar (§18.35 a): its
        blocks, the last verdicts, and any reason it could not act on a verdict. Its
        ``effective`` value is what ``move_live`` answers with (§18.35 c): the
        ``move_signal`` step books a paper trade only while it says live."""
        p = self.parts.promotion
        if p is None:
            return None
        try:
            s = self.settings
            on = bool(s.enabled and s.paper)
            series = [
                self._bar_series("test ledger", self.parts.test_trader,
                                 on and s.paper_test_unexplained),
                self._bar_series("weak-reason trial",
                                 (self.parts.trial_traders or {}).get("weak_reason"),
                                 on and s.trial.enabled and s.trial.weak_reason)]
            series.append(self._move_book_fault())
            return p.status(series=[x for x in series if x],
                            warnings=list(self.warnings or []))
        except Exception as e:                                    # noqa: BLE001
            self._err("promotion", e)
            return {"state": "unknown", "faults": ["the promotion state could not be read"]}

    def _move_book_fault(self) -> Optional[str]:
        """What stops the confirmed-move book from booking — None when it can. A rule
        whose signals cannot be booked is not live (it fails to test-only)."""
        t = self.parts.move_trader
        if t is None:
            return "the confirmed-move book is not running: no signal can be booked"
        try:
            h = t.health()
        except Exception:                                         # noqa: BLE001
            return "the confirmed-move book's state could not be read"
        if h.get("ledger") == "failed" or h.get("open") is None:
            return "the confirmed-move book's stored trades could not be read"
        return None

    def move_live(self) -> bool:
        """May a confirmed move be signalled NOW (§18.35 c)? Asked at each item, never
        remembered: the rule's recorded state is live, ``promotion.auto`` is on,
        ``promotion.hold`` is off and nothing is in a fault state — the same answer the
        Listeners page shows as ``effective``. Anything unreadable is "no"."""
        try:
            h = self._promotion_health()
            return bool(h and h.get("effective") == "live")
        except Exception:                                         # noqa: BLE001
            return False

    def _move_paper_health(self) -> Optional[dict]:
        """The confirmed-move book: its trader's health and its own totals."""
        t = self.parts.move_trader
        if t is None:
            return None
        try:
            h = dict(t.health())
        except Exception:                                         # noqa: BLE001
            return None
        h["totals"] = self._move_totals
        return h

    @staticmethod
    def _bar_series(name: str, trader: Any, on: bool) -> Optional[str]:
        """What is wrong with one of the two ledgers the bar is counted on — None when
        it is switched on, running and readable."""
        if not on:
            return f"the {name} is switched off: its moves are not counted"
        if trader is None:
            return f"the {name} is not running: its moves are not counted"
        try:
            h = trader.health()
        except Exception:                                         # noqa: BLE001
            return f"the {name}'s state could not be read"
        if h.get("ledger") == "failed" or h.get("open") is None:
            return f"the {name}'s stored trades could not be read"
        n = h.get("unsaved")
        if isinstance(n, int) and n > 0:
            return (f"the {name} has {n} trade{'' if n == 1 else 's'} it could not save: "
                    "missing from the count")
        return None

    def _bar_unsaved(self) -> int:
        """Trades the two ledgers of the bar hold in memory and could not save. While
        there is one, no verdict is recorded (it would be judged without that move).
        A ledger whose state cannot be read counts as one: not known is not zero."""
        n = 0
        for tr in (self.parts.test_trader, (self.parts.trial_traders or {}).get("weak_reason")):
            if tr is None:
                continue
            try:
                n += max(0, int(tr.health().get("unsaved") or 0))
            except Exception:                                     # noqa: BLE001
                n += 1
        return n

    def _bar_settings_state(self) -> str:
        """For the bar's count: "error" when the listeners' settings were not read at
        all (nothing is judged), "promotion" when that section could not be read (no
        early stop), else "ok"."""
        warn = [str(w) for w in (self.warnings or [])]
        if self.settings_source in ("error", "none") or any("fail closed" in w for w in warn):
            return "error"
        return "promotion" if any(w.startswith("promotion") for w in warn) else "ok"

    def _pending_health(self) -> Optional[dict]:
        """The pending-stories block of the overview (§18.32): its state and counts,
        and the tickers with something due today or tomorrow (the clock mark). No note
        text is in it."""
        p = self.parts.pending
        if p is None:
            return None
        try:
            return {**dict(p.health()), "due_soon": list(p.due_soon())}
        except Exception as e:                                    # noqa: BLE001
            self._err("pending", e)
            return {"state": "unknown", "due_soon": []}

    def _repos_health(self) -> Optional[dict]:
        """The repo watch block of the overview: its state, the organisations it is
        given (on and off, for the page's add / pause / remove), and its recent
        items."""
        rw = self.parts.repos
        if rw is None:
            return None
        try:
            h = dict(rw.health())
            # not running here on purpose / by a fault: say which, at once
            if not self.settings.enabled:
                h["state"], h["stalled"] = "off", None
            elif not self.held and h.get("state") not in ("off", "no sources"):
                h["state"] = "failing"
                h["stalled"] = ("This engine does not hold the run lock, so the repo watch "
                                "is not running here.")
            known = h.pop("known", {}) or {}
            faults = {f["org"]: f["text"] for f in h.get("faults") or []}
            h["sources"] = [{**source_dict(s), "known": known.get(s.handle),
                             "fault": faults.get(s.handle) if s.enabled else None}
                            for s in self._rows_of(DESK) if s.platform == "github"]
            h["items"] = rw.recent()
            return h
        except Exception as e:                                    # noqa: BLE001
            self._err("repos", e)
            return {"state": "unknown"}

    async def _apply(self) -> None:
        """Bring the running parts in line with held / enabled / the window / toggles.
        Bitcoin comes last: it never holds up the stocks."""
        try:
            if self.parts.btc is not None and self._targets_mode != (
                    self.window_open, self._btc_wanted()):
                self.push_targets()               # who is followed changes with the hour
            await self._apply_stocks()
        finally:
            await self._apply_btc()

    async def _apply_stocks(self) -> None:
        await self._apply_exits()
        await self._apply_repos()
        run_ok = self.held and self.settings.enabled
        should = run_ok and self.window_open
        if should:
            # yesterday's trial alerts go when the listening day starts — asked every
            # step until it has worked (a failed delete is tried again a minute later)
            ta, day = self.parts.trial_alerts, self._today_et()
            if ta is not None and ta.clear_due(day):
                self._spawn_once("once:trial_alerts_clear", lambda: ta.clear(day))
        if should and not self.active:
            today = self._today_et()
            if self._fresh_day != today:
                self._reset_day(drop_on_demand=True)      # a new day starts fresh
                self._fresh_day = today
            self.active = True
            self._grading_live = True
            for t, a in self.analysts.items():
                await self._start_analyst(t, a)
            await self._desk_call("start")
            self._spawn_once("once:close_stale", self.close_stale)
            log.info("path_a.listen: started (%d tickers)", len(self.tickers))
        elif not should and self.active:
            self.active = False
            for key in [k for k in self._tasks
                        if k not in (EXITS_KEY, TEST_EXITS_KEY, MOVE_EXITS_KEY)  # exits outlive listening
                        # the repo watch and Bitcoin have their own hours (_apply_*)
                        and k not in (REPOS_KEY, BTC_KEY)
                        # X and Benzinga stay connected when Bitcoin listens on
                        and not (self._btc_wanted() and self.parts.btc is not None
                                 and k in {f"listener:{x}" for x in BTC_EARS})
                        and not k.startswith(TRIAL_EXITS_KEY)]:
                await self._cancel(key)
            for t, a in self.analysts.items():
                await self._stop_analyst(t, a)
            await self._desk_call("stop")
            why = ("lease lost" if not self.held else "disabled" if not self.settings.enabled
                   else f"listening window {self.closed_label()}")
            if not run_ok:
                await self._run_stoppers()
                self._grading_live = False
            log.info("path_a.listen: stopped (%s)", why)
            return
        if not run_ok and self._grading_live:
            # the window had closed (follow-ups left running) and now the lease / switch
            # went too: stop them here
            await self._run_stoppers()
            self._grading_live = False
        if not self.active:
            return
        for key, lst in self.parts.listeners.items():
            tk = f"listener:{key}"
            if self.listener_enabled(key):
                run = getattr(lst, "run")
                self._spawn(tk, lambda run=run: run(self.emit))
            else:
                await self._cancel(tk)
        for name, factory in self.parts.background.items():
            self._spawn(f"bg:{name}", factory)

    # ------------------------------------------------------------ closeout --

    def _day_window(self, d: date) -> Optional[tuple[datetime, datetime]]:
        s = self.settings
        try:
            return self._hours().listen_window(datetime.combine(d, time(12), tzinfo=ET),
                                               s.listen_start, s.listen_end)
        except Exception:                                         # noqa: BLE001
            return None

    def _last_closeout_day(self, now: datetime) -> Optional[date]:
        """The latest trading day whose closeout time (window end + 25 min) has passed."""
        today = now.astimezone(ET).date()
        for i in range(CLOSEOUT_LOOKBACK_DAYS + 1):
            d = today - timedelta(days=i)
            w = self._day_window(d)
            if w is not None and now >= w[1] + CLOSEOUT_AFTER:
                return d
        return None

    def _closeout_due(self, now: datetime) -> Optional[date]:
        """The ET day to close out now, if any: today once its closeout time has passed;
        at a start, also the last trading day whose closeout is missing (review LOW 3 —
        the engine was down or without the lease after 16:25)."""
        if (not (self.held and self.settings.enabled) or self._hours() is None
                or self._mono() < self._closeout_retry_at):
            return None
        d = self._last_closeout_day(now)
        if d is None or d in self._closed_days:
            return None
        if d == self._today_et() and self.window_open:
            return None
        return d

    def _close_args(self, row: dict) -> tuple[str, bool]:
        """(reason, cut_by_close) for closing a pending row "session ended": heard
        within ``confirm_window_s`` of its day's window end → cut off by the close
        (review LOW 5), not a failed confirm."""
        from app.path_a.listen.listeners.base import parse_iso
        heard = parse_iso(row.get("heard_at"))
        try:
            d = date.fromisoformat(str(row.get("day")))
        except (TypeError, ValueError):
            d = None
        w = self._day_window(d) if (d is not None and self._hours() is not None) else None
        if heard is not None and w is not None and \
                heard >= w[1] - timedelta(seconds=float(self.settings.confirm_window_s)):
            return SESSION_CUT, True
        return SESSION_ENDED, False

    def _mark_closed(self, day: date, summary: Optional[dict]) -> None:
        self._closed_days.add(day)
        if self.closed_out is None or day >= self.closed_out:
            self.closed_out = day
            self.last_closeout = summary
        for d in [d for d in self._closed_days
                  if d < day - timedelta(days=CLOSEOUT_LOOKBACK_DAYS + 5)]:
            self._closed_days.discard(d)

    def _reset_day(self, *, drop_on_demand: bool) -> None:
        """Forget the day in memory: every analyst's story / items / queue, the desk,
        the service's counters and (``drop_on_demand``) the desk's on-demand tickers."""
        self._stored_items.clear()             # the panel reads the stored rows afresh
        if drop_on_demand:
            for t in self.on_demand:
                if t not in self.tickers:
                    self.analysts.pop(t, None)     # stopped already (closeout / start)
            self.on_demand.clear()
            self.tickers_company_od.clear()
        for t, a in list(self.analysts.items()):
            fn = getattr(a, "reset_day", None)
            if fn is not None:
                try:
                    fn()
                except Exception as e:                            # noqa: BLE001
                    self._err(f"analyst_reset:{t}", e)
        fn = getattr(self.parts.desk, "reset_day", None) if self.parts.desk else None
        if fn is not None:
            try:
                fn()
            except Exception as e:                                # noqa: BLE001
                self._err("desk_reset", e)
        self.emitted = self.dropped_unrouted = self.dropped_unknown = self.dropped_etf = 0

    async def closeout(self, day: date) -> Optional[dict]:
        """The day's closeout (once per ET day, idempotent). → the summary, or None
        when it must be retried (a read failed)."""
        started = self.clock()
        live = day == self._today_et()         # False: a missed earlier day (LOW 3)

        def retry() -> None:
            self._closeout_retry_at = self._mono() + CLOSEOUT_RETRY_S

        async def already() -> Optional[bool]:
            done = await self.store.closeout_for(day)
            if done is None:
                return None
            if done:                           # another run / holder / restart did it
                first = done[0] if isinstance(done[0], dict) else {}
                self._mark_closed(day, first.get("output"))
                if live:
                    # (a stop between the closeout's save and its last minute-data
                    # write lands here on the restart — review batch 15, LOW 3)
                    await self._archive_close(day)
                    await self._state_close(day)
                    await self._roll_off_history(day)
                    await self._end_day_memory()
                return True
            return False

        got = await already()
        if got is None:
            retry()
            return None
        if got:
            return self.last_closeout if self.closed_out == day else None
        # 1. grading (today only): the follow-ups still open stop, marked "session_ended"
        g = self.parts.grader
        open_grades = 0
        if live:
            open_grades = int(getattr(g, "open_count", 0) or 0) if g is not None else 0
            if g is not None:
                try:
                    await g.stop("session_ended")
                except Exception as e:                            # noqa: BLE001
                    self._err("closeout_grading", e)
            else:
                await self._run_stoppers()
            self._grading_live = False
        # 2. that day's still-pending items → unconfirmed ("session ended" / cut by close)
        closed = cut = 0
        rows = await self.store.pending_items(day)
        if rows is None:
            retry()
            return None
        for r in rows:
            if not isinstance(r, dict) or str(r.get("day") or "") != day.isoformat():
                continue
            reason, is_cut = self._close_args(r)
            if await self.store.close_pending(r, reason, self.clock(), cut_by_close=is_cut):
                closed += 1
                cut += 1 if is_cut else 0
        # 3. the day's Stage 1 summary
        items = await self.store.items(day=day, limit=50_000)
        if items is None:
            retry()
            return None
        items = [r for r in items if r.get("ticker") != BTC]      # not a stock's numbers
        summary = await self._day_summary(day, list(items))
        summary.update({"closed_pending": closed, "closed_cut_by_close": cut,
                        "grading_stopped": open_grades, "backfilled": not live,
                        "window": [self.settings.listen_start, self.settings.listen_end]})
        # two lease holders could race here (review LOW 4): re-check right before the
        # insert; a partial unique index (stage, detail->>'day') is the next migration
        got = await already()
        if got is None:
            retry()
            return None
        if got:
            return self.last_closeout if self.closed_out == day else None
        if not await self.store.save_closeout(day, summary, started, self.clock()):
            retry()
            return None
        self._mark_closed(day, summary)
        # 4. the day's minute data is written out, then nothing carries to the next day
        if live:
            await self._archive_close(day)
            await self._state_close(day)
            await self._roll_off_history(day)
            await self._end_day_memory()
        oc = summary.get("outcomes") or {}
        log.info("path_a.listen: closeout %s — %d items, %d would_trade, %d unconfirmed "
                 "(%d closed now), LLM $%.2f, X %s posts / %s lookups", day.isoformat(),
                 int(summary.get("items") or 0), int(oc.get("would_trade") or 0),
                 int(oc.get("unconfirmed") or 0), closed,
                 float((summary.get("llm_usd") or {}).get("total") or 0.0),
                 (summary.get("x") or {}).get("posts", "?"),
                 (summary.get("x") or {}).get("lookups", "?"))
        return summary

    async def _end_day_memory(self) -> None:
        for t in list(self.on_demand):
            a = self.analysts.pop(t, None)
            self._stored_items.pop(t, None)
            if a is not None:
                await self._stop_analyst(t, a)
        self._reset_day(drop_on_demand=True)
        self.push_targets()

    async def _day_summary(self, day: date, rows: list) -> dict:
        out: dict = {"day": day.isoformat()}
        summarize = self.parts.summarize
        if summarize is not None:
            try:
                got = summarize(rows)
                if isinstance(got, Mapping):
                    out.update(got)
            except Exception as e:                                # noqa: BLE001
                self._err("summarize", e)
        if "items" not in out:
            out["items"] = len(rows)
        from app.path_a.listen.grading import cut_by_close
        by: dict[str, dict[str, int]] = {}
        for r in rows:
            if isinstance(r, dict):
                p = by.setdefault(str(r.get("platform") or "?"), {})
                o = "cut_off_by_close" if cut_by_close(r) else str(r.get("outcome") or "?")
                p[o] = p.get(o, 0) + 1
        out["platform_outcomes"] = by
        # the day's own spend: since its midnight minus since the next midnight (the
        # RPC sums from a time on; a missed earlier day must not count later days)
        since = datetime.combine(day, time(0), tzinfo=ET)
        until = datetime.combine(day + timedelta(days=1), time(0), tzinfo=ET)
        spend: dict[str, Optional[float]] = {}
        fn = getattr(self.store, "stage_spend_since", None)
        for k, like in SPEND_STAGES.items():
            v = None
            if fn is not None:
                try:
                    a = await fn(since, like)
                    b = await fn(until, like) if until <= self.clock() else 0.0
                    v = None if a is None or b is None else max(0.0, float(a) - float(b))
                except Exception:                                 # noqa: BLE001
                    v = None
            spend[k] = round(float(v), 4) if v is not None else None
        out["llm_usd"] = spend
        xu = None
        fn = getattr(self.store, "x_usage", None)
        if fn is not None:
            try:
                xu = await fn(day)
            except Exception:                                     # noqa: BLE001
                xu = None
        out["x"] = dict(xu) if isinstance(xu, Mapping) else None
        return out

    def _budget_notice(self) -> None:
        """The day's AI budget refuses reads → one email to the admin (owner,
        2026-12-28: what stops working is told to the admin, not left as a label on a
        page). The trigger is the refusal itself (``TieredLLM.budget_refusal``), not
        "the cap is spent": headline reads stop at 90 % of it. Once per New York day
        and cap; a mail that did not go out is tried again after
        ``BUDGET_MAIL_RETRY_S``. Sent in its own task: a slow mail server never holds
        the tick."""
        llm, send = self.parts.llm, self.parts.notify_admin
        fn = getattr(llm, "budget_refusal", None)
        if fn is None or send is None:
            return
        try:
            r = fn(self.clock())
            if not r:
                return
            key = (r["day"], r["cap"])
            t = self._mono()
            if self._budget_mailed == key or (self._budget_tried_at is not None
                                              and t - self._budget_tried_at < BUDGET_MAIL_RETRY_S):
                return
            if self._spawn_once("once:budget_mail", lambda: self._budget_mail(key, dict(r))):
                self._budget_tried_at = t
        except Exception as e:                                    # noqa: BLE001
            self._err("budget_notice", e)

    async def _budget_mail(self, key: tuple, r: Mapping) -> None:
        spent, cap = float(r["spent"]), float(r["cap"])
        if r.get("priority") == "breaking":
            # a search costs far more than a final check, so one can be refused while
            # a cheap check still fits: say what is known, not "every read" (review)
            what = ("Headline reads and news searches are refused until midnight New "
                    "York time: headlines heard meanwhile are not read and cannot "
                    "become signals.")
        else:
            what = ("Headline reads are refused until midnight New York time: headlines "
                    "heard meanwhile are not read and cannot become signals. The last "
                    "10 % of the budget is kept for the final check of an item already "
                    "under way.")
        try:
            sent = await self.parts.notify_admin(
                "Simmer news: today's AI budget is used up",
                f"The news listeners' AI budget refused a read at ${spent:.2f} of "
                f"${cap:.2f} today.\n\n{what}\n"
                "The budget resets by itself at midnight New York time.\n"
                "To read again today, raise the daily AI limit (Listeners settings: "
                "llm.daily_cap_usd).")
            if sent:
                self._budget_mailed = key
        except Exception as e:                                    # noqa: BLE001
            self._err("budget_mail", e)

    def _source_notice(self) -> None:
        """A listener that hears nothing → one email to the admin (owner, 2026-12-29).
        Per listener and fault, once per New York day; "down" only after it has not
        been up for ``SOURCE_DOWN_GRACE_S`` (a reconnect is routine). Inside the
        listening window only: a closed or switched-off listener is not a fault. Sent
        in its own task; a mail that did not go out is tried again after
        ``SOURCE_MAIL_RETRY_S``. Never raises."""
        send = self.parts.notify_admin
        if send is None:
            return
        try:
            t, day = self._mono(), self._today_et()
            if len(self._source_mailed) > 200:           # other days' marks
                self._source_mailed = {k for k in self._source_mailed if k[0] == day}
            for key, lst in (self.parts.listeners or {}).items():
                h = self._listener_health(key, lst)
                st = str(h.get("state") or "")
                if st in ("up", "off", "closed"):
                    self._source_not_up.pop(key, None)
                    continue
                since = self._source_not_up.setdefault(key, t)
                if st not in SOURCE_FAULT_STATES:        # starting, unknown: not judged yet
                    continue
                if st == "down" and t - since < SOURCE_DOWN_GRACE_S:
                    continue
                mark = (day, key, st)
                tried = self._source_tried.get(mark)
                if mark in self._source_mailed or (tried is not None
                                                   and t - tried < SOURCE_MAIL_RETRY_S):
                    continue
                detail = str(h.get("detail") or "")
                if self._spawn_once(f"once:source_mail:{key}", lambda m=mark, d=detail,
                                    s=t - since: self._source_mail(m, d, s)):
                    self._source_tried[mark] = t
        except Exception as e:                                    # noqa: BLE001
            self._err("source_notice", e)

    async def _source_mail(self, mark: tuple, detail: str, not_up_s: float) -> None:
        _, key, st = mark
        name = SOURCE_NAMES.get(key, key)
        what, todo = SOURCE_FAULT_TEXT[st]
        mins = int(not_up_s // 60)
        try:
            sent = await self.parts.notify_admin(
                f"Simmer news: the {name} listener {what}",
                f"The {name} listener {what}"
                + (f" (not up for {mins} min)" if mins else "") + ".\n"
                + (f"Reason shown on its pill: {detail[:300]}\n" if detail else "")
                + "\nUntil it is back, nothing from this source is heard: no item, no "
                "signal.\n" + todo + "\n"
                "One email per listener and fault a day; the Listeners page shows the "
                "current state.")
            if sent:
                self._source_mailed.add(mark)
                self._source_tried.pop(mark, None)
        except Exception as e:                                    # noqa: BLE001
            self._err("source_mail", e)

    async def _desk_call(self, name: str) -> None:
        fn = getattr(self.parts.desk, name, None) if self.parts.desk is not None else None
        if fn is None:
            return
        try:
            await _maybe(fn())
        except Exception as e:                                    # noqa: BLE001
            self._err(f"desk_{name}", e)

    async def step(self) -> None:
        """One supervisor tick (tests drive this directly)."""
        async with self._lock:
            try:
                self.held = bool(self._may_act())
            except Exception:                                     # noqa: BLE001
                self.held = False
            now = self._mono()
            # The tick at which the window opens re-reads everything first, so the
            # parts start on today's settings, tickers and company names (names are
            # read inside the window only: refresh_registry).
            opening = self.held and not self.window_open and self.in_window()
            if self.held and (self._refreshed_at is None or opening
                              or now - self._refreshed_at >= self.refresh_s):
                self._refreshed_at = now
                await self._prefetch_hours()
                self._refresh_test_totals()
                await self.refresh_settings()
                await self.refresh_exclude()
                await self.refresh_btc()
                await self.refresh_registry()
                self._state_watch()
                await self._sync_analysts()
                if self.active:
                    await self._tick_analysts()
                    await self._desk_call("tick")
            self.window_open = self.in_window()
            await self._apply()
            if self.held:
                self._budget_notice()
                self._source_notice()
                # what is pending for a ticker (§18.32), in a task of its own. At any
                # hour it reads its table once (so the page shows the notes in the
                # evening too); a check — the only model call — is made inside the
                # listening window alone, one a minute at most, within its caps.
                if self.parts.pending is not None:
                    self._spawn_once("once:pending", self.parts.pending.tick)
                # the test rule's bar (§18.35 a): counted from the stored test trades
                # every half hour, any hour — database and the admin's inbox only
                if self.parts.promotion is not None:
                    self._spawn_once("once:promotion", self.parts.promotion.tick)
            day = self._closeout_due(self.clock())
            if day is not None:
                self._spawn_once("once:closeout", lambda d=day: self.closeout(d))
            if not self.active:
                return
            self._archive_tick()
            self._state_tick()
            # Slow jobs run in their own tasks, never under this lock (review MED 2);
            # _apply cancels them when the parts stop.
            if (self.pending_x or self.recheck_x) and self.parts.x_verify is not None:
                self._spawn_once("once:x_verify", self.run_x_verify)
            if (self._source_map_at is None
                    or now - self._source_map_at >= self.source_map_s):
                if self._spawn_once("once:source_map", self.run_source_map):
                    self._source_map_at = now

    # ---- minute data kept for later analysis (migration 0061)
    def _archive_tick(self) -> None:
        """Note the newest option snapshots (cheap); every ~15 min write the rows in a
        task of their own. Never raises."""
        arch = self.parts.archive
        if arch is None:
            return
        try:
            syms = sorted(self.targets.symbols)
            arch.collect(syms, self.clock())
            if arch.due():
                self._spawn_once("once:archive", lambda: arch.flush(syms, self.clock()))
        except Exception as e:                                    # noqa: BLE001
            self._err("archive", e)

    # ---- one row per ticker: where it was left (migration 0063)
    def _state_watch(self) -> None:
        """Keep the saved ``watched`` marks in line with the watch list (any hour: a
        database write, no market data). Not before the watch list was read once — an
        unread list is not "nobody watches anything". Never raises."""
        st = self.parts.state
        if st is None or not self._tickers_read:
            return
        try:
            watched = set(self.tickers)
            self._spawn_once(STATE_WATCH_KEY, lambda: st.sync_watched(watched))
        except Exception as e:                                    # noqa: BLE001
            self._err("ticker_state", e)

    def _state_tick(self) -> None:
        """Every ~15 min while listening: write each followed ticker's state in a task
        of its own. Never raises."""
        st = self.parts.state
        if st is None:
            return
        try:
            if st.due():
                syms, watched = sorted(self.targets.symbols), set(self.tickers)
                self._spawn_once("once:ticker_state",
                                 lambda: st.flush(syms, watched, self.clock()))
        except Exception as e:                                    # noqa: BLE001
            self._err("ticker_state", e)

    async def _state_close(self, day: date) -> None:
        """The day's last state write, after the minute data's (the final minutes' bars
        are in by then) and before the day's memory is dropped. Never raises."""
        st = self.parts.state
        if st is None or self._state_closed == day:
            return

        async def last_write() -> bool:
            for i in range(STATE_CLOSE_TRIES):
                if i:
                    await self._sleep(STATE_CLOSE_RETRY_S)
                got = await st.flush(sorted(self.targets.symbols), set(self.tickers),
                                     self.clock(), force=True, day=day)
                if got is not None:
                    return True
            return False
        try:
            await self._cancel("once:ticker_state")
            # the day counts as written only when the write went through: a later
            # closeout pass (a restart the same evening) then tries again
            if await asyncio.wait_for(last_write(), STATE_CLOSE_MAX_S):
                self._state_closed = day
            else:
                self._err("ticker_state", RuntimeError("last write failed"))
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self._err("ticker_state", e)

    def _state_health(self) -> Optional[dict]:
        st = self.parts.state
        try:
            return st.health() if st is not None else None
        except Exception:                                         # noqa: BLE001
            return None

    async def _archive_close(self, day: date) -> None:
        """The day's last write (the final minutes' bars are read once more) and the
        90-day roll-off. Never raises."""
        arch = self.parts.archive
        if arch is None or self._archive_closed == day:
            return
        self._archive_closed = day                # once per day per process

        async def last_write() -> None:
            await arch.flush(sorted(self.targets.symbols), self.clock(), force=True,
                             day=day, complete=True)
            await arch.roll_off(self.clock())
        try:
            await self._cancel("once:archive")
            # bounded: with the database or the price read down, the rest of the
            # closeout must not wait behind every ticker's timeout
            await asyncio.wait_for(last_write(), ARCHIVE_CLOSE_MAX_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self._err("archive", e)

    async def _roll_off_history(self, day: date) -> None:
        """The 90-day clean-up of the listeners' history (owner, 2026-12-23), once per
        ET day after the closeout. The minute data has its own (``_archive_close``).
        Never raises; a failed run is tried again at the next closeout."""
        roll = getattr(self.store, "roll_off", None)
        if roll is None or self._rolled_off == day:
            return
        # Finished days' model costs go to the kept table first: nobody may have opened
        # the costs view for months, and the clean-up removes the calls they come from.
        if getattr(self.store, "cost_days", None) is not None:
            try:
                kept = await asyncio.wait_for(self._costs_before(self._today_et()), ROLL_OFF_MAX_S)
                kept = kept is not None and self._cost_before is not None
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self._err("cost_days", e)
                kept = False
            if not kept:                       # tried again at the next closeout
                self.last_roll_off = {"day": day.isoformat(), "deleted": None, "ok": False}
                log.warning("path_a.listen: daily cost totals not saved for %s — the 90-day "
                            "clean-up waits", day.isoformat())
                return
        self._rolled_off = day
        try:
            n = await asyncio.wait_for(roll(), ROLL_OFF_MAX_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self._err("roll_off", e)
            n = None
        self.last_roll_off = {"day": day.isoformat(), "deleted": n, "ok": n is not None}
        if n is None:
            log.warning("path_a.listen: the 90-day clean-up did not run for %s", day.isoformat())
        elif n:
            log.info("path_a.listen: the 90-day clean-up removed %d old rows", n)

    def _archive_health(self) -> Optional[dict]:
        arch = self.parts.archive
        try:
            return arch.health() if arch is not None else None
        except Exception:                                         # noqa: BLE001
            return None

    async def _prefetch_hours(self) -> None:
        h = self.parts.hours
        if h is None:
            return
        try:
            # bounded: this runs under the supervisor's lock, and a calendar read can
            # wait a long time behind a market-data back-off (it is tried again at
            # the next refresh; an unread day books nothing meanwhile)
            await asyncio.wait_for(h.prefetch(self.clock(), back=CLOSEOUT_LOOKBACK_DAYS),
                                   HOURS_PREFETCH_MAX_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self._err("hours", e)

    async def run(self) -> None:
        """The supervisor loop. Never raises (except cancellation)."""
        try:
            while True:
                try:
                    await self.step()
                except asyncio.CancelledError:
                    raise
                except Exception as e:                            # noqa: BLE001
                    self._err("step", e)
                await self._sleep(self.poll_s)
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        for key in list(self._tasks):
            await self._cancel(key)
        if self.active:
            for t, a in self.analysts.items():
                await self._stop_analyst(t, a)
            await self._desk_call("stop")
            await self._run_stoppers()
        self.active = False

    # ------------------------------------------------------------- read API --

    def _listener_health(self, key: str, lst: Any) -> dict:
        if not self.listener_enabled(key):
            return {"state": "off", "detail": "switched off" if self.settings.enabled
                    else "listening is off"}
        if not self.window_open:
            return {"state": "closed", "detail": self.closed_label()}
        try:
            h = lst.health()
            return dict(h) if isinstance(h, Mapping) else {"state": "unknown"}
        except Exception:                                         # noqa: BLE001
            return {"state": "unknown", "detail": "health unavailable"}

    def day_story(self, t: str, snap: Optional[Mapping] = None) -> list[dict]:
        """A ticker's story of the day as a page shows it: its analyst's own lines, and
        before them the lines saved earlier today that it no longer tracks — after a
        restart, the evening's reset, or a ticker taken off the list and put back (marked
        ``carried``, never ``live``). Until the day's saved rows have
        been read (``load_saved_story``) these are the analyst's lines alone."""
        snap = snap if snap is not None else (self._analyst_snapshot(t) or {})
        mine = [x for x in (snap.get("story") or []) if isinstance(x, dict)]
        today = self._today_et()
        st = self.parts.state
        lines = mine
        if st is not None and str(snap.get("day") or today.isoformat()) == today.isoformat():
            try:
                from app.path_a.listen.ticker_state import day_story
                lines = day_story(st.saved_story(t, today), mine)
            except Exception as e:                                # noqa: BLE001
                self._err("ticker_state", e)
        return self._with_results(t, lines, snap)

    def _with_results(self, t: str, lines: list[dict], snap: Mapping) -> list[dict]:
        """Each story line with what became of its headline (``models.result_of``),
        where the item is known — the analyst's rows, else the stored rows the panel
        last read. A line whose item is not at hand carries no result: a page then
        says what the headline says and claims nothing about the stock."""
        rows: dict[str, Mapping] = {}
        held = self._stored_items.get(t)
        for r in list(held[1] if held and held[0] == self._today_et() else ()) + [
                r for r in (snap.get("items") or []) if isinstance(r, dict)]:
            if r.get("id"):
                rows[str(r["id"])] = r                # the analyst's own row wins
        out = []
        for ln in lines:
            r = rows.get(str(ln.get("item_id") or ""))
            out.append({**ln, **result_of(r["outcome"], r.get("steps"))}
                       if r and r.get("outcome") else ln)
        return out

    def _desk_results(self, items: list) -> list:
        """The desk's items, each ticker it named with what became of the post at that
        ticker's own analyst (``result``: its outcome, the check it stopped at, and the
        direction THAT analyst read). The desk only reads the post; whether the stock
        followed is decided there — same post, same key, so the row's id is known.
        Copies: the desk's own step data is not touched."""
        out = []
        for it in items:
            if not isinstance(it, dict):
                continue
            steps = []
            for st in it.get("steps") or []:
                data = st.get("data") if isinstance(st, dict) else None
                recs = data.get("tickers") if isinstance(data, dict) else None
                if isinstance(st, dict) and st.get("name") == "decision" and isinstance(recs, list):
                    st = {**st, "data": {**data, "tickers": [
                        self._desk_ticker(it, r) for r in recs]}}
                steps.append(st)
            out.append({**it, "steps": steps})
        return out

    def _desk_ticker(self, it: Mapping, rec: Any) -> Any:
        if not isinstance(rec, dict) or not rec.get("routed"):
            return rec
        try:
            fid = flow_id(str(rec.get("ticker") or ""), str(it.get("platform") or ""),
                          str(it.get("item_key") or ""))
            a = self.analysts.get(str(rec.get("ticker") or "").upper())
            f = next((x for x in getattr(a, "items", None) or () if getattr(x, "id", None) == fid), None)
        except Exception:                                         # noqa: BLE001
            f = None
        if f is None:
            return rec
        # the ticker's analyst reads the post itself and sets its OWN direction, which
        # can differ from the desk's; the result belongs to that one, so it goes with it
        return {**rec, "result": {**result_of(getattr(f, "outcome", None), getattr(f, "steps", None)),
                                  "direction": getattr(f, "direction", None)}}

    async def load_saved_story(self) -> None:
        """Read the day's saved story lines once (a database read, no market data).
        Never raises: a failed read is the state keeper's own fault count."""
        st = self.parts.state
        if st is None:
            return
        try:
            await st.load_saved(self._today_et())
        except Exception as e:                                    # noqa: BLE001
            self._err("ticker_state", e)

    async def day_items(self, t: str, snap: Optional[Mapping] = None) -> list[dict]:
        """A ticker's rows of today, newest first: the analyst's own (they win), and the
        rows stored today that it does not hold — after a restart the analyst starts
        empty, and its first new item must not hide the morning's; after the evening's
        reset it holds nothing, and the store is the day."""
        snap = snap if snap is not None else (self._analyst_snapshot(t) or {})
        today = self._today_et()
        memory = [r for r in (snap.get("items") or []) if isinstance(r, dict)]
        held = self._stored_items.get(t)
        # With nothing in memory (after the evening's reset, a ticker with no analyst,
        # right after a restart) the store is the whole answer: always read it. Else the
        # last read serves for a short while.
        if (not memory or held is None or held[0] != today
                or self._mono() - held[2] >= STORED_ITEMS_HOLD_S):
            try:
                rows = await self.store.items(ticker=t, day=today)
            except Exception as e:                                # noqa: BLE001
                self._err("items", e)
                rows = None
            if rows is None:                         # unread: not "none" — try again next time
                self._stored_items.pop(t, None)
                return memory
            held = (today, [r for r in rows if isinstance(r, dict)], self._mono())
            self._stored_items = {k: v for k, v in self._stored_items.items() if v[0] == today}
            self._stored_items[t] = held
        mine = {str(r.get("id")) for r in memory}
        out = memory + [r for r in held[1] if str(r.get("id")) not in mine]
        return sorted(out, key=lambda r: str(r.get("heard_at") or ""), reverse=True)

    def _analyst_snapshot(self, t: str) -> Optional[dict]:
        a = self.analysts.get(t)
        if a is None:
            return None
        try:
            s = a.snapshot()
            return dict(s) if isinstance(s, Mapping) else None
        except Exception:                                         # noqa: BLE001
            return None

    def listener_states(self) -> dict[str, str]:
        out = {k: str(self._listener_health(k, v).get("state", "unknown"))
               for k, v in self.parts.listeners.items()}
        rw = self.parts.repos
        if rw is not None:
            # as a listener's state reads: the coverage labels use it for GitHub rows
            try:
                st = str(rw.health().get("state"))
            except Exception:                                     # noqa: BLE001
                st = "down"
            out["repos"] = {"off": "off", "failing": "down"}.get(st, "up")
        return out

    def snapshot(self) -> dict:
        llm = None
        if self.parts.llm is not None:
            try:
                llm = self.parts.llm.health()
            except Exception:                                     # noqa: BLE001
                llm = {"state": "unknown"}
            if not self.window_open and isinstance(llm, dict):
                llm = {**llm, "state": "closed",
                       "detail": f"{self.closed_label()} — no LLM calls"}
        tickers: dict[str, dict] = {}
        all_t = {**{t: self.tickers_company_od.get(t, t) for t in self.on_demand},
                 **self.tickers}
        faults: dict[str, list[dict]] = {}
        try:
            states: Optional[dict] = self.listener_states() if self.settings.enabled else None
        except Exception as e:                                    # noqa: BLE001
            self._err("coverage", e)
            states = None
        for t, company in sorted(all_t.items()):
            snap = self._analyst_snapshot(t) or {}
            if t in self.targets.symbols and states is not None:   # on-demand too
                faults[t] = self._coverage_rows(t, states=states)[0]
            tickers[t] = {"company": company, "on_demand": t not in self.tickers,
                          "rq": t in self.rq_tickers,
                          "not_read": len(coverage_mod.settled_faults(faults.get(t, ()))),
                          "sources": [source_dict(s) for s in self.sources if s.ticker == t],
                          "story": self.day_story(t, snap),
                          "counts": snap.get("counts") or snap.get("counters") or {}}
        tradier = self._budget_health()
        warnings = list(self.warnings)
        not_read = coverage_mod.fault_warning(faults)
        if not_read:
            warnings.append(not_read)
        if isinstance(tradier, dict) and tradier.get("options_starved"):
            sk = tradier.get("skipped_15m") or {}
            warnings.append(
                "options starved: the Tradier budget skipped "
                f"{int(sk.get('baseline', 0))} option baselines and "
                f"{int(sk.get('flow', 0))} options-flow reads in the last 15 min — "
                "'strong' (stock + options) is harder to reach until it clears")
        return {"enabled": self.settings.enabled, "active": self.active, "lease_held": self.held,
                "settings_source": self.settings_source, "warnings": warnings,
                "unread_platforms": list(coverage_mod.unread_platforms()),
                "window": self.window_info(),
                "excluded": sorted(self.excluded),
                "excluded_watched": list(self.excluded_watched),
                "last_closeout": self.last_closeout,
                "listeners": {k: self._listener_health(k, v)
                              for k, v in self.parts.listeners.items()},
                "llm": llm, "tickers": tickers,
                "dropped_unrouted": self.dropped_unrouted,
                "dropped_unknown": self.dropped_unknown, "emitted": self.emitted,
                "dropped_etf": self.dropped_etf, "tradier": tradier,
                "dropped_tickers": list(self.dropped_tickers),
                "dropped_handles": list(self.dropped_handles),
                "x_checks": self._x_checks(),
                "desk": self.desk_snapshot(),
                "paper": self._paper_health(),
                "test_paper": self._test_paper_health(),
                "move_paper": self._move_paper_health(),
                "trial": self._trial_health(),
                "repos": self._repos_health(),
                "btc": self.btc_block(),
                "pending": self._pending_health(),
                "promotion": self._promotion_health(),
                "minute_data": self._archive_health(),
                "ticker_state": self._state_health(),
                "history_roll_off": self.last_roll_off,
                "errors": dict(self.errors)}

    def _paper_health(self) -> Optional[dict]:
        t = self.parts.trader
        if t is None:
            return None
        try:
            return t.health()
        except Exception:                                         # noqa: BLE001
            return None

    def _test_paper_health(self) -> Optional[dict]:
        """The test ledger (confirmed volume moves with no public reason): its
        trader's health plus the ledger's totals (re-read in the background)."""
        t = self.parts.test_trader
        if t is None:
            return None
        try:
            h = dict(t.health())
        except Exception:                                         # noqa: BLE001
            return None
        h["state"] = h.get("state") if self.settings.paper_test_unexplained else "off"
        h["totals"] = self._test_totals
        return h

    def _trial_health(self) -> Optional[dict]:
        """The trial rules (§18.29): the switch, what each rule is set to, and each
        label's own ledger totals. None when none is built."""
        if not self.parts.trial_traders:
            return None
        t = self.settings.trial
        on = bool(self.settings.enabled and self.settings.paper and t.enabled)
        labels: dict[str, dict] = {}
        for label, tr in self.parts.trial_traders.items():
            if label == "window":
                live = t.window_s > self.settings.confirm_window_s
                rule = f"{int(t.window_s) // 60} min (live {self.settings.confirm_window_s / 60:g})"
            else:
                live = bool(getattr(t, label, False))
                rule = "on" if live else "off"
            try:
                h = tr.health()
            except Exception:                                     # noqa: BLE001
                h = {}
            labels[label] = {"state": "on" if on and live else "off", "rule": rule,
                             "open": h.get("open"), "booked": h.get("booked"),
                             "refused": h.get("refused"), "last_reason": h.get("last_reason"),
                             "totals": self._trial_totals.get(label)}
        alerts = None
        try:
            alerts = self.parts.trial_alerts.health() if self.parts.trial_alerts else None
        except Exception:                                         # noqa: BLE001
            pass
        return {"state": "on" if on else "off", "labels": labels,
                "search_daily": int(t.search_daily), "alerts": alerts}

    def _refresh_test_totals(self) -> None:
        """Re-read the test ledger's totals now and then (from the supervisor step)."""
        if self.parts.test_trader is None and not self.parts.trial_traders \
                and self.parts.move_trader is None:
            return
        now = self._mono()
        if now - self._test_totals_at >= TEST_STATS_EVERY_S:
            self._test_totals_at = now
            self._spawn_once("once:test_totals", self._read_test_totals)

    async def _read_test_totals(self) -> None:
        from app.path_a.listen.trader import (MOVE_ACCOUNT_KEY, TEST_ACCOUNT_KEY,
                                              summarize_trades, trial_account_key)
        def keep_test(got: dict) -> None:
            self._test_totals = got

        def keep_move(got: dict) -> None:
            self._move_totals = got

        def keep_trial(label: str) -> Callable[[dict], None]:
            return lambda got: self._trial_totals.__setitem__(label, got)

        for keep, t, key in ((keep_test, self.parts.test_trader, TEST_ACCOUNT_KEY),
                             (keep_move, self.parts.move_trader, MOVE_ACCOUNT_KEY),
                             *((keep_trial(label), t, trial_account_key(label))
                               for label, t in self.parts.trial_traders.items())):
            store = getattr(getattr(t, "d", None), "paper", None)
            store = getattr(store, "store", None)
            fn = getattr(store, "paper_trades_of", None)
            if fn is None:
                continue
            try:
                got = summarize_trades(await fn(key))
            except Exception as e:                                # noqa: BLE001
                self._err("test_totals", e)
                continue
            if got is not None:
                keep(got)

    def _budget_health(self) -> Optional[dict]:
        b = self.parts.budget
        if b is None:
            return None
        try:
            return dict(b.health())
        except Exception:                                         # noqa: BLE001
            return {"state": "unknown"}

    def _x_checks(self) -> dict:
        v = self.parts.x_verify
        h: dict = {}
        if v is not None:
            try:
                h = dict(v.health())
            except Exception:                                     # noqa: BLE001
                h = {}
        out = {**h, "pending": len(self.pending_x), "switched_off": len(self.off_x),
               "recheck_due": len(self.recheck_x)}
        xl = (self.parts.listeners or {}).get("x")
        if xl is not None:
            # X spend is per ET day: posts delivered + 2 units per user lookup,
            # against one daily cap (owner review 2026-12-22)
            for k in ("posts_today", "lookups_today", "units_today"):
                v = getattr(xl, k, None)
                if isinstance(v, int):
                    out[k] = v
            try:
                cap = xl._post_cap()
            except Exception:                                     # noqa: BLE001
                cap = None
            out["daily_cap_units"] = cap
        xp = getattr(self.parts, "x_parent", None)
        if xp is not None:
            try:
                out["parents"] = dict(xp.health())    # parent posts read for thin replies
            except Exception:                                     # noqa: BLE001
                pass
        return out

    def desk_snapshot(self, *, items: bool = True) -> dict:
        """The market desk block: today's items + counts, on-demand tickers, publish."""
        desk = self.parts.desk
        snap: dict = {}
        if desk is not None:
            try:
                snap = dict(desk.snapshot())
            except Exception:                                     # noqa: BLE001
                snap = {}
        counts = dict(snap.get("counts") or {})
        pub = self.parts.publisher
        publish: Any = None
        if pub is not None:
            try:
                publish = pub.health()
            except Exception:                                     # noqa: BLE001
                publish = {"state": "unknown"}
        out = {"enabled": bool(desk is not None and self.settings.enabled
                               and self.settings.desk.enabled),
               "items_today": int(counts.get("items_today") or 0),
               "triage_calls_today": int(counts.get("triage_calls_today") or 0),
               "on_demand_tickers": sorted(self.on_demand),
               "on_demand_cap": self.settings.desk.max_on_demand_daily,
               "global_handles": sorted(self.targets.global_handles or ()),
               "counts": counts, "publish": publish}
        if items:
            out["items"] = self._desk_results(list(snap.get("items") or []))
        return out

    async def ticker_detail(self, ticker: str) -> Optional[dict]:
        t = ticker.upper()
        if t == BTC and self.parts.btc is not None:
            return await self._btc_detail()
        snap = self._analyst_snapshot(t)
        sources = [source_dict(s) for s in self._rows_of(t)]
        if snap is None and t not in self.tickers and not sources:
            return None
        # memory's rows and story, plus what was stored earlier today: a restart
        # must not empty a ticker's day (2026-12-30: ANT lost its morning)
        items = await self.day_items(t, snap or {})
        await self.load_saved_story()
        coverage = await self._coverage(t, sources)
        notes: list = []
        if self.parts.repos is not None:
            try:
                notes = list(self.parts.repos.notes_for(t))
            except Exception as e:                                # noqa: BLE001
                self._err("repos", e)
        pending = None
        if self.parts.pending is not None:
            try:
                pending = self.parts.pending.view(t)
            except Exception as e:                                # noqa: BLE001
                self._err("pending", e)
        return {"ticker": t, "company": self.tickers.get(t, t), "watched": t in self.tickers,
                "sources": sources, "coverage": coverage,
                # what is pending for it: the owner's notes and the lookup (admin only —
                # this dict is returned by the admin route alone)
                "pending": pending,
                # what the repo watch recorded that names this ticker (record only)
                "repo_notes": notes,
                "story": self.day_story(t, snap or {}),
                "counts": (snap or {}).get("counts") or (snap or {}).get("counters") or {},
                "items": items}

    async def _coverage(self, t: str, sources: list[dict]) -> Optional[dict]:
        """Label each of the ticker's source dicts read live / listed only / … (adds
        ``coverage`` to each) and return the ticker's summary. Never raises: on a
        failure the rows stay unlabelled and the summary is None."""
        try:
            last = None
            fn = getattr(self.store, "last_heard", None)
            if fn is not None:
                since = self._today_et() - timedelta(days=coverage_mod.LOOKBACK_DAYS)
                last = coverage_mod.last_heard(await fn(t, since))
            per_row, summary = self._coverage_rows(t, last, strict=True)
            for d, c in zip(sources, per_row):
                d["coverage"] = c
            return summary
        except Exception as e:                                    # noqa: BLE001
            self._err("coverage", e)
            return None

    def _coverage_rows(self, t: str, last: Optional[Mapping] = None, *,
                       rows: Optional[Sequence[SourceRow]] = None,
                       states: Optional[Mapping[str, str]] = None,
                       strict: bool = False) -> tuple[list[dict], Optional[dict]]:
        """The coverage labels of a ticker's source rows (``rows``: of these rows
        instead) and its summary. ``states``: the listener states, when the caller
        already read them. Not ``strict``: a failure → ([], None)."""
        try:
            return coverage_mod.ticker_coverage(
                t, self._rows_of(t) if rows is None else rows,
                # on-demand (desk) tickers are in the targets and are read
                watched=t in self.targets.symbols or t in self.tickers,
                listeners=self.parts.listeners or {},
                states=self.listener_states() if states is None else states,
                dropped=self.dropped_handles, last=last,
                x_targets=self.targets.x_handles,
                pending=[(s.ticker, coverage_mod.norm(s.handle)) for s in self.pending_x],
                x_cap=int(self.settings.x_max_handles or 0) or None)
        except Exception as e:                                    # noqa: BLE001
            if strict:
                raise
            self._err("coverage", e)
            return [], None

    def not_read_reason(self, row: SourceRow) -> Optional[str]:
        """Why a source just added would not be read, or None when it will be. (An X
        account is not in the stream's rules until the next refresh: not a fault.)"""
        got, _ = self._coverage_rows(row.ticker, rows=[row])
        return coverage_mod.not_read_text(got)

    async def costs(self, app_settings: Any = None) -> dict:
        """What each listening source connects to, how often, and what it has cost today
        and since the first record (``costs.build``). Model calls before today cannot
        change, so they are totalled once per ET day and kept; today's are read each time."""
        day = self._today_et()
        start = datetime.combine(day, time.min, tzinfo=ET).astimezone(timezone.utc)
        before = await self._costs_before(day)
        today_rows = await self.store.llm_cost_rows(start, None)
        today = costs_mod.sum_calls(today_rows) if today_rows is not None else None
        listeners = self.parts.listeners or {}
        xl = listeners.get("x")
        x_live = None
        if xl is not None and getattr(xl, "_units_day", None) == day:
            x_live = {"posts": int(getattr(xl, "posts_today", 0) or 0),
                      "lookups": int(getattr(xl, "lookups_today", 0) or 0)}
        consts = {k: float(v) for k in ("edgar", "wires")
                  if isinstance(v := getattr(listeners.get(k), "poll_s", None), (int, float))}
        return costs_mod.build(
            day=day, settings=self.settings, app_settings=app_settings,
            health={k: self._listener_health(k, v) for k, v in listeners.items()},
            repos_health=self._repos_health(), consts=consts,
            x_days=await self.store.x_usage_days(), x_live=x_live,
            calls_before=before, calls_today=today, base=self._settings_base,
            pace_defaults=self._poll_default, pace_set=self.pace_row,
            kept=getattr(self.store, "cost_days", None) is not None)

    async def _costs_before(self, day: date) -> Optional[dict]:
        """Model-call totals of every day before ``day``, per provider — and the place
        finished days are written to the kept table (``pa_cost_days``) before the
        90-day clean-up can remove their calls. Worked out once per ET day; None = a
        read failed (the figure is then "not read", and it is tried again)."""
        if self._cost_before is not None and self._cost_before[0] == day:
            return self._cost_before[1]
        start = datetime.combine(day, time.min, tzinfo=ET).astimezone(timezone.utc)
        read = getattr(self.store, "cost_days", None)
        if read is None:                       # no kept table here: the calls on file only
            rows = await self.store.llm_cost_rows(None, start)
            if rows is None:
                return None
            totals = costs_mod.sum_calls(rows)
            self._cost_before = (day, totals)
            return totals
        stored = await read()
        if stored is None:
            return None
        # Only the calls from the newest kept day on are read (that day again: it may
        # have been half written). Older days come from the kept table alone, so the
        # read stays small however many calls are on file (review 2026-12-29: a read of
        # everything fails above its row limit, and the clean-up would then wait for good).
        last = costs_mod.last_day(stored, before=day)
        since = datetime.combine(last, time.min, tzinfo=ET).astimezone(timezone.utc) \
            if last is not None else None
        rows = await self.store.llm_cost_rows(since, start)
        if rows is None:
            return None
        days, save = costs_mod.merge_days(stored, costs_mod.by_day(rows), before=day)
        saved = await self.store.save_cost_days(save) if save else True
        totals = costs_mod.sum_days(days)
        if saved:                              # not kept after a failed write: tried again
            self._cost_before = (day, totals)
        else:
            log.warning("path_a.listen: %d daily cost totals were not saved — trying again",
                        len(save))
        return totals

    async def report(self, days: int = 5) -> dict:
        days = max(1, min(int(days), 90))
        since = self._today_et() - timedelta(days=days - 1)
        try:
            rows = await self.store.items(since_day=since, limit=5000)
        except Exception as e:                                    # noqa: BLE001
            self._err("report", e)
            rows = None
        if rows is None:
            return {"ok": False, "error": "items unavailable", "days": days}
        rows = [r for r in rows if r.get("ticker") != BTC]        # not a stock's numbers
        summarize = self.parts.summarize
        if summarize is None:
            return {"ok": True, "days": days, "items": len(rows)}
        try:
            out = summarize(list(rows))
        except Exception as e:                                    # noqa: BLE001
            self._err("summarize", e)
            return {"ok": False, "error": "report failed", "days": days}
        res = {"ok": True, "days": days, **(out if isinstance(out, Mapping) else {})}
        fn = getattr(self.store, "closeouts", None)
        if fn is not None:
            # the per-day closeout summaries (pa_runs stage listen_closeout)
            got = await fn(since)
            res["closeouts"] = [{"day": (r.get("detail") or {}).get("day"),
                                 **(r.get("output") or {})}
                                for r in got or [] if isinstance(r, dict)]
        return res


# ================================================================ assembly ==
# One small builder per part. Each imports its module lazily and returns None
# (logged) if the part can't be built, so the service runs with whatever is
# ready. These are the integration seams: adjust here when a part's constructor
# changes.

def _try(name: str, make: Callable[[], Any]) -> Any:
    try:
        return make()
    except Exception as e:                                        # noqa: BLE001
        log.error("path_a.listen: %s not built (%s)", name, type(e).__name__)
        return None


def _admin_notice(app_settings: Any) -> Callable[[str, str], Awaitable[bool]]:
    """The operator's inbox (SUPPORT_EMAIL), sent as Simmer. NOT through
    ``emailer.notify_admin``: that helper lets one admin mail out per hour for the
    whole process and the live-order alerts share it, so a routine mail of ours could
    hold one of those back (review 2026-12-28). The caller keeps its own limit."""
    async def send(subject: str, detail: str) -> bool:
        from html import escape
        from app import emailer
        to = str(getattr(app_settings, "support_email", "") or "")
        if not to:
            return False
        return bool(await emailer.send_email(
            to, f"[admin] {subject}", f"<pre>{escape(detail)}</pre>",
            from_email=str(getattr(app_settings, "simmer_alert_from_email", "") or "") or None))
    return send


def build_alpaca(app_settings: Any) -> Any:
    from app.path_a.listen.listeners.alpaca_news import AlpacaNewsListener
    return AlpacaNewsListener(app_settings)


def build_x(app_settings: Any, get_settings: Optional[Callable[[], ListenSettings]] = None,
            usage: Any = None) -> Any:
    from app.path_a.listen.listeners.x_stream import XStreamListener
    return XStreamListener(app_settings, limits=get_settings, usage=usage)


def build_edgar(app_settings: Any) -> Any:
    from app.path_a.listen.listeners.edgar import EdgarListener
    return EdgarListener(app_settings)


def build_wires(app_settings: Any) -> Any:
    from app.path_a.listen.listeners.wires import WiresListener
    return WiresListener(app_settings)


def build_options_flow(options: Any, get_settings: Callable[[], ListenSettings],
                       hours: Any = None, focus: Any = None) -> Any:
    from app.path_a.listen.listeners.options_flow import OptionsFlowListener
    kw = {"is_regular": hours.is_regular} if hours is not None else {}
    return OptionsFlowListener(options, settings=get_settings, focus=focus, **kw)


def build_tape(client: Any, get_settings: Callable[[], ListenSettings],
               calendar: Any = None, focus: Any = None) -> Any:
    from app.path_a.listen.listeners.tape import TapePoller, timesales_fetcher
    if calendar is None:
        from app.path_a.loop import TradingCalendar
        calendar = TradingCalendar(client)
    return TapePoller(timesales_fetcher(client), settings=get_settings, calendar=calendar,
                      focus=focus)


def build_options(client: Any, get_settings: Callable[[], ListenSettings],
                  hours: Any = None) -> Any:
    from app.path_a.listen.market import OptionsWatch
    kw = {"is_regular": hours.is_regular} if hours is not None else {}
    return OptionsWatch(client, settings=get_settings, **kw)


def build_llm(app_settings: Any, get_settings: Callable[[], ListenSettings],
              record: Optional[Callable[[dict], Awaitable[Any]]] = None,
              spend_reader: Optional[Callable[[datetime], Awaitable[Optional[float]]]] = None,
              window_open: Optional[Callable[[], bool]] = None,
              calls_reader: Optional[Callable[[datetime, str], Awaitable[Optional[int]]]] = None
              ) -> Any:
    from app.path_a import research
    from app.path_a.listen.llm import TieredLLM
    try:
        gemini = research.make_backend("gemini", app_settings)
    except research.BackendError:
        gemini = None                                  # no Gemini key → OpenRouter only
    gemini_for = None
    if gemini is not None:
        key = str(getattr(app_settings, "gemini_api_key", "") or "")
        # the cheap model that reads every headline (settings llm.read_model)
        gemini_for = lambda model: research.GeminiBackend(key, model)   # noqa: E731
    return TieredLLM(settings=get_settings,
                     openrouter_key=str(getattr(app_settings, "openrouter_api_key", "") or ""),
                     gemini=gemini, gemini_for=gemini_for, record=record,
                     spend_reader=spend_reader,
                     window_open=window_open, calls_reader=calls_reader)


def et_midnight(now: datetime) -> datetime:
    """Midnight ET of ``now``'s ET day, as an aware datetime (the cost cap's day)."""
    d = now.astimezone(ET)
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def symbol_checker(client: Any) -> Optional[Callable[[Sequence[str]], Awaitable[Optional[set]]]]:
    """One batched Tradier quote → the symbols that exist (None = the check failed)."""
    fn = getattr(client, "stock_quotes", None)
    if fn is None:
        return None

    async def verify(symbols: Sequence[str]) -> Optional[set]:
        syms = sorted({str(x).upper() for x in symbols if x})[:25]
        if not syms:
            return set()
        try:
            got = await fn(syms)
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a.listen desk: symbol check failed: %s", type(e).__name__)
            return None
        if not isinstance(got, Mapping):
            return None
        return {str(k).upper() for k, q in got.items()
                if isinstance(q, Mapping) and str(q.get("type") or "stock") in ("stock", "etf")}

    return verify


def build_grader(tape: Any, store: Any, get_settings: Callable[[], ListenSettings],
                 window_open: Callable[[], bool] = lambda: True) -> Any:
    from app.path_a.listen.grading import Grader

    async def fresh_bars(ticker: str) -> None:
        # the tape poller is stopped outside the window: read the price directly
        if not window_open() and hasattr(tape, "refresh_bars"):
            await tape.refresh_bars(ticker)
    return Grader(tape, store, settings=get_settings, fresh_bars=fresh_bars)


def build_router() -> Any:
    from app.path_a.listen.router import Router
    return Router()


def _build_publisher(app_settings: Any) -> Any:
    from app.path_a.listen.publish import MarketMoversPublisher
    return MarketMoversPublisher(app_settings)


def _build_desk(get_settings: Callable[[], ListenSettings], llm: Any, store: Any,
                publisher: Any, verify_symbols: Any, *, analyst_for: Callable[[str], Any],
                ensure_analyst: Any, global_handles: Callable[[], frozenset]) -> Any:
    from app.path_a.listen.desk import DeskDeps, MarketDesk
    return MarketDesk(DeskDeps(settings=get_settings, llm=llm, store=store,
                               analyst_for=analyst_for, ensure_analyst=ensure_analyst,
                               verify_symbols=verify_symbols, global_handles=global_handles,
                               publisher=publisher))


class _NullRouter:
    """Used when the real router isn't built: routes only the platform's own symbols."""

    def __init__(self) -> None:
        self.targets = Targets()

    def set_targets(self, targets: Targets) -> None:
        self.targets = targets

    def route(self, item: RawItem) -> list[str]:
        return sorted(set(item.symbols) & self.targets.symbols)


def build_trader(client: Any, get_settings: Callable[[], ListenSettings], options: Any,
                 hours: Any, supabase: Any, excluded: Callable[[str], bool]) -> Any:
    """Stage 2's paper trader over Path A's PaperAccount (its own ledger partition,
    "listen"; no "not validated" cut — the owner's exits are SL / TP / 15:55 only)."""
    from app.path_a.listen.trader import ACCOUNT_KEY, ListenTrader, TraderDeps, accounts_reader
    from app.path_a.paper import PaperAccount
    from app.path_a.store import PathAStore
    from app.path_a.wiring import watchlist_users
    sm = getattr(supabase, "select_many", None)
    paper = PaperAccount(PathAStore(supabase), account_key=ACCOUNT_KEY,
                         settings={"account_key": ACCOUNT_KEY, "validate_within_min": None,
                                   "max_slippage_pct": 0.25},
                         users_for=watchlist_users(sm))
    return ListenTrader(TraderDeps(
        settings=get_settings, paper=paper, options=options, client=client,
        users_for=watchlist_users(sm), accounts=accounts_reader(sm),
        is_regular=hours.is_regular, session_close=hours.session_close, excluded=excluded,
        day_known=hours.day_known,
        day_trades=lambda day: paper.store.paper_trades_of_day(ACCOUNT_KEY, day)))


def build_move_trader(client: Any, get_settings: Callable[[], ListenSettings], options: Any,
                      hours: Any, supabase: Any, excluded: Callable[[str], bool]) -> Any:
    """The confirmed-move book (§18.35 c): the news paper trader's entry, window and
    limits over its own ledger partition (so it takes no slot from the news trades and
    is never counted in the bar), booked for the same users a news trade on the ticker
    is booked for — with two differences. The rows in the users' paper accounts carry
    origin "move" (paper only: the live copy never takes them), and every user gets the
    DEFAULT stop and take-profit, not their own news-trade exits: those are the exits
    the bar was measured with."""
    from app.path_a.listen.trader import (MOVE_ACCOUNT_KEY, MOVE_ORIGIN, ListenTrader,
                                          TraderDeps, paper_flags_reader)
    from app.path_a.paper import PaperAccount
    from app.path_a.store import PathAStore
    from app.path_a.wiring import watchlist_users
    sm = getattr(supabase, "select_many", None)
    paper = PaperAccount(PathAStore(supabase), account_key=MOVE_ACCOUNT_KEY,
                         settings={"account_key": MOVE_ACCOUNT_KEY,
                                   "validate_within_min": None, "max_slippage_pct": 0.25},
                         users_for=watchlist_users(sm), origin=MOVE_ORIGIN)
    return ListenTrader(TraderDeps(
        settings=get_settings, paper=paper, options=options, client=client,
        users_for=watchlist_users(sm), accounts=paper_flags_reader(sm),
        is_regular=hours.is_regular, session_close=hours.session_close, excluded=excluded,
        day_known=hours.day_known, noun="confirmed-move trades",
        day_trades=lambda day: paper.store.paper_trades_of_day(MOVE_ACCOUNT_KEY, day)))


def build_test_trader(client: Any, get_settings: Callable[[], ListenSettings], options: Any,
                      hours: Any, supabase: Any, excluded: Callable[[str], bool], *,
                      account_key: Optional[str] = None, holder_id: Optional[str] = None,
                      read_priority: str = "confirm") -> Any:
    """The test ledger's trader (owner, 2026-12-24): the same entry, exits, window and
    limits as the news paper trader, over its own ledger partition, one holder that is
    no user, and a book that writes to no user's paper account. A trial rule (§18.29)
    gets one of these to itself — another partition (``account_key``), so its own
    limits and totals, and reads that wait behind live ones (``read_priority``)."""
    from app.path_a.listen.trader import (TEST_ACCOUNT_KEY, TEST_HOLDER, ListenTrader,
                                          LocalBook, TraderDeps)
    from app.path_a.paper import PaperAccount
    from app.path_a.store import PathAStore
    key = account_key or TEST_ACCOUNT_KEY
    who = holder_id or TEST_HOLDER

    async def holder(_ticker: str) -> list[str]:
        return [who]

    async def no_accounts(_users: Any) -> list:
        return []                                  # no row → the default stop / target

    paper = PaperAccount(PathAStore(supabase), account_key=key,
                         settings={"account_key": key, "validate_within_min": None,
                                   "max_slippage_pct": 0.25},
                         book=LocalBook(), users_for=holder)
    return ListenTrader(TraderDeps(
        settings=get_settings, paper=paper, options=options, client=client,
        users_for=holder, accounts=no_accounts,
        is_regular=hours.is_regular, session_close=hours.session_close, excluded=excluded,
        day_known=hours.day_known, read_priority=read_priority,
        day_trades=lambda day: paper.store.paper_trades_of_day(key, day)))


def build_listen(app_settings: Any, client: Any, *, may_act: Callable[[], bool],
                 supabase: Any = None, movers: Callable[[], Any] = lambda: None) -> ListenService:
    """Assemble the real ListenService (nothing starts here). Never raises for a part:
    a part that can't be built is left out (logged) and the rest run without it."""
    from app.path_a.listen.store import ListenStore
    from app.path_a.store import PathAStore

    if supabase is None:
        from app import supabase_admin as supabase
    store = ListenStore(supabase)
    ledger = PathAStore(supabase)                      # pa_llm_calls (cost ledger)
    holder: dict[str, ListenService] = {}

    def get_settings() -> ListenSettings:
        svc = holder.get("svc")
        return svc.settings if svc is not None else FAIL_CLOSED

    # Market data: the Simmer backend's shared quote watcher when there is one (it
    # owns the budget for all of Simmer — owner, 2026-12-23); else the raw client
    # behind the listeners' own bucket (review batch 4, MED 3).
    from app.path_a.listen.budget import wrap_client
    client, budget = wrap_client(client, lambda: get_settings().tradier_calls_per_min)
    # Tradier's calendar (half days, holidays — LOW 6), shared by every part.
    from app.path_a.listen.hours import MarketHours
    from app.path_a.loop import TradingCalendar
    calendar = TradingCalendar(client)
    hours = MarketHours(calendar)
    def tape_focus() -> list[str]:
        svc = holder.get("svc")
        return svc.tape_focus() if svc is not None else []

    tape = _try("tape", lambda: build_tape(client, get_settings, calendar, tape_focus))
    options = _try("options", lambda: build_options(client, get_settings, hours))

    async def listen_spend(now: datetime) -> Optional[float]:
        # today's listen_* spend, so a restart never resets the daily cap (MED 3)
        return await store.listen_spend_since(et_midnight(now))

    async def calls_today(now: datetime, stage: str) -> Optional[int]:
        # today's reads of the repo watch / Bitcoin, so a restart never resets those either
        return await store.calls_since(et_midnight(now), stage)

    def window_open() -> bool:
        # the listening window, read live (no LLM call, no analysis outside it)
        svc = holder.get("svc")
        return svc.in_window() if svc is not None else False

    llm = _try("llm", lambda: build_llm(app_settings, get_settings, ledger.save_llm_call,
                                        listen_spend, window_open, calls_today))
    grader = (_try("grader", lambda: build_grader(tape, store, get_settings, window_open))
              if tape else None)
    router = _try("router", build_router) or _NullRouter()
    listeners: dict[str, Any] = {}
    for key, make in (("benzinga", lambda: build_alpaca(app_settings)),
                      ("x", lambda: build_x(app_settings, get_settings, store)),
                      ("edgar", lambda: build_edgar(app_settings)),
                      ("wires", lambda: build_wires(app_settings))):
        lst = _try(key, make)
        if lst is not None:
            listeners[key] = lst
    if tape is not None:
        listeners["tape"] = tape
    if options is not None:
        def focus() -> list[str]:
            svc = holder.get("svc")
            return svc.flow_focus() if svc is not None else []
        flow = _try("options_flow", lambda: build_options_flow(options, get_settings, hours,
                                                               focus))
        if flow is not None:
            listeners["options_flow"] = flow

    # Stage 2 (owner, 2026-12-22): would_trades book debit paper trades (spec §18.16).
    trader = None
    if options is not None:
        trader = _try("paper", lambda: build_trader(client, get_settings, options, hours,
                                                     supabase,
                                                     lambda t: (t.upper() in holder["svc"].excluded
                                                                if holder.get("svc") else False)))

    test_trader = None
    if options is not None:
        test_trader = _try("test paper", lambda: build_test_trader(
            client, get_settings, options, hours, supabase,
            lambda t: (t.upper() in holder["svc"].excluded if holder.get("svc") else False)))

    # The confirmed-move book (§18.35 c). Built always, books only while the rule that
    # passed its bar is live (asked at each item).
    move_trader = None
    if options is not None:
        move_trader = _try("confirmed-move paper", lambda: build_move_trader(
            client, get_settings, options, hours, supabase,
            lambda t: (t.upper() in holder["svc"].excluded if holder.get("svc") else False)))

    # Trial rules (§18.29): one trader per label over its own partition; their reads
    # are "core" — behind every live confirm and trade.
    trial_traders: dict[str, Any] = {}
    if options is not None:
        from app.path_a.listen.budget import TRIAL_PRIORITY
        from app.path_a.listen.trader import (TRIAL_HOLDER, TRIAL_LABELS, trial_account_key,
                                              trial_tier)
        for label in TRIAL_LABELS:
            t = _try(f"trial paper ({label})", lambda label=label: build_test_trader(
                client, get_settings, options, hours, supabase,
                lambda t: (t.upper() in holder["svc"].excluded if holder.get("svc") else False),
                account_key=trial_account_key(label), holder_id=TRIAL_HOLDER,
                read_priority=TRIAL_PRIORITY))
            if t is not None:
                trial_traders[label] = t

    # a booked trial trade, a Bitcoin signal → an alert on the admin's dashboard (never anyone
    # else's), mailed when their own email setting is on
    from app.alert_mail import mail_if_written, mail_soon

    def admins() -> list[str]:
        return (getattr(app_settings, "simmer_admin_user_ids", "") or "").split(",")
    trial_alerts = None
    if trial_traders:
        from app.path_a.listen.trial_alerts import TrialAlerts, alerting
        trial_alerts = TrialAlerts(
            supabase, admins, enabled=lambda: bool(get_settings().trial.alerts), mail=mail_soon,
            unsure=mail_if_written)

    async def on_trial(label: str, ticker: str, direction: Optional[str], **kw: Any) -> dict:
        t = trial_traders.get(label)
        if t is None:
            return {"booked": 0, "reason": "this trial's ledger is not built"}
        return await t.book(ticker, direction, **kw)

    async def trial_room(label: str, ticker: str, direction: Optional[str]) -> Optional[str]:
        """Why this trial could not book now (None = it could) — asked before a search
        is paid for."""
        t = trial_traders.get(label)
        if t is None:
            return "this trial's ledger is not built"
        return await t.room(ticker, direction, tier=trial_tier(label))

    make_analyst = None
    if llm is not None and tape is not None and options is not None:
        from app.path_a.listen.analyst import AnalystDeps, DailyBudget, TickerAnalyst
        from app.path_a.listen.trader import booking_stop

        def after_cutoff(now: datetime) -> bool:
            """No new trade can open any more today (the calendar's close − the gap)."""
            return now >= booking_stop(now, get_settings(), hours.session_close)

        deps = AnalystDeps(settings=get_settings, llm=llm, tape=tape, options=options,
                           on_would_trade=trader.book if trader is not None else None,
                           on_unexplained=(test_trader.book if test_trader is not None
                                           else None),
                           store=store, grader=grader, is_regular=hours.is_regular,
                           in_session=hours.in_session,
                           in_window=lambda now: (holder["svc"].in_window(now)
                                                  if holder.get("svc") else False),
                           flow_whys=DailyBudget(lambda: get_settings().flow_why_daily),
                           after_cutoff=after_cutoff,
                           # a booked trial trade also starts its dashboard alert
                           on_trial=alerting(on_trial, trial_alerts) if trial_traders else None,
                           trial_room=trial_room if trial_traders else None,
                           on_move=move_trader.book if move_trader is not None else None,
                           move_live=lambda: (holder["svc"].move_live()
                                              if holder.get("svc") else False),
                           trial_whys=DailyBudget(lambda: get_settings().trial.search_daily))

        def make_analyst(ticker: str, company: str) -> Any:
            return TickerAnalyst(ticker, company, deps)
    else:
        log.error("path_a.listen: analysts off (llm/tape/options missing)")

    background: dict[str, Callable[[], Awaitable[Any]]] = {}
    if options is not None:
        background["options"] = options.run
    # (the trader's exits loop is NOT a background part: the service runs it whenever
    # the lease is held, through switch-off and after the window — EXITS_KEY)
    stoppers: list[Callable[[], Awaitable[Any]]] = []
    if grader is not None:
        stoppers.append(grader.stop)

    source_map_tick = None
    if llm is not None:
        try:
            from app.path_a.listen.source_map import SourceMapScheduler
            sched = SourceMapScheduler(
                budget_usd=lambda: get_settings().source_map_budget_usd,
                spend_reader=lambda ts: store.stage_spend_since(
                    ts, "listen\\_source\\_map\\_grounded"))

            async def source_map_tick(companies: dict, sources: list) -> None:
                # The scheduler builds the due tickers within its budget and stores
                # the rows itself (insert-only), so nothing comes back to upsert.
                svc = holder.get("svc")
                await sched.refresh(list(companies), store, llm, companies,
                                    get_settings().source_map_days,
                                    keep_going=svc.may_build if svc else (lambda: False))
                return None
        except Exception as e:                                    # noqa: BLE001
            log.error("path_a.listen: source map not built (%s)", type(e).__name__)

    summarize = None
    try:
        from app.path_a.listen import grading as _gr

        def summarize(rows: list) -> dict:
            return _gr.summarize(rows, min_materiality=get_settings().min_materiality)
    except Exception as e:                                        # noqa: BLE001
        log.error("path_a.listen: grading not built (%s)", type(e).__name__)

    x_verify = None
    xl = listeners.get("x")
    if xl is not None and hasattr(xl, "lookup_users"):
        from app.path_a.listen.x_verify import HandleVerifier
        x_verify = _try("x_verify", lambda: HandleVerifier(
            xl.lookup_users, store, reason=lambda: getattr(xl, "last_lookup_error", None)))

    x_parent = None
    if xl is not None and hasattr(xl, "lookup_post"):
        from app.path_a.listen.x_parent import ParentContext
        x_parent = _try("x_parent", lambda: ParentContext(xl.lookup_post, get_settings))

    publisher = _try("publisher", lambda: _build_publisher(app_settings))
    desk = None
    if llm is not None:
        def _svc() -> Optional[ListenService]:
            return holder.get("svc")

        async def ensure(t: str) -> tuple[Optional[Any], str]:
            svc = _svc()
            return (await svc.ensure_analyst(t)) if svc else (None, "not running")

        desk = _try("desk", lambda: _build_desk(
            get_settings, llm, store, publisher, symbol_checker(client),
            analyst_for=lambda t: _svc().analyst_for(t) if _svc() else None,
            ensure_analyst=ensure,
            global_handles=lambda: (_svc().targets.global_handles if _svc() else frozenset())))

    archive = None
    if tape is not None and options is not None:
        from app.path_a.listen.minute_archive import MinuteArchive
        archive = _try("minute archive", lambda: MinuteArchive(
            tape, options, supabase, options_live=lambda at: hours.options_live(at, get_settings().options_open),
            refresh=getattr(tape, "refresh_bars", None)))

    state = None
    if tape is not None:
        from app.path_a.listen.ticker_state import TickerState

        def story_of(t: str, day: date) -> Optional[list]:
            a = _svc().analyst_for(t) if _svc() else None
            story = getattr(a, "story", None)
            return story.public() if story is not None and story.day == day else None

        state = _try("ticker state", lambda: TickerState(
            tape, options, supabase, story=story_of,
            options_live=lambda at: hours.options_live(at, get_settings().options_open)))

    from app.path_a.listen.repo_watch import build_repo_watch
    repos = _try("repos", lambda: build_repo_watch(
        app_settings, llm, store,
        lambda: holder["svc"]._rows_of(DESK) if holder.get("svc") else [],
        get_settings)) if llm is not None else None
    from app.path_a.listen.btc import build_btc
    from app.path_a.listen.btc_alerts import BtcAlerts
    from app.path_a.store import PathAStore
    btc = _try("btc", lambda: build_btc(
        llm, store, get_settings, trades=PathAStore(supabase),
        alerts=BtcAlerts(supabase, admins, mail=mail_soon))) if llm is not None else None
    if btc is not None:                       # what others read, handed over as it is
        if repos is not None:
            repos.on_saved = btc.on_repo
        if desk is not None:
            desk.d.on_read = btc.on_desk
    from app.path_a.listen.pending import PendingWatch
    pending = _try("pending", lambda: PendingWatch(
        llm=llm, client=supabase, settings=lambda: get_settings().pending,
        tickers=lambda: dict(holder["svc"].tickers) if holder.get("svc") else {},
        sources_of=lambda t: holder["svc"]._rows_of(t) if holder.get("svc") else [],
        in_window=lambda: bool(holder["svc"].window_open) if holder.get("svc") else False,
        hours=hours)) if llm is not None else None
    from app.path_a.listen.promotion import PromotionWatch
    promotion = _try("promotion", lambda: PromotionWatch(
        client=supabase, settings=get_settings, notify=_admin_notice(app_settings),
        hours=hours,
        settings_state=lambda: (holder["svc"]._bar_settings_state()
                                if holder.get("svc") else "error"),
        unsaved_trades=lambda: holder["svc"]._bar_unsaved() if holder.get("svc") else 0))
    parts = Parts(router=router, listeners=listeners, make_analyst=make_analyst, llm=llm,
                  background=background, repos=repos, btc=btc, pending=pending, promotion=promotion,
                  target_sinks=[p for p in (options,) if p is not None],
                  source_map_tick=source_map_tick, summarize=summarize, stoppers=stoppers,
                  desk=desk, publisher=publisher, x_verify=x_verify, budget=budget,
                  hours=hours, grader=grader, trader=trader, test_trader=test_trader,
                  move_trader=move_trader,
                  trial_traders=trial_traders, trial_alerts=trial_alerts,
                  x_parent=x_parent,
                  archive=archive, state=state, notify_admin=_admin_notice(app_settings))
    select_many = getattr(supabase, "select_many", None)

    async def fetch_settings() -> Optional[list]:
        if select_many is None:
            return None
        return await select_many(listen_settings.TABLE,
                                 filters={"section": f"eq.{listen_settings.SECTION}"})

    from app.path_a.listen.names import CompanyNames, tradier_fetch
    svc = ListenService(parts=parts, store=store, may_act=may_act, select_many=select_many,
                        movers=movers,
                        names=CompanyNames(tradier_fetch(client), load=store.company_names,
                                           save=store.save_company_names),
                        load_settings=lambda: listen_settings.load(fetch_settings))
    holder["svc"] = svc
    return svc
