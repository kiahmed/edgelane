"""Path A live tape feed — Tradier streaming market events (spec §5B, §5A step 1).

Why a stream: Tradier's REST time-and-sales lands seconds late (Reflex measured it,
2026-11-17/18); the §5A budget is detection < 5 s. Reflex's stream design (another
repo, read-only) is **copied, not shared**: session → WebSocket → subscribe →
read, reconnect with a fresh session on any failure, ``timesale`` events for prints.

Protocol (Tradier docs, "Streaming → Market WebSocket"; written from the docs and
Reflex's working client — not exercised live in this round):

1. ``POST https://api.tradier.com/v1/markets/events/session`` (Bearer token) →
   ``{"stream": {"url": "...", "sessionid": "<id>"}}``. A session id must be used to
   connect within ~5 minutes or it expires — so a **fresh session is created right
   before every (re)connect** (that is the "session refresh"); a session error read
   on the socket reconnects at once with a new one. Streaming exists on the
   **production** API only (the sandbox has none).
2. ``wss://ws.tradier.com/v1/markets/events``; send
   ``{"symbols": [...], "sessionid": id, "filter": ["timesale", "quote"],
   "linebreak": true, "validOnly": true}``. Sending a new payload on the open socket
   **replaces** the symbol set (that is how a symbol-set change re-subscribes —
   Reflex does the same).
3. Frames hold one or more newline-separated JSON objects:

   - ``quote``: ``{"type":"quote","symbol":"SPY","bid":281.84,"bidsz":60,
     "bidexch":"M","biddate":"1557757189000","ask":281.85,"asksz":6,
     "askexch":"Z","askdate":"1557757190000"}``
   - ``trade``: ``{"type":"trade","symbol":"SPY","exch":"J","price":"281.85",
     "size":"100","cvol":"30872842","date":"1557757190000","last":"281.85"}``
   - ``timesale``: ``{"type":"timesale","symbol":"SPY","exch":"Q","bid":"281.84",
     "ask":"281.85","last":"281.84","size":"100","date":"1557757189000",
     "seq":2311,"flag":"","cancel":false,"correction":false,"session":"normal"}``
   - ``summary`` / ``tradex``: ignored (they still count as "alive").
   - errors: ``{"error": "<text>"}`` — exact texts are not documented, so they are
     classified by pattern (``SESSION_CONFLICT``, ``SESSION_ERROR``).

   Numbers may arrive as strings; ``date`` is epoch milliseconds.

**Prints come from ``timesale``, not ``trade``** (default ``trade_source="timesale"``):
Reflex verified (2026-11-19) that ``trade`` events outside the regular session carry
yesterday's close with size 0, while ``timesale`` is every print, extended hours
included, with the NBBO at the print. A ``timesale`` with ``cancel``/``correction`` true
is dropped. With ``trade_source="trade"`` the latest ``quote`` per symbol supplies
bid/ask. Either way the latest quote per symbol is kept (``latest_quote``).

**Token and account (brief rule 2, review fix).** The stream uses a dedicated token,
``settings.path_a_tradier_stream_token`` (config key ``PATH_A_TRADIER_STREAM_TOKEN``;
the lead adds the field at wiring time). Tradier most likely limits market-events
sessions per **user (login)**, not per token — a second token on Reflex's login would
pass a token comparison and still kick Reflex's real-money stream. So ``start()``
refuses — StreamFatal, no retry — unless **all** hold:

- ``settings.path_a_stream_separate_account is True`` (config key
  ``PATH_A_STREAM_SEPARATE_ACCOUNT``, default False): the owner's acknowledgement that
  the token belongs to a **separate Tradier user** from Reflex's and EdgeLane's. Code
  cannot check this; the flag makes it a deliberate decision;
- the token is set;
- it differs from every Tradier token EdgeLane already uses (compared in-process with
  ``hmac.compare_digest``; a token is never logged or put in an error).

``start()`` without ``settings`` is refused too.

**Open question — concurrent sessions.** Tradier appears to allow roughly **one
market-events session per user**, and Reflex (another repo) may already stream on the
same account. What a second session does is unverified: either the session ``POST`` /
the socket is refused with an error ("too many sessions", "session limit", …), or the
new session silently **replaces** the old one and the old socket is closed. So:

- an error matching ``SESSION_CONFLICT`` (on the ``POST`` or on the socket) counts as a
  **session conflict**;
- a socket the server closes within ``quick_drop_s`` of subscribing with no data
  message at all is a **quick drop** (what a silent replacement looks like); after
  ``max_quick_drops`` (default 3) in a row it counts as one conflict;
- at ``max_session_conflicts`` conflicts (default **1**: the first one, per ``start()``,
  never reset) the stream **stops for good** — no retry against what may be a live
  session: ``health()["fatal"] = True``, ``fault`` names the cause, an
  ERROR is logged, ``on_fatal`` is called. It never flaps against another session.
  A 401/403 on the session ``POST`` is fatal at once.

Everything else (network errors, 5xx, idle socket, server close) reconnects with capped
exponential backoff + jitter (``backoff_cap_s`` is a hard ceiling). ``fault`` stays None
for a single transient drop (the loop treats a fault as a feed fault and turns Path A
off for the day); it is set after ``fault_after_failures`` failed connects in a row,
cleared on the next good connect. ``last_error`` always holds the latest drop.

**Lease (brief rule 6).** Nothing starts at import. ``start()`` runs only while the
injected ``may_act()`` is True (the Simmer lease, ``simmer_runner.may_act`` — injected,
not imported) and the read loop stops itself as soon as it turns False.

**Idle / heartbeat.** Tradier sends no heartbeats; a quiet socket for
``idle_timeout_s`` while a session is open (``is_active(now)``) is treated as dead and
reconnected. The default connector also uses WebSocket pings (``websockets``).

Everything is injected (session factory, WebSocket connector, clock, sleep, random), so
tests run on scripted fakes with no network.
"""
from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import logging
import random as _random
import re
import time as _time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Optional, Protocol

from app.path_a.contracts import Trade
from app.path_a.tape import ET, session_of

logger = logging.getLogger("path_a.stream")

SESSION_URL = "https://api.tradier.com/v1/markets/events/session"
WS_URL = "wss://ws.tradier.com/v1/markets/events"

# "too many sessions", "session limit reached", "maximum number of sessions",
# "session replaced", "already has an active session", "concurrent sessions" …
SESSION_CONFLICT = re.compile(
    r"too many|session limit|limit of sessions"
    r"|max(imum)?\s+(number\s+of\s+)?(stream(ing)?\s+)?sessions"
    r"|concurrent|replaced|already\s+(has|have|in use|an? active)|another session"
    r"|duplicate session",
    re.IGNORECASE)
# any other error naming the session (expired / invalid / not found) → a new session now
SESSION_ERROR = re.compile(r"session", re.IGNORECASE)


# ------------------------------------------------------------------ errors

class StreamError(Exception):
    """A recoverable stream failure (reconnect with backoff)."""


class StreamFatal(Exception):
    """The stream must not retry (bad/shared token, auth refused, session conflicts)."""


class SessionConflict(StreamError):
    """Tradier refused or replaced our market-events session (one per user)."""


class SessionExpired(StreamError):
    """The session id is no longer valid — reconnect at once with a new one."""


class StreamAuthError(StreamFatal):
    pass


# ------------------------------------------------------------------ shapes

@dataclass(frozen=True)
class Quote:
    """Latest NBBO for a symbol (Tradier ``quote`` event)."""
    symbol: str
    ts: datetime
    bid: Optional[float]
    ask: Optional[float]
    bid_size: Optional[int] = None
    ask_size: Optional[int] = None


class WSConnection(Protocol):
    async def send(self, data: str) -> None: ...
    async def recv(self) -> Any: ...
    async def close(self) -> None: ...


Connector = Callable[[str], Awaitable[WSConnection]]
SessionFactory = Callable[[], Awaitable[str]]
TradeCb = Callable[[str, Trade], Any]
QuoteCb = Callable[[str, Quote], Any]


# ------------------------------------------------------------------ parsing

def _num(x: Any) -> Optional[float]:
    if x is None or isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    return v


def _int(x: Any) -> Optional[int]:
    v = _num(x)
    return None if v is None else int(v)


def _truthy(x: Any) -> bool:
    return x is True or str(x).strip().lower() in ("true", "1", "yes")


def _pos(x: Any) -> Optional[float]:
    v = _num(x)
    return v if v is not None and v > 0 else None


def parse_ts_ms(x: Any) -> Optional[datetime]:
    """Tradier epoch-milliseconds (int or string) → tz-aware ET datetime."""
    v = _num(x)
    if v is None or v <= 0:
        return None
    try:
        return datetime.fromtimestamp(v / 1000.0, tz=timezone.utc).astimezone(ET)
    except (OverflowError, OSError, ValueError):
        return None


def parse_quote(m: dict) -> Optional[Quote]:
    """``quote`` → Quote (ts = the later of bid/ask dates). No side or no date → None."""
    sym = str(m.get("symbol") or "").upper()
    bid, ask = _pos(m.get("bid")), _pos(m.get("ask"))
    if not sym or (bid is None and ask is None):
        return None
    ts = max([t for t in (parse_ts_ms(m.get("biddate")), parse_ts_ms(m.get("askdate")))
              if t is not None], default=None)
    if ts is None:
        return None
    return Quote(symbol=sym, ts=ts, bid=bid, ask=ask,
                 bid_size=_int(m.get("bidsz")), ask_size=_int(m.get("asksz")))


def parse_timesale(m: dict) -> Optional[Trade]:
    """``timesale`` → Trade with the NBBO at the print. Cancels/corrections, zero
    size, non-positive prices and missing dates → None."""
    if _truthy(m.get("cancel")) or _truthy(m.get("correction")):
        return None
    price, size, ts = _pos(m.get("last")), _int(m.get("size")), parse_ts_ms(m.get("date"))
    if price is None or size is None or size <= 0 or ts is None:
        return None
    return Trade(ts=ts, price=price, size=size, bid=_pos(m.get("bid")), ask=_pos(m.get("ask")))


def parse_trade(m: dict, quote: Optional[Quote] = None) -> Optional[Trade]:
    """``trade`` → Trade, bid/ask from the latest quote. Size 0 (the frozen
    extended-hours 'trade' Reflex saw) → None."""
    price = _pos(m.get("price"))
    if price is None:
        price = _pos(m.get("last"))
    size, ts = _int(m.get("size")), parse_ts_ms(m.get("date"))
    if price is None or size is None or size <= 0 or ts is None:
        return None
    return Trade(ts=ts, price=price, size=size,
                 bid=quote.bid if quote else None, ask=quote.ask if quote else None)


def split_messages(raw: Any) -> tuple[list[dict], int]:
    """One frame → (JSON objects, count of unparseable lines)."""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", errors="replace")
    out: list[dict] = []
    bad = 0
    for line in str(raw).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            m = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(m, dict):
            out.append(m)
        else:
            bad += 1
    return out, bad


def classify_error(text: str) -> StreamError:
    text = text or ""
    if SESSION_CONFLICT.search(text):
        return SessionConflict(f"Tradier session conflict: {text[:200]}")
    if SESSION_ERROR.search(text):
        return SessionExpired(f"Tradier session error: {text[:200]}")
    return StreamError(f"Tradier stream error: {text[:200]}")


# ------------------------------------------------------------------ token + defaults

SEPARATE_ACCOUNT_MSG = (
    "PATH_A_STREAM_SEPARATE_ACCOUNT is not true — Path A's stream token must belong to a "
    "separate Tradier user from Reflex's and EdgeLane's (Tradier limits market-events "
    "sessions per user, so a token on the same login would kick Reflex's live stream)")


def resolve_stream_token(settings: Any) -> str:
    """The dedicated Path A stream token, or StreamFatal (brief rule 2 + review fix):
    the separate-account acknowledgement must be True, the token set and different
    from every EdgeLane Tradier token. Never logs or echoes a token."""
    if settings is None:
        raise StreamFatal("no settings: cannot read PATH_A_TRADIER_STREAM_TOKEN / "
                          "PATH_A_STREAM_SEPARATE_ACCOUNT")
    if getattr(settings, "path_a_stream_separate_account", False) is not True:
        raise StreamFatal(SEPARATE_ACCOUNT_MSG)
    tok = str(getattr(settings, "path_a_tradier_stream_token", "") or "").strip()
    if not tok:
        raise StreamFatal("PATH_A_TRADIER_STREAM_TOKEN is not set — Path A's stream "
                          "needs its own Tradier token")
    for name in ("tradier_token", "tradier_token_sandbox", "active_tradier_token"):
        try:
            other = getattr(settings, name, "")
        except Exception:                      # a property that can't evaluate
            other = ""
        if isinstance(other, str) and other.strip() and hmac.compare_digest(
                tok.encode(), other.strip().encode()):
            raise StreamFatal("PATH_A_TRADIER_STREAM_TOKEN equals a Tradier token EdgeLane "
                              "already uses — refusing (one stream session per user)")
    return tok


def tradier_session_factory(token: str, *, url: str = SESSION_URL, transport: Any = None,
                            timeout: float = 15.0) -> SessionFactory:
    """Default session creator (httpx POST). ``transport`` lets tests inject an
    ``httpx.MockTransport``. Errors never carry the token."""
    async def create() -> str:
        import httpx
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=timeout, transport=transport) as c:
                r = await c.post(url, headers=headers)
        except httpx.HTTPError as e:
            raise StreamError(f"session POST failed: {type(e).__name__}") from None
        body = r.text[:300]
        if r.status_code in (401, 403):
            raise StreamAuthError(f"session POST refused (HTTP {r.status_code})")
        if SESSION_CONFLICT.search(body) and (r.status_code >= 400 or "error" in body.lower()):
            raise SessionConflict(f"session POST: HTTP {r.status_code} {body[:200]}")
        if r.status_code >= 400:
            raise StreamError(f"session POST: HTTP {r.status_code} {body[:200]}")
        try:
            sid = (r.json().get("stream") or {}).get("sessionid")
        except (ValueError, AttributeError):
            sid = None
        if not sid:
            raise StreamError("session POST: no sessionid in the response")
        return str(sid)
    return create


async def websockets_connector(url: str) -> WSConnection:
    """Default connector (``websockets``; pings keep the socket honest)."""
    import websockets
    return await websockets.connect(url, ping_interval=20, ping_timeout=20,
                                    open_timeout=15, max_size=2 ** 22)


def default_is_active(now: datetime) -> bool:
    """Idle detection only while some session is open (04:00–20:00 ET)."""
    return session_of(now) != "closed"


# ------------------------------------------------------------------ the client

@dataclass
class StreamConfig:
    ws_url: str = WS_URL
    filters: tuple[str, ...] = ("timesale", "quote")
    trade_source: str = "timesale"            # "timesale" | "trade"
    valid_only: bool = True
    backoff_base_s: float = 1.0
    backoff_cap_s: float = 60.0               # hard ceiling on any wait
    jitter: float = 0.5                       # delay × (1 − jitter·U[0,1))
    stable_s: float = 60.0                    # a connection this long (with data) resets backoff
    idle_timeout_s: float = 120.0
    recv_poll_s: float = 1.0                  # how often the read loop checks lease/idle/resub
    max_session_conflicts: int = 1           # first conflict is fatal (review fix)
    quick_drop_s: float = 10.0
    max_quick_drops: int = 3
    fault_after_failures: int = 3             # consecutive failed connects before `fault`


@dataclass
class StreamStats:
    msgs: int = 0
    data_msgs: int = 0
    trades: int = 0
    quotes: int = 0
    parse_errors: int = 0
    dropped_prints: int = 0
    reconnects: int = 0
    sessions_created: int = 0
    session_conflicts: int = 0
    quick_drops: int = 0                      # consecutive
    failures: int = 0                         # consecutive failed connections
    callback_errors: int = 0


class TradierStream:
    """Async Tradier market-events client with per-symbol dispatch.

    ``start()`` / ``stop()`` are driven by the caller (the Path A loop, under the
    Simmer lease); ``set_symbols`` may be called any time (idempotent; re-subscribes
    the open socket); ``on(symbol | "*", on_trade=, on_quote=)`` registers callbacks
    (sync or async; an exception in one is logged and counted, never kills the
    stream). ``settings`` is required: it supplies the dedicated token and the
    separate-account acknowledgement, both checked on every start, also when a
    ``session_factory`` is injected; ``session_factory`` / ``connector`` are for
    tests."""

    def __init__(self, *, settings: Any = None, may_act: Callable[[], bool],
                 session_factory: Optional[SessionFactory] = None,
                 connector: Optional[Connector] = None,
                 config: Optional[StreamConfig] = None,
                 is_active: Callable[[datetime], bool] = default_is_active,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 clock: Callable[[], float] = _time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 rng: Callable[[], float] = _random.random,
                 on_fatal: Optional[Callable[[str], Any]] = None):
        self._settings = settings
        self._may_act = may_act
        self._session_factory = session_factory
        self._connector = connector or websockets_connector
        self.cfg = config or StreamConfig()
        self._is_active = is_active
        self._now = now
        self._clock = clock
        self._sleep = sleep
        self._rng = rng
        self._on_fatal = on_fatal
        self._symbols: list[str] = []
        self._resub = False
        self._symbols_event: Optional[asyncio.Event] = None
        self._trade_cbs: dict[str, list[TradeCb]] = {}
        self._quote_cbs: dict[str, list[QuoteCb]] = {}
        self._quotes: dict[str, Quote] = {}
        self._task: Optional[asyncio.Task] = None
        self._ws: Optional[WSConnection] = None
        self._stopping = False
        self.stats = StreamStats()
        self.connected = False
        self.fault: Optional[str] = None
        self.last_error: Optional[str] = None
        self.fatal = False
        self.stopped_reason: Optional[str] = None
        self._last_msg_mono: Optional[float] = None
        self._last_msg_at: Optional[datetime] = None
        self._attempt = 0
        self._expired_row = 0

    # -------------------------------------------------------------- public API

    def on(self, symbol: str, *, on_trade: Optional[TradeCb] = None,
           on_quote: Optional[QuoteCb] = None) -> None:
        key = "*" if symbol == "*" else symbol.upper()
        if on_trade is not None:
            self._trade_cbs.setdefault(key, []).append(on_trade)
        if on_quote is not None:
            self._quote_cbs.setdefault(key, []).append(on_quote)

    def set_symbols(self, symbols: Iterable[str]) -> bool:
        """Replace the subscribed set. True when it changed (the open socket is then
        re-subscribed within ``recv_poll_s``)."""
        new = sorted({str(s).strip().upper() for s in symbols if str(s).strip()})
        if new == self._symbols:
            return False
        self._symbols = new
        self._resub = True
        for s in list(self._quotes):
            if s not in new:
                del self._quotes[s]
        if self._symbols_event is not None:
            self._symbols_event.set()
        return True

    @property
    def symbols(self) -> list[str]:
        return list(self._symbols)

    def latest_quote(self, symbol: str) -> Optional[Quote]:
        return self._quotes.get(symbol.upper())

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> bool:
        """Start the reader task. False (nothing started) when the lease isn't held
        or the stream already stopped fatally. StreamFatal (and fatal status) when
        the dedicated token is missing or shared."""
        if self.running:
            return True
        if self.fatal:
            return False
        if not self._may_act():
            self.stopped_reason = "lease"
            return False
        try:
            tok = resolve_stream_token(self._settings)      # also when a factory is injected
        except StreamFatal as e:
            self._go_fatal(str(e))
            raise
        if self._session_factory is None:
            self._session_factory = tradier_session_factory(tok)
        self._stopping = False
        self.stopped_reason = None
        self.stats.session_conflicts = 0
        self.stats.quick_drops = 0
        self._symbols_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="path_a.stream")
        return True

    async def stop(self) -> None:
        self._stopping = True
        if self._symbols_event is not None:
            self._symbols_event.set()
        t = self._task
        if t is not None and not t.done():
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        await self._close_ws()
        self._task = None
        if self.stopped_reason is None:
            self.stopped_reason = "stopped"

    async def wait(self) -> None:
        """Wait for the reader task to end (tests; a fatal or lease stop ends it)."""
        if self._task is not None:
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def health(self) -> dict:
        """JSON-safe status. The loop treats ``fatal`` or ``fault`` as a feed fault."""
        lm = self._last_msg_at
        s = self.stats
        return {"connected": self.connected,
                "last_msg_at": lm.isoformat() if lm else None,
                "reconnects": s.reconnects, "fault": self.fault, "fatal": self.fatal,
                "last_error": self.last_error, "symbols": list(self._symbols),
                "session_conflicts": s.session_conflicts, "quick_drops": s.quick_drops,
                "sessions_created": s.sessions_created, "msgs": s.msgs, "trades": s.trades,
                "quotes": s.quotes, "parse_errors": s.parse_errors,
                "dropped_prints": s.dropped_prints, "callback_errors": s.callback_errors,
                "running": self.running, "stopped_reason": self.stopped_reason}

    def backoff_delay(self, attempt: int) -> float:
        """Capped exponential backoff with jitter; never above ``backoff_cap_s``."""
        d = min(self.cfg.backoff_cap_s, self.cfg.backoff_base_s * (2 ** min(30, max(0, attempt - 1))))
        d *= 1.0 - self.cfg.jitter * min(max(self._rng(), 0.0), 1.0)
        return max(0.0, min(self.cfg.backoff_cap_s, d))

    # -------------------------------------------------------------- internals

    def _go_fatal(self, why: str) -> None:
        self.fatal = True
        self.fault = why
        self.connected = False
        self.stopped_reason = "fatal"
        logger.error("Path A stream STOPPED (no retry): %s", why)
        if self._on_fatal is not None:
            try:
                self._on_fatal(why)
            except Exception:
                logger.exception("on_fatal callback failed")

    def _payload(self, sid: str) -> str:
        return json.dumps({"symbols": self._symbols, "sessionid": sid,
                           "filter": list(self.cfg.filters), "linebreak": True,
                           "validOnly": self.cfg.valid_only})

    async def _close_ws(self) -> None:
        ws, self._ws = self._ws, None
        self.connected = False
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    def _lease_lost(self) -> bool:
        if self._may_act():
            return False
        self.stopped_reason = "lease"
        logger.info("Path A stream stopping: Simmer lease not held")
        return True

    async def _wait_for_symbols(self) -> None:
        ev = self._symbols_event
        assert ev is not None
        while not self._symbols and not self._stopping and self._may_act():
            ev.clear()
            try:
                await asyncio.wait_for(ev.wait(), timeout=self.cfg.recv_poll_s)
            except asyncio.TimeoutError:
                pass

    async def _run(self) -> None:
        try:
            await self._run_inner()
        finally:
            await self._close_ws()

    def _count_conflict(self, why: str) -> bool:
        """Count one session conflict; True when the stream must stop for good."""
        self.stats.session_conflicts += 1
        n, cap = self.stats.session_conflicts, self.cfg.max_session_conflicts
        logger.error("Path A stream session conflict %d/%d: %s", n, cap, why)
        if n >= cap:
            self._go_fatal(f"{n} session conflicts (another market-events session on this "
                           f"Tradier user?) — last: {why}")
            return True
        return False

    def _note_failure(self, why: str) -> None:
        self.last_error = why
        self.stats.failures += 1
        if self.stats.failures >= self.cfg.fault_after_failures:
            self.fault = f"{self.stats.failures} failed connections in a row — last: {why}"

    async def _run_inner(self) -> None:
        while not self._stopping:
            if self._lease_lost():
                return
            await self._wait_for_symbols()
            if self._stopping or self._lease_lost():
                return
            if not self._symbols:
                continue
            delay: Optional[float] = None          # None = backoff
            try:
                await self._connect_and_read()
                delay = 0.0                        # read loop ended cleanly (resub to none / lease)
            except StreamFatal as e:
                self._go_fatal(str(e))
                return
            except SessionConflict as e:
                self._note_failure(str(e))
                if self._count_conflict(str(e)):
                    return
            except SessionExpired as e:
                self.last_error = str(e)
                logger.warning("Path A stream: %s — new session now", e)
                self._expired_row += 1
                delay = 0.0 if self._expired_row == 1 else None   # once at once, then backoff
            except asyncio.CancelledError:
                raise
            except Exception as e:                 # network, server close, idle socket
                self._note_failure(f"{type(e).__name__}: {str(e)[:200]}")
                logger.warning("Path A stream dropped: %s", self.last_error)
            if self.fatal or self._stopping:
                return
            if self.stats.quick_drops >= self.cfg.max_quick_drops:
                self.stats.quick_drops = 0
                if self._count_conflict(f"{self.cfg.max_quick_drops} quick drops in a row after "
                                        f"subscribe (session silently replaced?)"):
                    return
            if self._stopping or self._lease_lost():
                return
            self.stats.reconnects += 1
            if delay is None:
                self._attempt += 1
                delay = self.backoff_delay(self._attempt)
            if delay > 0:
                await self._sleep(delay)

    async def _connect_and_read(self) -> None:
        assert self._session_factory is not None
        sid = await self._session_factory()
        self.stats.sessions_created += 1
        ws = await self._connector(self.cfg.ws_url)
        self._ws = ws
        await ws.send(self._payload(sid))
        self._resub = False
        self.connected = True
        t0 = self._clock()
        self._last_msg_mono = t0
        data0 = self.stats.data_msgs
        logger.info("Path A stream connected, %d symbols", len(self._symbols))
        try:
            await self._read_loop(ws, sid)
        except Exception:
            if self.stats.data_msgs == data0 and self._clock() - t0 < self.cfg.quick_drop_s:
                self.stats.quick_drops += 1
            raise
        finally:
            if self.stats.data_msgs > data0:
                self.stats.quick_drops = 0
                self.stats.failures = 0
                self._expired_row = 0
                self.fault = None
                if self._clock() - t0 >= self.cfg.stable_s:
                    self._attempt = 0
            await self._close_ws()

    async def _read_loop(self, ws: WSConnection, sid: str) -> None:
        while True:
            if self._stopping:
                return
            if self._lease_lost():
                self._stopping = True
                return
            if self._resub:
                self._resub = False
                if not self._symbols:
                    return                          # nothing to watch: close, wait for symbols
                await ws.send(self._payload(sid))
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=self.cfg.recv_poll_s)
            except asyncio.TimeoutError:
                quiet = self._clock() - (self._last_msg_mono or self._clock())
                if quiet >= self.cfg.idle_timeout_s and self._is_active(self._now()):
                    raise StreamError(f"no message for {int(quiet)} s while the market is open")
                continue
            if raw is None:
                raise StreamError("socket closed by the server")
            self._last_msg_mono = self._clock()
            self._last_msg_at = self._now()
            await self._handle_frame(raw)

    async def _handle_frame(self, raw: Any) -> None:
        msgs, bad = split_messages(raw)
        self.stats.parse_errors += bad
        data0 = self.stats.data_msgs
        try:
            await self._handle_msgs(msgs)
        finally:
            if self.stats.data_msgs > data0 and (self.fault or self.stats.failures):
                self.stats.failures = 0             # data flows again: the feed is healthy
                self.stats.quick_drops = 0
                self._expired_row = 0
                self.fault = None

    async def _handle_msgs(self, msgs: list[dict]) -> None:
        for m in msgs:
            self.stats.msgs += 1
            if "error" in m and not m.get("type"):
                raise classify_error(str(m.get("error")))
            typ = m.get("type")
            sym = str(m.get("symbol") or "").upper()
            if sym not in self._symbols:
                continue                           # an unsubscribed symbol can trail a resub
            self.stats.data_msgs += 1
            if typ == "quote":
                q = parse_quote(m)
                if q is None:
                    self.stats.parse_errors += 1
                    continue
                self.stats.quotes += 1
                self._quotes[sym] = q
                await self._dispatch(self._quote_cbs, sym, q)
            elif typ in ("timesale", "trade") and typ == self.cfg.trade_source:
                t = parse_timesale(m) if typ == "timesale" else parse_trade(m, self._quotes.get(sym))
                if t is None:
                    self.stats.dropped_prints += 1
                    continue
                self.stats.trades += 1
                await self._dispatch(self._trade_cbs, sym, t)
            # summary / tradex / the other print type: alive, not used

    async def _dispatch(self, table: dict, sym: str, item: Any) -> None:
        for cb in table.get(sym, []) + table.get("*", []):
            try:
                r = cb(sym, item)
                if inspect.isawaitable(r):
                    await r
            except Exception:
                self.stats.callback_errors += 1
                logger.exception("Path A stream callback failed for %s", sym)
