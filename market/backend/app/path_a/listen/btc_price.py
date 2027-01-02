"""Bitcoin's live price and volume (spec "Future listeners", FL-3).

Every trade, streamed over a public websocket that needs no account and no key:
Coinbase Exchange first, Kraken when Coinbase does not answer. When neither stream
holds, the same exchanges' public pages are asked every ``POLL_S`` seconds instead.

Trades become one-minute bars (price and volume). "Normal volume" is the median volume
of the SAME hour of the day over about the last twelve days, from hourly bars: Bitcoin
has no open and no close, but it does have busy and quiet hours.

Volume is one exchange's own. Bars and the normal volume are therefore never mixed
between exchanges: a switch starts both again from the new exchange's own history.

Market data only; nothing about the user is sent.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time as _time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Awaitable, Callable, Mapping, Optional

from app.path_a.listen.listeners.alpaca_news import default_connect, parse_frames

log = logging.getLogger("edgelane.path_a.listen.btc_price")

HEADERS = {"User-Agent": "feed-reader/1.0", "Accept": "application/json"}
KEEP_MINUTES = 26 * 60
#: No trade for this long on an open stream: it is dead, whatever the socket says.
SILENT_S = 45.0
#: A price older than this is not live: no check passes on it.
STALE_S = 60.0
#: … and a signal needs more: the live stream, and a trade this recent (Coinbase trades about
#: 8 times a second and reaches us 0.02 s later, 0.2 s at worst; measured 2027-01-01).
FRESH_S = 10.0
POLL_S = 15.0                 # both streams down: ask the public pages this often …
POLL_FOR_S = 180.0            # … for this long, then try the streams again
HISTORY_EVERY_S = 300.0       # minutes a stream missed are filled in from the exchange
HISTORY_SOON_S = 75.0         # … and soon after a connect (the minute it began in)
NORMAL_EVERY_S = 3600.0
BACKUP_FOR_S = 1800.0         # on the backup, the first exchange is tried again after this
MIN_HOUR_DAYS = 5             # fewer days of an hour than this: no "normal" for it

Get = Callable[[str], Awaitable[Any]]        # url → decoded JSON | None


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def _when(v: Any) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Trade:
    at: datetime
    price: float
    size: float


@dataclass
class Bar:
    """One minute (or hour). ``start``: epoch seconds, UTC."""
    start: int
    open: float
    high: float
    low: float
    close: float
    volume: float


def _bar(start: Any, o: Any, h: Any, lo: Any, c: Any, v: Any) -> Optional[Bar]:
    got = [_num(x) for x in (start, o, h, lo, c, v)]
    if any(x is None for x in got) or min(got[1:5]) <= 0 or got[5] < 0:   # type: ignore[operator,type-var]
        return None
    return Bar(int(got[0]), *got[1:])                                      # type: ignore[arg-type]


# ---------------------------------------------------------------- exchanges --

class Coinbase:
    name = "Coinbase"
    ws_url = "wss://ws-feed.exchange.coinbase.com"
    base = "https://api.exchange.coinbase.com/products/BTC-USD"

    @staticmethod
    def subscribe() -> dict:
        return {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches"]}

    @staticmethod
    def trades(msg: Mapping) -> list[Trade]:
        """``last_match`` (sent once, on subscribing) is a trade made before we
        listened: its volume is in the history already, so it is not counted."""
        if msg.get("type") == "error":
            raise RuntimeError("the exchange refused the subscription")
        if msg.get("type") != "match" or msg.get("product_id") != "BTC-USD":
            return []
        at, p, q = _when(msg.get("time")), _num(msg.get("price")), _num(msg.get("size"))
        return [Trade(at, p, q)] if at and p and p > 0 and q is not None and q >= 0 else []

    def history_url(self, minutes: int) -> str:
        return f"{self.base}/candles?granularity={minutes * 60}"

    @staticmethod
    def history(data: Any) -> Optional[list[Bar]]:
        """Rows of [time, low, high, open, close, volume], newest first."""
        if not isinstance(data, list):
            return None
        bars = [_bar(r[0], r[3], r[2], r[1], r[4], r[5]) for r in data
                if isinstance(r, list) and len(r) >= 6]
        return sorted((b for b in bars if b), key=lambda b: b.start)


class Kraken:
    name = "Kraken"
    ws_url = "wss://ws.kraken.com/v2"
    base = "https://api.kraken.com/0/public/OHLC?pair=XBTUSD"

    @staticmethod
    def subscribe() -> dict:
        return {"method": "subscribe",
                "params": {"channel": "trade", "symbol": ["BTC/USD"], "snapshot": False}}

    @staticmethod
    def trades(msg: Mapping) -> list[Trade]:
        if msg.get("method") == "subscribe" and msg.get("success") is False:
            raise RuntimeError("the exchange refused the subscription")
        if msg.get("channel") != "trade" or msg.get("type") != "update":
            return []
        out = []
        for d in msg.get("data") or []:
            if not isinstance(d, Mapping) or d.get("symbol") != "BTC/USD":
                continue
            at, p, q = _when(d.get("timestamp")), _num(d.get("price")), _num(d.get("qty"))
            if at and p and p > 0 and q is not None and q >= 0:
                out.append(Trade(at, p, q))
        return out

    def history_url(self, minutes: int) -> str:
        return f"{self.base}&interval={minutes}"

    @staticmethod
    def history(data: Any) -> Optional[list[Bar]]:
        """{"error": [], "result": {"XXBTZUSD": [[time, open, high, low, close, vwap,
        volume, count], …], "last": …}}, oldest first."""
        if not isinstance(data, Mapping) or data.get("error"):
            return None
        res = data.get("result")
        rows = next((v for v in res.values() if isinstance(v, list)), None) \
            if isinstance(res, Mapping) else None
        if rows is None:
            return None
        bars = [_bar(r[0], r[1], r[2], r[3], r[4], r[6]) for r in rows
                if isinstance(r, list) and len(r) >= 7]
        return sorted((b for b in bars if b), key=lambda b: b.start)


def normal_volumes(hours: list[Bar], now: datetime) -> dict[int, float]:
    """Hour of the day (UTC) → its median volume PER MINUTE. The running hour is not
    counted; an hour with too few days has no entry."""
    running = int(now.timestamp()) // 3600 * 3600
    by: dict[int, list[float]] = {}
    for b in hours:
        if b.start < running:
            by.setdefault(b.start // 3600 % 24, []).append(b.volume / 60.0)
    return {h: median(v) for h, v in by.items() if len(v) >= MIN_HOUR_DAYS and median(v) > 0}


class HttpJson:
    """GET → decoded JSON, or None. Never raises."""

    def __init__(self, timeout_s: float = 12.0):
        self._timeout, self._client = timeout_s, None

    async def __call__(self, url: str) -> Any:
        import httpx
        try:
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=self._timeout, headers=HEADERS)
            r = await self._client.get(url)
            return r.json() if r.status_code == 200 else None
        except Exception as e:                                    # noqa: BLE001
            log.info("btc price: request failed: %s", type(e).__name__)
            return None


@dataclass(frozen=True)
class Reading:
    """Price and volume since a moment, against what is normal."""
    price: float
    ref: float                       # the price when the news was heard
    move_pct: float
    volume_x: Optional[float]        # None = not known (no normal volume, a gap)
    minutes: int                     # how many minutes the volume covers
    recent_pct: float = 0.0          # the move over those same minutes


@dataclass(frozen=True)
class Burst:
    """The busiest five minutes around a piece of news, against the last five."""
    peak_x: float                    # times normal volume
    peak_at: datetime                # when those five minutes ended
    now_x: float
    quiet_min: int                   # minutes since five minutes last traded half the peak


class BtcPrice:
    def __init__(self, *, get: Optional[Get] = None, connect: Any = default_connect,
                 clock: Callable[[], datetime] = utcnow,
                 monotonic: Callable[[], float] = _time.monotonic,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 venues: Optional[list] = None):
        self._get, self._connect = get or HttpJson(), connect
        self._clock, self._mono, self._sleep = clock, monotonic, sleep
        self._venues = venues or [Coinbase(), Kraken()]
        self.venue: Any = self._venues[0]
        self.bars: dict[int, Bar] = {}
        self.normal: dict[int, float] = {}
        self.hours: list[Bar] = []           # the exchange's hourly bars, for the 24 h figures
        self.normal_tried = False
        self.last: Optional[Trade] = None
        self.how = "starting"                # starting | stream | polling | down
        self.error: Optional[str] = None
        self.history_ok: Optional[bool] = None
        self._normal_at: Optional[float] = None

    # ---- reading
    def live(self) -> bool:
        return (self.last is not None
                and (self._clock() - self.last.at).total_seconds() <= STALE_S)

    def fresh(self) -> bool:
        """Live enough to act on: streamed trade by trade, the last one seconds ago."""
        return (self.how == "stream" and self.last is not None
                and (self._clock() - self.last.at).total_seconds() <= FRESH_S)

    def burst(self, since: datetime) -> Optional[Burst]:
        """From ``since`` to now. None when those minutes or their normal are not known."""
        now_m = int(self._clock().timestamp()) // 60 * 60
        first = int(since.timestamp()) // 60 * 60
        x: list[tuple[int, float]] = []
        for end in range(now_m, first - 60, -60):
            span = range(end - 240, end + 60, 60)
            base = self.normal.get(end // 3600 % 24)
            if not base or any(m not in self.bars for m in span if m != now_m):
                return None
            # (the minute that is running has traded only for a part of itself)
            part = 4 + (self._clock().timestamp() - now_m) / 60 if end == now_m else 5
            x.append((end, sum(self.bars[m].volume for m in span if m in self.bars) / (base * part)))
        if not x:
            return None
        end, peak = max(x, key=lambda e: e[1])
        loud = max(e for e, v in x if v >= peak / 2)
        return Burst(round(peak, 1), datetime.fromtimestamp(end + 60, timezone.utc),
                     round(x[0][1], 1), (now_m - loud) // 60)

    def reading(self, since: datetime, vol_min: int = 5) -> Optional[Reading]:
        """What price and volume did after ``since``. None when the price is not live or
        the minute of ``since`` is not covered — never a guess.

        The reference is the close of the last full minute before ``since``. Volume is
        the last ``vol_min`` minutes, never reaching back before ``since``."""
        if not self.live() or self.last is None:
            return None
        heard = int(since.timestamp()) // 60 * 60
        before = next((self.bars[m] for m in range(heard - 60, heard - 360, -60)
                       if m in self.bars), None)
        if before is None or before.close <= 0:
            return None
        now_m = int(self._clock().timestamp()) // 60 * 60
        start = max(heard, now_m - (max(1, vol_min) - 1) * 60)
        span = range(start, now_m + 60, 60)
        x = None
        base = self.normal.get(now_m // 3600 % 24)
        # the running minute may have no trade yet; an earlier hole is a gap in what we
        # know, and a gap is not "no volume"
        if base and len(span) and all(m in self.bars for m in span if m != now_m):
            vol = sum(self.bars[m].volume for m in span if m in self.bars)
            x = round(vol / (base * len(span)), 2)
        then = next((self.bars[m] for m in range(start - 60, start - 360, -60)
                     if m in self.bars), before)
        return Reading(self.last.price, before.close,
                       round((self.last.price / before.close - 1) * 100, 3), x, len(span),
                       round((self.last.price / then.close - 1) * 100, 3) if then.close > 0 else 0.0)

    def day_change(self) -> tuple[Optional[float], Optional[float]]:
        """(change over 24 h in %, volume over the last 24 finished hours in BTC), from
        the exchange's hourly bars; None where they do not cover it."""
        if self.last is None:
            return None, None
        now = int(self._clock().timestamp())
        by = {b.start: b for b in self.hours}
        old = min((b for b in self.hours if abs(b.start + 3600 - (now - 86400)) <= 1800),
                  key=lambda b: abs(b.start + 3600 - (now - 86400)), default=None)
        chg = round((self.last.price / old.close - 1) * 100, 2) if old and old.close > 0 else None
        running = now // 3600 * 3600
        # (the hour that has just ended may not be in the hourly list yet)
        end = next((h for h in (running - 3600, running - 7200) if h in by), None)
        span = [end - 3600 * i for i in range(24)] if end is not None else []
        vol = round(sum(by[h].volume for h in span), 1) \
            if span and all(h in by for h in span) else None
        return chg, vol

    def problem(self) -> Optional[str]:
        """What is wrong while a live price is there; None = nothing."""
        if self.normal_tried and not self.normal.get(int(self._clock().timestamp()) // 3600 % 24):
            return "Bitcoin's normal volume for this hour is not known, so no signal can be given."
        if self.how == "polling":
            return (f"The live price streams do not answer; {self.venue.name} is asked every "
                    f"{POLL_S:.0f} s instead. No signal is given until a stream is back.")
        if self.how == "stream" and not self.fresh():
            return ("The last Bitcoin trade is more than "
                    f"{FRESH_S:.0f} s old (or this computer's clock is off): no signal is given meanwhile.")
        return None

    def public(self) -> dict:
        chg, vol = self.day_change()
        live = self.live()
        state = "up" if live else "starting" if self.how == "starting" and self.last is None else "down"
        why = {"stream": f"every trade, streamed from {self.venue.name}",
               "polling": f"the live streams do not answer; asking {self.venue.name} every "
                          f"{POLL_S:.0f} s",
               "starting": "connecting"}.get(self.how, "no price source answers")
        if state == "down":
            why = "No live Bitcoin price: no signal can be given until it is back."
        return {"state": state, "detail": why, "source": self.venue.name, "how": self.how,
                "price": self.last.price if self.last else None,
                "at": self.last.at.isoformat() if self.last else None,
                "change_24h_pct": chg, "volume_24h": vol, "error": self.error,
                "problem": self.problem() if live else None}

    # ---- writing
    def add(self, t: Trade) -> None:
        m = int(t.at.timestamp()) // 60 * 60
        b = self.bars.get(m)
        if b is None:
            self.bars[m] = Bar(m, t.price, t.price, t.price, t.price, t.size)
            if len(self.bars) > KEEP_MINUTES + 60:
                cut = m - KEEP_MINUTES * 60
                self.bars = {k: v for k, v in self.bars.items() if k >= cut}
        else:
            b.high, b.low = max(b.high, t.price), min(b.low, t.price)
            b.close, b.volume = t.price, b.volume + t.size
        if self.last is None or t.at >= self.last.at:
            self.last = t

    def _use(self, venue: Any) -> None:
        if venue is not self.venue:
            self.venue, self.bars, self.normal, self.hours = venue, {}, {}, []
            self.normal_tried = False
            self.last, self._normal_at, self.history_ok = None, None, None

    async def load_history(self, *, live_from_poll: bool = False, venue: Any = None) -> bool:
        """Fill the minutes the stream did not see (the exchange's own bars win for every
        finished minute), and once an hour what volume is normal. ``live_from_poll``:
        the newest bar also IS the price (no stream is up). ``venue``: another exchange,
        taken over from only when it answers."""
        v = venue or self.venue
        got = v.history(await self._get(v.history_url(1)))
        if got and venue is not None:
            self._use(v)
        if v is not self.venue:
            return False
        self.history_ok = bool(got)
        if live_from_poll and not got:
            return False                     # it does not answer: ask the other one now
        now = self._clock()
        if got:
            now_m = int(now.timestamp()) // 60 * 60
            for b in got:
                # (a minute that has only just ended may still be short in their table)
                if live_from_poll or b.start < now_m - 60 or b.start not in self.bars:
                    self.bars[b.start] = b
            if live_from_poll:
                # The bar's own time says how fresh it is: an old one is never "now".
                n = got[-1]
                self.how = "polling"         # before the price: it never passes as streamed
                self.last = Trade(min(now, datetime.fromtimestamp(n.start + 60, timezone.utc)),
                                  n.close, 0.0)
        if self._normal_at is None or self._mono() - self._normal_at >= NORMAL_EVERY_S:
            hours = v.history(await self._get(v.history_url(60)))
            if v is self.venue:
                self.normal_tried = True
                if hours:
                    running = int(now.timestamp()) // 3600 * 3600
                    self.hours = [b for b in hours if b.start < running]   # finished ones
                    self.normal = normal_volumes(hours, now)
                    self._normal_at = self._mono()
        return bool(got)

    async def _history_loop(self) -> None:
        await self.load_history()
        await self._sleep(HISTORY_SOON_S)
        while True:
            await self.load_history()
            await self._sleep(HISTORY_EVERY_S)

    async def _stream(self, venue: Any) -> None:
        """One connection. Returns when it is time to try the first exchange again;
        raises when the stream breaks or goes silent. What the other exchange gave is
        dropped only at this one's first trade."""
        ws = await self._connect(venue.ws_url)
        filler: Optional[asyncio.Task] = None
        try:
            await ws.send(json.dumps(venue.subscribe()))
            began = heard = self._mono()
            while True:
                raw = await asyncio.wait_for(ws.recv(), SILENT_S)
                for msg in parse_frames(raw):
                    for t in venue.trades(msg):
                        if filler is None:
                            self._use(venue)
                            filler = asyncio.create_task(self._history_loop(),
                                                         name="pa.listen.btc.history")
                        self.add(t)
                        heard = self._mono()
                        self.how, self.error = "stream", None
                now = self._mono()
                if now - heard > SILENT_S:         # heartbeats only: nothing is traded here
                    raise TimeoutError("silent")
                if venue is not self._venues[0] and now - began > BACKUP_FOR_S:
                    return
        finally:
            if filler is not None:
                filler.cancel()
                await asyncio.gather(filler, return_exceptions=True)
            try:
                await ws.close()
            except Exception:                                     # noqa: BLE001
                pass

    async def _poll(self) -> None:
        """No stream holds: the exchanges' public one-minute bars, every ``POLL_S``."""
        end = self._mono() + POLL_FOR_S
        while self._mono() < end:
            ok = False
            for v in sorted(self._venues, key=lambda x: x is not self.venue):
                if await self.load_history(live_from_poll=True, venue=v):
                    ok = True
                    break
            self.how = "polling" if ok else "down"
            await self._sleep(POLL_S)

    async def run(self) -> None:
        """Keep a live price until cancelled."""
        while True:
            for v in self._venues:
                began = self._mono()
                try:
                    await self._stream(v)
                    break                                   # back to the first exchange
                except asyncio.CancelledError:
                    raise
                except Exception as e:                            # noqa: BLE001
                    self.error = f"{v.name}: {type(e).__name__}"
                    log.warning("btc price: %s stream ended (%s)", v.name, type(e).__name__)
                    if self._mono() - began > 120.0:        # it had worked: reconnect to it
                        await self._sleep(1.0)
                        break
            else:
                await self._poll()


def day_ago(now: datetime) -> datetime:
    return now - timedelta(hours=24)
