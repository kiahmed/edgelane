"""ListenService — runs the Path A2 listeners end to end (spec §18). Stage 1: listen only.

One supervisor task (``run``) owns everything:

- **Lease.** Parts run only while this process holds the Simmer lease
  (``may_act``, polled every ``poll_s``), like ``wiring.run_under_lease``.
  Losing the lease stops every listener and analyst.
- **Settings.** ``listen.settings.load()`` every ``refresh_s``. ``enabled`` False
  stops the listeners and analysts but keeps their state for the API. Each
  listener also has its own toggle.
- **Watched tickers.** The distinct symbols of active ``simmer_watchlist`` rows,
  read only and every ``refresh_s``. RQ rows are on users' watchlists, so RQ
  tickers are included.
- **Registry.** ``store.sources(enabled_only=True)`` every ``refresh_s``; the last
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
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.listen import settings as listen_settings
from app.path_a.listen.models import DESK, RawItem, SourceRow, Targets
from app.path_a.listen.etfs import BROAD_ETFS, INDEX_SYMBOLS, is_etf
from app.path_a.listen.settings import FAIL_CLOSED, LISTENERS, ListenSettings

log = logging.getLogger("edgelane.path_a.listen.service")
ET = ZoneInfo("America/New_York")

TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
#: Index / data-only symbols are never watched by the listeners from the watchlist;
#: ETFs (SPY, QQQ, SMH …) may still get an on-demand analyst from the desk.
NOT_WATCHED = INDEX_SYMBOLS | BROAD_ETFS
MAX_TICKERS = 60
RESTART_BACKOFF_S = (5.0, 15.0, 30.0, 60.0, 120.0)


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
                  dropped: Optional[list] = None) -> Targets:
    """Watched symbols + enabled registry rows + the movers map → ``Targets``.

    Only rows for watched tickers count, plus the market desk's global rows
    (ticker ``'*'``, X only) → ``global_handles``. X handles are lower case with
    no @, at most ``max_x_handles`` distinct (the rest go to ``dropped``). EDGAR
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
        if (max_x_handles is not None and h not in x and h not in glob
                and len(set(x) | glob) >= max_x_handles):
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
                   aliases=aliases, ciks=ciks, global_handles=frozenset(glob))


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
    hours            market hours (``prefetch(now)``, awaited once per refresh)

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
        self.held = False
        self.active = False                    # held AND enabled: parts running
        self.tickers: dict[str, str] = {}      # watched ticker → company
        self.sources: list[SourceRow] = []
        self.targets = Targets()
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
        self.dropped_tickers: list[str] = []   # watchlist symbols over MAX_TICKERS
        self.dropped_handles: list[str] = []   # X rows over x_max_handles
        self.pending_x: list[SourceRow] = []   # auto X rows waiting for their check
        self._movers_cache: Any = None
        self._od_started: dict[date, int] = {}
        self.tickers_company_od: dict[str, str] = {}
        self.rq_tickers: set[str] = set()      # watchlist rows Path B imported (source rq)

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
        self.settings, self.warnings, self.settings_source = s, list(warn), src

    async def read_tickers(self) -> Optional[list[str]]:
        """Distinct active watchlist symbols (read only). None = read failed."""
        if self._select_many is None:
            return None
        try:
            rows = await self._select_many("simmer_watchlist", "symbol,active,source",
                                           {"active": "eq.true"})
        except Exception as e:                                    # noqa: BLE001
            self._err("watchlist", e)
            return None
        if not isinstance(rows, list):
            return None
        out: set[str] = set()
        rq: set[str] = set()
        for r in rows:
            if not isinstance(r, dict):
                continue
            sym = str(r.get("symbol") or "").strip().upper()
            if TICKER_RE.match(sym) and sym not in NOT_WATCHED:
                out.add(sym)
                if str(r.get("source") or "") == "rq":
                    rq.add(sym)
        self.rq_tickers = rq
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
            try:
                await self._names.refresh(list(syms or ()) + list(self.on_demand))
            except Exception as e:                                # noqa: BLE001
                self._err("names", e)
            from app.path_a.listen.names import MoversWithNames
            movers = MoversWithNames(movers, self._names)
        self._movers_cache = movers
        if syms is not None:
            self.tickers = {t: company_for(t, movers) for t in syms}
        self._roll_on_demand()
        rows = None
        try:
            rows = await self.store.sources(enabled_only=True)
        except Exception as e:                                    # noqa: BLE001
            self._err("sources", e)
        if rows is not None:
            self.sources = list(rows)
        self.push_targets()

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
        self.pending_x = list(pending)
        return list(usable)

    def push_targets(self) -> None:
        """Rebuild ``Targets`` (watched + on-demand tickers, usable sources) and hand
        it to every sink."""
        dropped: list[str] = []
        cap = self.settings.x_max_handles
        self.targets = build_targets([*self.tickers.keys(), *self.on_demand.keys()],
                                     self._usable_sources(), self._movers_cache,
                                     max_x_handles=None if cap is None else int(cap),
                                     dropped=dropped)
        if dropped and dropped != self.dropped_handles:
            log.warning("path_a.listen: %d X handles over the %s-handle cap are not followed",
                        len(dropped), cap)
        self.dropped_handles = dropped
        sinks = [self.parts.router, *self.parts.listeners.values(), *self.parts.target_sinks]
        for sink in sinks:
            fn = getattr(sink, "set_targets", None)
            if fn is None:
                continue
            try:
                fn(self.targets)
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

    def _spawn_once(self, key: str, factory: Callable[[], Awaitable[Any]]) -> bool:
        """A one-shot background job (not restarted). False if one is still running."""
        t = self._tasks.get(key)
        if t is not None and not t.done():
            return False
        self._tasks[key] = asyncio.create_task(factory(), name=f"edgelane.path_a.listen.{key}")
        return True

    async def run_x_verify(self) -> dict:
        v = self.parts.x_verify
        rows = list(self.pending_x)
        if v is None or not rows:
            return {}
        movers = self._movers_cache

        def aliases_for(t: str) -> list[str]:
            out = [self.tickers.get(t) or ""]
            if movers is not None:
                try:
                    out += list(movers.aliases_for(t) or ())
                except Exception:                                 # noqa: BLE001
                    pass
            return [a for a in dict.fromkeys(out) if a and a != t]

        try:
            res = await v.verify(rows, aliases_for, self.may_build)
        except Exception as e:                                    # noqa: BLE001
            self._err("x_verify", e)
            return {}
        if res and res.get("checked"):
            self.request_refresh()
        return res or {}

    async def run_source_map(self) -> int:
        tick = self.parts.source_map_tick
        if tick is None or not self.tickers:
            return 0
        try:
            rows = await tick(dict(self.tickers), list(self.sources))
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
        for t in [t for t, d in self.on_demand.items() if d != today or t in self.tickers]:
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
            await self._stop_analyst(t, a)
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
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):               # noqa: BLE001
            pass

    async def _apply(self) -> None:
        """Bring the running parts in line with held / enabled / toggles."""
        should = self.held and self.settings.enabled
        if should and not self.active:
            self.active = True
            for t, a in self.analysts.items():
                await self._start_analyst(t, a)
            await self._desk_call("start")
            log.info("path_a.listen: started (%d tickers)", len(self.tickers))
        elif not should and self.active:
            self.active = False
            for key in [k for k in self._tasks]:
                await self._cancel(key)
            for t, a in self.analysts.items():
                await self._stop_analyst(t, a)
            await self._desk_call("stop")
            await self._run_stoppers()
            log.info("path_a.listen: stopped (%s)", "lease lost" if not self.held else "disabled")
            return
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
            if self.held and (self._refreshed_at is None
                              or now - self._refreshed_at >= self.refresh_s):
                self._refreshed_at = now
                await self._prefetch_hours()
                await self.refresh_settings()
                await self.refresh_registry()
                await self._sync_analysts()
                if self.active:
                    await self._tick_analysts()
                    await self._desk_call("tick")
            await self._apply()
            if not self.active:
                return
            # Slow jobs run in their own tasks, never under this lock (review MED 2);
            # _apply cancels them when the parts stop.
            if self.pending_x and self.parts.x_verify is not None:
                self._spawn_once("once:x_verify", self.run_x_verify)
            if (self._source_map_at is None
                    or now - self._source_map_at >= self.source_map_s):
                if self._spawn_once("once:source_map", self.run_source_map):
                    self._source_map_at = now

    async def _prefetch_hours(self) -> None:
        h = self.parts.hours
        if h is None:
            return
        try:
            await h.prefetch(self.clock())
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
        try:
            h = lst.health()
            return dict(h) if isinstance(h, Mapping) else {"state": "unknown"}
        except Exception:                                         # noqa: BLE001
            return {"state": "unknown", "detail": "health unavailable"}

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
        return {k: str(self._listener_health(k, v).get("state", "unknown"))
                for k, v in self.parts.listeners.items()}

    def snapshot(self) -> dict:
        llm = None
        if self.parts.llm is not None:
            try:
                llm = self.parts.llm.health()
            except Exception:                                     # noqa: BLE001
                llm = {"state": "unknown"}
        tickers: dict[str, dict] = {}
        all_t = {**{t: self.tickers_company_od.get(t, t) for t in self.on_demand},
                 **self.tickers}
        for t, company in sorted(all_t.items()):
            snap = self._analyst_snapshot(t) or {}
            tickers[t] = {"company": company, "on_demand": t not in self.tickers,
                          "sources": [source_dict(s) for s in self.sources if s.ticker == t],
                          "story": snap.get("story") or [],
                          "counts": snap.get("counts") or snap.get("counters") or {}}
        return {"enabled": self.settings.enabled, "active": self.active, "lease_held": self.held,
                "settings_source": self.settings_source, "warnings": list(self.warnings),
                "listeners": {k: self._listener_health(k, v)
                              for k, v in self.parts.listeners.items()},
                "llm": llm, "tickers": tickers,
                "dropped_unrouted": self.dropped_unrouted,
                "dropped_unknown": self.dropped_unknown, "emitted": self.emitted,
                "dropped_etf": self.dropped_etf, "tradier": self._budget_health(),
                "dropped_tickers": list(self.dropped_tickers),
                "dropped_handles": list(self.dropped_handles),
                "x_checks": self._x_checks(),
                "desk": self.desk_snapshot(),
                "errors": dict(self.errors)}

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
        return {**h, "pending": len(self.pending_x)}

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
            out["items"] = list(snap.get("items") or [])
        return out

    async def ticker_detail(self, ticker: str) -> Optional[dict]:
        t = ticker.upper()
        snap = self._analyst_snapshot(t)
        sources = [source_dict(s) for s in self.sources if s.ticker == t]
        if snap is None and t not in self.tickers and not sources:
            return None
        items = (snap or {}).get("items")
        if not items:
            try:
                items = await self.store.items(ticker=t, day=self._today_et()) or []
            except Exception as e:                                # noqa: BLE001
                self._err("items", e)
                items = []
        return {"ticker": t, "company": self.tickers.get(t, t), "watched": t in self.tickers,
                "sources": sources, "story": (snap or {}).get("story") or [],
                "counts": (snap or {}).get("counts") or (snap or {}).get("counters") or {},
                "items": items}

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
        summarize = self.parts.summarize
        if summarize is None:
            return {"ok": True, "days": days, "items": len(rows)}
        try:
            out = summarize(list(rows))
        except Exception as e:                                    # noqa: BLE001
            self._err("summarize", e)
            return {"ok": False, "error": "report failed", "days": days}
        return {"ok": True, "days": days, **(out if isinstance(out, Mapping) else {})}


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
               calendar: Any = None) -> Any:
    from app.path_a.listen.listeners.tape import TapePoller, timesales_fetcher
    if calendar is None:
        from app.path_a.loop import TradingCalendar
        calendar = TradingCalendar(client)
    return TapePoller(timesales_fetcher(client), settings=get_settings, calendar=calendar)


def build_options(client: Any, get_settings: Callable[[], ListenSettings],
                  hours: Any = None) -> Any:
    from app.path_a.listen.market import OptionsWatch
    kw = {"is_regular": hours.is_regular} if hours is not None else {}
    return OptionsWatch(client, settings=get_settings, **kw)


def build_llm(app_settings: Any, get_settings: Callable[[], ListenSettings],
              record: Optional[Callable[[dict], Awaitable[Any]]] = None,
              spend_reader: Optional[Callable[[datetime], Awaitable[Optional[float]]]] = None
              ) -> Any:
    from app.path_a import research
    from app.path_a.listen.llm import TieredLLM
    try:
        gemini = research.make_backend("gemini", app_settings)
    except research.BackendError:
        gemini = None                                  # no Gemini key → OpenRouter only
    return TieredLLM(settings=get_settings,
                     openrouter_key=str(getattr(app_settings, "openrouter_api_key", "") or ""),
                     gemini=gemini, record=record, spend_reader=spend_reader)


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


def build_grader(tape: Any, store: Any, get_settings: Callable[[], ListenSettings]) -> Any:
    from app.path_a.listen.grading import Grader
    return Grader(tape, store, settings=get_settings)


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

    # One Tradier budget for every listener call (review batch 4, MED 3).
    from app.path_a.listen.budget import BudgetedClient, TradierBudget
    budget = TradierBudget(lambda: get_settings().tradier_calls_per_min)
    client = BudgetedClient(client, budget)
    # Tradier's calendar (half days, holidays — LOW 6), shared by every part.
    from app.path_a.listen.hours import MarketHours
    from app.path_a.loop import TradingCalendar
    calendar = TradingCalendar(client)
    hours = MarketHours(calendar)
    tape = _try("tape", lambda: build_tape(client, get_settings, calendar))
    options = _try("options", lambda: build_options(client, get_settings, hours))

    async def listen_spend(now: datetime) -> Optional[float]:
        # today's listen_* spend, so a restart never resets the daily cap (MED 3)
        return await store.listen_spend_since(et_midnight(now))

    llm = _try("llm", lambda: build_llm(app_settings, get_settings, ledger.save_llm_call,
                                        listen_spend))
    grader = _try("grader", lambda: build_grader(tape, store, get_settings)) if tape else None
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

    make_analyst = None
    if llm is not None and tape is not None and options is not None:
        from app.path_a.listen.analyst import AnalystDeps, DailyBudget, TickerAnalyst
        deps = AnalystDeps(settings=get_settings, llm=llm, tape=tape, options=options,
                           store=store, grader=grader, is_regular=hours.is_regular,
                           in_session=hours.in_session, next_open=hours.next_open,
                           flow_whys=DailyBudget(lambda: get_settings().flow_why_daily))

        def make_analyst(ticker: str, company: str) -> Any:
            return TickerAnalyst(ticker, company, deps)
    else:
        log.error("path_a.listen: analysts off (llm/tape/options missing)")

    background: dict[str, Callable[[], Awaitable[Any]]] = {}
    if options is not None:
        background["options"] = options.run
    stoppers: list[Callable[[], Awaitable[Any]]] = []
    if grader is not None:
        stoppers.append(grader.stop)

    source_map_tick = None
    if llm is not None:
        try:
            from app.path_a.listen.source_map import SourceMapScheduler
            sched = SourceMapScheduler()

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
        x_verify = _try("x_verify", lambda: HandleVerifier(xl.lookup_users, store))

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

    parts = Parts(router=router, listeners=listeners, make_analyst=make_analyst, llm=llm,
                  background=background,
                  target_sinks=[p for p in (options,) if p is not None],
                  source_map_tick=source_map_tick, summarize=summarize, stoppers=stoppers,
                  desk=desk, publisher=publisher, x_verify=x_verify, budget=budget,
                  hours=hours)
    select_many = getattr(supabase, "select_many", None)

    async def fetch_settings() -> Optional[list]:
        if select_many is None:
            return None
        return await select_many(listen_settings.TABLE,
                                 filters={"section": f"eq.{listen_settings.SECTION}"})

    from app.path_a.listen.names import CompanyNames, tradier_fetch
    svc = ListenService(parts=parts, store=store, may_act=may_act, select_many=select_many,
                        movers=movers, names=CompanyNames(tradier_fetch(client)),
                        load_settings=lambda: listen_settings.load(fetch_settings))
    holder["svc"] = svc
    return svc
