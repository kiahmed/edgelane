"""Path A wiring — the real adapters and the lease supervisor (P2 "wire").

main.py makes ONE call, ``start_task(...)``, and only in the ``simmer`` role.
Everything Path B owns is injected from there (the Simmer lease's ``may_act``,
the market-direction reader), so nothing under app/path_a imports Path B (C1;
tests/path_a/test_isolation.py).

- ``TradierMarketData``  the loop's ``MarketData`` over the backend's own
  TradierClient (REST only): chain (spot + near expirations), option quotes,
  prior closes. Refuses inside the C4 quiet window (07:00–09:30 ET) on its own,
  behind the loop's checks.
- ``regime_reader``      Simmer's settled market direction (RQ breadth, then
  Matrix's SPX bias), read-only → "up" / "down" / "none".
- ``watchlist_users``    user ids with a ticker active on their Simmer watchlist
  (read-only; who gets the paper trade).
- feed: ``PATH_A_STREAM_SOURCE`` off (default — webhook-only, no stream, never a
  feed fault), tradier (``stream.TradierStream``, dedicated token), reflex_relay
  (``ReflexRelaySource`` — not built yet, so it runs as off).
- ``run_under_lease``    starts the loop while this process holds the Simmer
  lease and stops it the moment it doesn't (polls ``may_act``, like
  simmer_runner's start/stop). Nothing is flattened on a stop (paper only).

Secrets (webhook HMAC secrets, stream token, relay key) are read from the app
settings here and never logged.
"""
from __future__ import annotations

import asyncio
import logging
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.contracts import Direction

log = logging.getLogger("edgelane.path_a.wiring")
ET = ZoneInfo("America/New_York")

STREAM_SOURCES = ("off", "reflex_relay", "tradier")
QUOTE_CHUNK = 50
MOVERS_REFRESH_S = 600.0
LOAD_WARN_EVERY_S = 60.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _pos(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v > 0 and v == v else None


class QuietWindow(RuntimeError):
    """A REST read asked for inside the C4 quiet window (the loop retries later)."""


# =============================================================== market data

class TradierMarketData:
    """The loop's ``MarketData`` over a TradierClient (or MockTradierClient).

    ``chain(ticker)`` → (spot, rows) with the 0DTE chain (when listed) plus the
    ``n_expirations`` nearest ≥ 1 DTE ones up to ``max_dte`` — enough for
    ``plays.pick_expiration`` whatever ``allow_0dte`` / ``min_dte`` say.
    ``is_quiet()`` True → chain None, quotes {}, prev_closes raises QuietWindow."""

    def __init__(self, client: Any, *, is_quiet: Callable[[], bool] = lambda: False,
                 max_dte: int = 14, n_expirations: int = 2,
                 today: Callable[[], date] = lambda: _utcnow().astimezone(ET).date()):
        self.client = client
        self._quiet = is_quiet
        self.max_dte = max_dte
        self.n_expirations = n_expirations
        self._today = today
        self.calls = 0

    def _is_quiet(self) -> bool:
        try:
            return bool(self._quiet())
        except Exception:                                         # noqa: BLE001
            return True                                           # fail quiet

    def pick_expirations(self, expirations: Iterable[str]) -> list[str]:
        today = self._today()
        zero, later = [], []
        for e in sorted({str(x)[:10] for x in expirations if x}):
            try:
                d = (date.fromisoformat(e) - today).days
            except ValueError:
                continue
            if d == 0:
                zero.append(e)
            elif 1 <= d <= self.max_dte:
                later.append(e)
        return zero[:1] + later[: self.n_expirations]

    async def chain(self, ticker: str) -> Optional[tuple[float, list[dict]]]:
        if self._is_quiet():
            return None
        sym = ticker.upper()
        self.calls += 1
        quotes = await self.client.stock_quotes([sym])
        q = (quotes or {}).get(sym) or {}
        spot = _pos(q.get("last"))
        if spot is None:
            bid, ask = _pos(q.get("bid")), _pos(q.get("ask"))
            spot = (bid + ask) / 2 if bid and ask else _pos(q.get("prevclose"))
        if spot is None:
            return None
        self.calls += 1
        exps = self.pick_expirations(await self.client.option_expirations(sym) or [])
        rows: list[dict] = []
        for e in exps:
            self.calls += 1
            got = await self.client.options_chain(sym, e)
            for r in got or []:
                if isinstance(r, dict):
                    rows.append(r if r.get("expiration_date") else {**r, "expiration_date": e})
        return (spot, rows) if rows else None

    async def option_quotes(self, symbols: Sequence[str]) -> dict[str, tuple[float, float]]:
        if self._is_quiet():
            return {}
        syms = sorted({str(s).strip() for s in symbols if s and str(s).strip()})
        out: dict[str, tuple[float, float]] = {}
        for i in range(0, len(syms), QUOTE_CHUNK):
            self.calls += 1
            for q in await self.client.quotes(syms[i:i + QUOTE_CHUNK]) or []:
                if not isinstance(q, dict) or not q.get("symbol"):
                    continue
                try:
                    bid, ask = float(q.get("bid")), float(q.get("ask"))
                except (TypeError, ValueError):
                    continue
                if bid >= 0 and ask > 0 and ask >= bid:
                    out[str(q["symbol"])] = (bid, ask)
        return out

    async def prev_closes(self, tickers: Sequence[str]) -> dict[str, float]:
        if self._is_quiet():
            raise QuietWindow("tradier quiet window (C4)")
        syms = [t.upper() for t in tickers if t]
        if not syms:
            return {}
        self.calls += 1
        quotes = await self.client.stock_quotes(syms) or {}
        out: dict[str, float] = {}
        for s in syms:
            px = _pos((quotes.get(s) or {}).get("prevclose"))
            if px is not None:
                out[s] = px
        return out


# =============================================================== regime

BULL = frozenset({"bullish", "mild_bullish"})
BEAR = frozenset({"bearish", "mild_bearish"})


def label_to_direction(label: Optional[str]) -> Optional[Direction]:
    if label in BULL:
        return "up"
    if label in BEAR:
        return "down"
    if label == "neutral":
        return "none"
    return None


def regime_reader(settled: Optional[Callable[..., Optional[str]]],
                  sources: Sequence[str] = ("rq_breadth", "matrix")
                  ) -> Callable[[datetime], Awaitable[Optional[Direction]]]:
    """``settled(source, now)`` = simmer_market_direction.settled (injected; read
    only). The first source with a settled reading wins; none → None."""
    async def read(now: datetime) -> Optional[Direction]:
        if settled is None:
            return None
        for src in sources:
            try:
                d = label_to_direction(settled(src, now))
            except Exception:                                     # noqa: BLE001
                d = None
            if d is not None:
                return d
        return None
    return read


# =============================================================== users

def watchlist_users(select_many: Optional[Callable[..., Awaitable[Optional[list]]]],
                    *, ttl_s: float = 60.0,
                    monotonic: Callable[[], float] = _time.monotonic
                    ) -> Callable[[str], Awaitable[list[str]]]:
    """ticker → sorted user ids with it active on their Simmer watchlist (any
    source — a user's RQ rows are on their watchlist too). Read-only; cached
    ``ttl_s`` per ticker; a failed read → [] (not cached). Never raises."""
    cache: dict[str, tuple[float, list[str]]] = {}

    async def users_for(ticker: str) -> list[str]:
        sym = str(ticker or "").strip().upper()
        if not sym or select_many is None:
            return []
        hit = cache.get(sym)
        if hit is not None and monotonic() - hit[0] < ttl_s:
            return list(hit[1])
        try:
            rows = await select_many("simmer_watchlist", "user_id,symbol,active",
                                     {"symbol": f"eq.{sym}", "active": "eq.true"})
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a: watchlist users read failed: %s", type(e).__name__)
            rows = None
        if rows is None:
            return []
        users = sorted({str(r["user_id"]) for r in rows
                        if isinstance(r, dict) and r.get("user_id")})
        cache[sym] = (monotonic(), users)
        return list(users)

    return users_for


# =============================================================== feed

class ReflexRelaySource:
    """The Reflex relay feed (PATH_A_STREAM_SOURCE=reflex_relay) — interface only.
    Same surface as ``stream.TradierStream`` as the loop uses it. Not built yet:
    wiring runs ``reflex_relay`` as feed off until it is."""

    def __init__(self, *, url: str, key: str, may_act: Callable[[], bool]):
        self.url = url
        self._key = key                    # never logged
        self._may_act = may_act

    def on(self, symbol: str, *, on_trade: Any = None, on_quote: Any = None) -> None:
        raise NotImplementedError("ReflexRelaySource is not built yet")

    def set_symbols(self, symbols: Iterable[str]) -> bool:
        raise NotImplementedError("ReflexRelaySource is not built yet")

    async def start(self) -> bool:
        raise NotImplementedError("ReflexRelaySource is not built yet")

    async def stop(self) -> None:
        raise NotImplementedError("ReflexRelaySource is not built yet")

    def health(self) -> dict:
        raise NotImplementedError("ReflexRelaySource is not built yet")


def feed_mode(app_settings: Any) -> str:
    """The configured source, normalised; reflex_relay isn't built → off."""
    v = str(getattr(app_settings, "path_a_stream_source", "off") or "off").strip().lower()
    v = v if v in STREAM_SOURCES else "off"
    return "off" if v == "reflex_relay" else v


def build_stream(app_settings: Any, may_act: Callable[[], bool], tape: Any) -> Any:
    """None in feed-off mode (the loop then runs webhook-only and never sees a
    feed fault), else a stream whose prints/quotes feed the live tape."""
    if feed_mode(app_settings) != "tradier":
        return None
    from app.path_a.stream import TradierStream
    s = TradierStream(settings=app_settings, may_act=may_act)
    s.on("*", on_trade=tape.on_trade, on_quote=tape.on_quote)
    return s


# =============================================================== assembly

@dataclass
class PathA:
    loop: Any
    intake: Any
    store: Any
    paper: Any
    tape: Any
    market: Any
    feed: str
    movers: dict = field(default_factory=dict)      # {"map": MoversMap} read by the intake
    movers_at: float = field(default=0.0)


def build(app_settings: Any, client: Any, *, may_act: Callable[[], bool],
          direction_settled: Optional[Callable[..., Optional[str]]] = None,
          supabase: Any = None) -> PathA:
    """Assemble the real Path A (nothing starts here). ``supabase`` is the
    ``app.supabase_admin`` module (or a fake with select_many / insert_row / …)."""
    from app.path_a import research
    from app.path_a.live_tape import LiveTape
    from app.path_a.loop import PathALoop, TradingCalendar, default_deps, in_tradier_quiet
    from app.path_a.movers_map import MoversMap
    from app.path_a.paper import PaperAccount
    from app.path_a.store import PathAStore
    from app.path_a.webhook import WebhookIntake, parse_secret_spec

    if supabase is None:
        from app import supabase_admin as supabase
    store = PathAStore(supabase)
    backends = {}
    for name in ("gemini", "openai"):
        try:
            backends[name] = research.make_backend(name, app_settings)
        except research.BackendError:
            pass                                    # no key → that backend refuses
    researcher = research.Researcher(backends)
    holder: dict[str, Any] = {}
    tape = LiveTape(on_breakout=lambda b: holder["loop"].on_breakout(b) if "loop" in holder else None)
    stream = build_stream(app_settings, may_act, tape)
    market = TradierMarketData(
        client, is_quiet=lambda: "loop" in holder and in_tradier_quiet(holder["loop"].d.clock(),
                                                                       holder["loop"].s))
    paper = PaperAccount(store, users_for=watchlist_users(getattr(supabase, "select_many", None)))
    deps = default_deps(may_act=may_act, researcher=researcher,
                        calendar=TradingCalendar(client), tape=tape, stream=stream,
                        market=market, paper=paper, store=store,
                        regime=regime_reader(direction_settled))
    loop = PathALoop(deps)
    holder["loop"] = loop
    secrets = parse_secret_spec(str(getattr(app_settings, "path_a_webhook_secrets", "") or ""))
    movers = {"map": MoversMap.from_setup_rows(None)}
    intake = WebhookIntake(secrets=secrets, store=store, movers=lambda: movers["map"])
    return PathA(loop=loop, intake=intake, store=store, paper=paper, tape=tape,
                 market=market, feed=feed_mode(app_settings), movers=movers)


async def refresh_movers(pa: PathA, read_setup: Optional[Callable[[], Awaitable[Optional[list]]]]
                         ) -> None:
    if read_setup is None:
        return
    from app.path_a.movers_map import load_movers_map
    pa.movers["map"] = await load_movers_map(read_setup)


async def run_under_lease(pa: PathA, app_state: Any, may_act: Callable[[], bool], *,
                          poll_s: float = 5.0,
                          read_setup: Optional[Callable[[], Awaitable[Optional[list]]]] = None,
                          sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                          monotonic: Callable[[], float] = _time.monotonic,
                          background: bool = True) -> None:
    """Start the loop while ``may_act()`` (the Simmer lease) holds, stop it when
    it doesn't, forever. Paper positions are restored once (first start)."""
    loaded = False
    load_fails = 0                       # failed restores since the last warning
    warned_at: Optional[float] = None
    try:
        while True:
            try:
                held = bool(may_act())
            except Exception:                                     # noqa: BLE001
                held = False
            if held and not pa.loop._running:
                if not loaded:
                    try:
                        await pa.paper.load()
                        loaded = True
                    except Exception as e:                        # noqa: BLE001
                        # fail closed (no loop), but warn at most once a minute
                        load_fails += 1
                        t = monotonic()
                        if warned_at is None or t - warned_at >= LOAD_WARN_EVERY_S:
                            log.warning("path_a: paper restore failed (%s) x%d — loop not "
                                        "started, retrying", type(e).__name__, load_fails)
                            warned_at, load_fails = t, 0
                if loaded:
                    await pa.loop.start(app_state, background=background)
                    log.info("path_a: loop started (feed=%s)", pa.feed)
            elif not held and pa.loop._running:
                await pa.loop.stop()
                log.info("path_a: loop stopped (Simmer lease not held)")
            if held and monotonic() - pa.movers_at >= MOVERS_REFRESH_S:
                pa.movers_at = monotonic()
                try:
                    await refresh_movers(pa, read_setup)
                except Exception as e:                            # noqa: BLE001
                    log.warning("path_a: movers refresh failed: %s", type(e).__name__)
            await sleep(poll_s)
    finally:
        if pa.loop._running:
            await pa.loop.stop()


def start_task(role: str, app_state: Any, app_settings: Any, client: Any, *,
               may_act: Callable[[], bool],
               direction_settled: Optional[Callable[..., Optional[str]]] = None,
               supabase: Any = None) -> Optional[asyncio.Task]:
    """main.py's single entry: in the ``simmer`` role, build Path A, publish
    ``app_state.path_a_intake`` / ``path_a_store`` / ``path_a_feed`` and start the
    lease supervisor (the loop registers ``path_a_loop`` while it runs). Any other
    role → None, nothing built or set."""
    if role != "simmer":
        return None
    try:
        pa = build(app_settings, client, may_act=may_act, direction_settled=direction_settled,
                   supabase=supabase)
    except Exception as e:                                        # noqa: BLE001
        # Path A must never take Simmer down with it: no Path A this boot.
        log.error("path_a: wiring failed (%s) — Path A is off", type(e).__name__)
        return None
    app_state.path_a_intake = pa.intake
    app_state.path_a_store = pa.store
    app_state.path_a_feed = pa.feed
    sb = supabase
    if sb is None:
        from app import supabase_admin as sb
    # Path A2 listeners (spec §18, Stage 1 listen only): their own supervisor,
    # same lease. A build failure leaves the loop running without them.
    listen = None
    try:
        from app.path_a.listen.service import build_listen
        listen = build_listen(app_settings, client, may_act=may_act, supabase=supabase,
                              movers=lambda: pa.movers.get("map"))
        app_state.path_a_listen = listen
        from app.path_a.listen import readiness_feed
        readiness_feed.attach(listen)          # readiness reads the live window
    except Exception as e:                                        # noqa: BLE001
        log.error("path_a: listeners not built (%s) — loop runs without them",
                  type(e).__name__)
    loop_run = run_under_lease(pa, app_state, may_act,
                               read_setup=getattr(sb, "get_simmer_tickers_setup", None))
    return asyncio.create_task(_run_all(loop_run, listen.run() if listen else None),
                               name="edgelane.path_a")


async def _run_all(*coros: Optional[Awaitable[Any]]) -> None:
    """Run the loop supervisor and the listener supervisor side by side; cancelling
    this task cancels both. One ending never stops the other."""
    tasks = [asyncio.create_task(c) for c in coros if c is not None]
    try:
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):           # noqa: BLE001
                pass
