"""Benzinga headlines through Alpaca's real-time news websocket (spec §18.2).

One connection for every ticker: we subscribe to all news (``"*"``, Alpaca cites
600–900 items a day) and filter on the watched symbols locally, so a watchlist
change never needs a resubscribe. Alpaca allows one news-stream connection per
account; a second client gets "connection limit exceeded" (406), shown as
``down`` with a 5-minute backoff rather than a reconnect storm.

Licensing posture (simmer_news decision 1): ``summary`` and ``content`` are
dropped at parse time — only the headline, URL, author, times and symbols are
kept. Keys come from ``alpaca_key_id`` / ``alpaca_secret_key``; never logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Awaitable, Callable, Iterable, Optional, Protocol

from app.path_a.listen.listeners.base import (Emit, Health, SeenSet, clean_line, parse_iso,
                                              utcnow)
from app.path_a.listen.models import COIN_SYMBOLS, MAX_HEADLINE, RawItem, Targets

log = logging.getLogger("edgelane.path_a.listen.alpaca_news")

NEWS_WS_URL = "wss://stream.data.alpaca.markets/v1beta1/news"
BACKOFF_MAX_S = 60.0
NO_KEY_RECHECK_S = 300.0
LIMIT_BACKOFF_S = 300.0           # 406 connection limit exceeded
SUBSCRIPTION_BACKOFF_S = 900.0    # 409 insufficient subscription
HANDSHAKE_TIMEOUT_S = 15.0
KEY_REFUSED_CODE = 402                    # "auth failed": the key itself is refused
# 401 "not authenticated" / 404 "auth timeout": the sign-in did not complete. That says
# nothing about the key (review 2026-12-29: a timeout must never tell the owner, in
# red, to replace a key that may be fine) — it is retried with the normal backoff.
AUTH_RETRY_CODES = frozenset({401, 404})


class WS(Protocol):
    async def send(self, message: str) -> None: ...
    async def recv(self) -> Any: ...
    async def close(self) -> None: ...


Connect = Callable[[str], Awaitable[WS]]


async def default_connect(url: str) -> WS:
    import websockets   # installed with uvicorn[standard]
    return await websockets.connect(url, open_timeout=HANDSHAKE_TIMEOUT_S, ping_interval=20,
                                    ping_timeout=20, close_timeout=5, max_size=2 ** 20)


class AuthFailed(Exception):
    pass


class AuthNotDone(Exception):
    """The sign-in did not complete (401 / 404): retried — not a verdict on the key."""


class LimitExceeded(Exception):
    pass


class NoSubscription(Exception):
    pass


def parse_frames(raw: Any) -> list[dict]:
    """One websocket frame → its messages (Alpaca sends JSON arrays)."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return []
    if not isinstance(raw, str):
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []


def parse_news(msg: dict, watched: frozenset[str], heard_at: datetime) -> Optional[RawItem]:
    """A ``T == "n"`` message → RawItem when it names a watched symbol, else None.
    Summary / content are never read."""
    if msg.get("T") != "n" or msg.get("id") is None:
        return None
    headline = clean_line(msg.get("headline"), MAX_HEADLINE)
    if not headline:
        return None
    raw_syms = msg.get("symbols") if isinstance(msg.get("symbols"), list) else []
    all_syms = [str(s).strip().upper() for s in raw_syms if isinstance(s, str) and s.strip()]
    hit = tuple(s for s in dict.fromkeys(all_syms) if s in watched)
    if not hit:
        return None
    source = clean_line(msg.get("source"), 60) or "benzinga"
    author = clean_line(msg.get("author"), 120) or source
    url = msg.get("url") if isinstance(msg.get("url"), str) and msg["url"].startswith("http") else None
    return RawItem(platform="benzinga", item_key=f"bz-{msg['id']}", headline=headline,
                   heard_at=heard_at, published_at=parse_iso(msg.get("created_at")),
                   url=url, author=author, symbols=hit, text=headline,
                   meta={"source": source, "n_symbols": len(all_syms),
                         "symbols_all": all_syms[:20],
                         "updated_at": msg.get("updated_at") if isinstance(
                             msg.get("updated_at"), str) else None})


def _error_of(msg: dict) -> Optional[tuple[int, str]]:
    if msg.get("T") != "error":
        return None
    try:
        code = int(msg.get("code"))
    except (TypeError, ValueError):
        code = 0
    return code, clean_line(msg.get("msg"), 120)


def _raise_for(code: int, text: str) -> None:
    if code == KEY_REFUSED_CODE:
        raise AuthFailed(f"{code} {text}")
    if code in AUTH_RETRY_CODES:
        raise AuthNotDone(f"{code} {text}")
    if code == 406:
        raise LimitExceeded(f"{code} {text}")
    if code == 409:
        raise NoSubscription(f"{code} {text}")
    raise RuntimeError(f"alpaca error {code} {text}")


class AlpacaNewsListener:
    name = "benzinga"

    def __init__(self, settings: Any, *, connect: Connect = default_connect,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], datetime] = utcnow, url: str = NEWS_WS_URL,
                 seen_cap: int = 5000):
        self._settings = settings
        self._was_up = False
        self._connect = connect
        self._sleep = sleep
        self._clock = clock
        self.url = url
        self._watched: frozenset[str] = frozenset()
        self._seen = SeenSet(seen_cap)
        self._health = Health()
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------- surface --

    def set_targets(self, targets: Targets) -> None:
        try:
            now = frozenset(s.upper() for s in targets.symbols)
            if now and not self._watched:      # the stocks' hours begin: what Bitcoin alone
                # heard at night is new to them (Bitcoin knows its own)
                self._seen = SeenSet(self._seen.cap)
            self._watched = now
        except Exception:                                         # noqa: BLE001
            pass

    def health(self) -> dict:
        return {**self._health.as_dict(), "watched": len(self._watched)}

    def _keys(self) -> tuple[str, str]:
        k = str(getattr(self._settings, "alpaca_key_id", "") or "").strip()
        s = str(getattr(self._settings, "alpaca_secret_key", "") or "").strip()
        return k, s

    async def run(self, emit: Emit) -> None:
        if self._lock.locked():
            log.warning("alpaca news: run() already active — second call ignored")
            return
        async with self._lock:
            await self._run(emit)

    # ------------------------------------------------------------ internals --

    async def _run(self, emit: Emit) -> None:
        attempt = 0
        while True:
            key, secret = self._keys()
            if not key or not secret:
                self._health.set("no_key", "ALPACA_KEY_ID / ALPACA_SECRET_KEY not set")
                await self._sleep(NO_KEY_RECHECK_S)
                continue
            wait: float
            self._was_up = False
            try:
                self._health.set("starting", "connecting")
                await self._session(key, secret, emit)
                # the server closed the stream cleanly: reconnect soon
                attempt = 0
                wait = 1.0
                self._health.set("down", "stream closed — reconnecting")
            except asyncio.CancelledError:
                raise
            except AuthFailed as e:
                self._health.error(f"auth failed: {e}")
                self._health.set("key_rejected", f"Alpaca rejected the key ({e}) — it needs "
                                                 "a new one in the config")
                wait = NO_KEY_RECHECK_S
            except AuthNotDone as e:
                self._health.error(f"sign-in: {e}")
                if self._was_up:            # the session got up: start the backoff over
                    attempt = 0
                wait = min(BACKOFF_MAX_S, 2.0 ** attempt)
                attempt += 1
                self._health.set("down", f"sign-in did not complete ({e}) — retry in {wait:.0f}s")
            except LimitExceeded as e:
                self._health.error(str(e))
                self._health.set("down", "connection limit exceeded — another client holds "
                                         "the Alpaca news stream")
                wait = LIMIT_BACKOFF_S
            except NoSubscription as e:
                self._health.error(str(e))
                self._health.set("down", f"news not in this Alpaca subscription ({e})")
                wait = SUBSCRIPTION_BACKOFF_S
            except Exception as e:                                # noqa: BLE001
                self._health.error(type(e).__name__)
                if self._was_up:            # the session got up: start the backoff over
                    attempt = 0
                wait = min(BACKOFF_MAX_S, 2.0 ** attempt)
                attempt += 1
                self._health.set("down", f"{type(e).__name__} — retry in {wait:.0f}s")
            await self._sleep(wait)

    async def _session(self, key: str, secret: str, emit: Emit) -> None:
        ws = await self._connect(self.url)
        try:
            await asyncio.wait_for(self._handshake(ws, key, secret, emit), HANDSHAKE_TIMEOUT_S)
            self._health.connected_at = self._clock()
            self._health.set("up", "subscribed to all news; filtering on watched symbols")
            self._was_up = True
            while True:
                raw = await ws.recv()
                for msg in parse_frames(raw):
                    err = _error_of(msg)
                    if err:
                        _raise_for(*err)
                    await self._handle(msg, emit)
        finally:
            try:
                await ws.close()
            except Exception:                                     # noqa: BLE001
                pass

    async def _await(self, ws: WS, want: Callable[[dict], bool], emit: Emit) -> None:
        while True:
            for msg in parse_frames(await ws.recv()):
                err = _error_of(msg)
                if err:
                    _raise_for(*err)
                if want(msg):
                    return
                await self._handle(msg, emit)

    async def _handshake(self, ws: WS, key: str, secret: str, emit: Emit) -> None:
        await self._await(ws, lambda m: m.get("T") == "success" and m.get("msg") == "connected",
                          emit)
        await ws.send(json.dumps({"action": "auth", "key": key, "secret": secret}))
        await self._await(ws, lambda m: m.get("T") == "success"
                          and m.get("msg") == "authenticated", emit)
        await ws.send(json.dumps({"action": "subscribe", "news": ["*"]}))
        await self._await(ws, lambda m: m.get("T") == "subscription", emit)

    async def _handle(self, msg: dict, emit: Emit) -> None:
        if msg.get("T") != "n" or msg.get("id") is None:
            return
        # dedupe on the story id: an updated story re-sends the same id
        if f"bz-{msg['id']}" in self._seen:
            return
        item = parse_news(msg, self._watched | COIN_SYMBOLS, self._clock())
        if item is None:
            return                     # not ours now; an update in market hours may be
        self._seen.add(f"bz-{msg['id']}")
        self._health.item(item.heard_at)
        try:
            await emit(item)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            log.warning("alpaca news: emit failed: %s", type(e).__name__)


def watched_from(symbols: Iterable[str]) -> Targets:
    """Test/helper: a Targets with only ``symbols`` set."""
    return Targets(symbols=frozenset(s.upper() for s in symbols))
