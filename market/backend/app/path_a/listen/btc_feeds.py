"""More ears for Bitcoin, free and without a key (spec FL-3, part 2; owner, 2027-01-01).

``Newsrooms``  the crypto newsrooms' own feeds. CoinMarketCap's news would be the same
               kind of headlines, but its free plan leaves them out; these are the source.
``Crowd``      how the crowd is placed: CoinMarketCap's fear-and-greed number, and from OKX
               what holding a bet costs, how much is bet, and who was forced out in the last
               hour. Context for the case (btc_case): never a clue, never a signal alone.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterable, Mapping, Optional

from app.path_a.listen.btc_forums import Get, HttpBytes, plain
from app.path_a.listen.models import RawItem

log = logging.getLogger("edgelane.path_a.listen.btc_feeds")

NEWSROOMS: dict[str, tuple[str, str]] = {            # site → (name, feed)
    "cointelegraph.com": ("Cointelegraph", "https://cointelegraph.com/rss"),
    "theblock.co": ("The Block", "https://www.theblock.co/rss.xml"),
    "decrypt.co": ("Decrypt", "https://decrypt.co/feed"),
}
OKX = "https://www.okx.com/api/v5"
CROWD: dict[str, tuple[str, str]] = {                # key → (name, address)
    "mood": ("Fear and greed (CoinMarketCap)",
             "https://pro-api.coinmarketcap.com/public-api/v3/fear-and-greed/latest"),
    "funding": ("Cost of holding a bet (OKX)",
                f"{OKX}/public/funding-rate?instId=BTC-USDT-SWAP"),
    "bets": ("Open bets (OKX)",
             f"{OKX}/rubik/stat/contracts/open-interest-volume?ccy=BTC&period=1H"),
    "forced": ("Forced closes (OKX)",
               f"{OKX}/public/liquidation-orders?instType=SWAP&uly=BTC-USDT&state=filled&limit=100"),
}
CONTRACT_BTC = 0.01                                  # one OKX BTC-USDT contract
CROWD_MAX_AGE = timedelta(minutes=30)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _fault(status: int) -> str:
    return ("It could not be reached." if status >= 599 else
            "Its answer could not be read." if status in (200, 598)
            else f"It refused the request (HTTP {status}).")


def parse_feed(raw: bytes, site: str, heard: datetime) -> Optional[list[RawItem]]:
    """An RSS feed → its items. None = not a feed."""
    from defusedxml import ElementTree as SafeET
    try:
        root = SafeET.fromstring(raw)
    except Exception:                                             # noqa: BLE001
        return None
    if root.find("channel") is None:
        return None
    out = []
    for e in root.iter("item"):
        title = " ".join((e.findtext("title") or "").split())
        link = (e.findtext("link") or "").strip()
        try:
            at = parsedate_to_datetime((e.findtext("pubDate") or "").strip())
        except (TypeError, ValueError):
            continue
        if not title or at.tzinfo is None:
            continue
        key = (e.findtext("guid") or link or title).strip()
        out.append(RawItem(
            platform="news", item_key=hashlib.sha1(f"{site}|{key}".encode()).hexdigest()[:20],
            headline=title[:400], heard_at=heard, published_at=at.astimezone(timezone.utc),
            url=link if link.startswith("https://") else None, author=site,
            text=f"{title}\n{plain(e.findtext('description'))[:800]}"))
    return out


class Newsrooms:
    def __init__(self, *, get: Optional[Get] = None, clock: Callable[[], datetime] = _utcnow):
        self._get, self._clock = get or HttpBytes(), clock
        self.faults: dict[str, str] = {}
        self.ok_at: dict[str, datetime] = {}

    async def check(self, max_age: timedelta) -> list[RawItem]:
        """What was published within ``max_age``, oldest first. The caller knows what it
        has had already."""
        out: list[RawItem] = []
        for site, (_, url) in NEWSROOMS.items():
            st, raw = await self._get(url)
            now = self._clock()
            got = parse_feed(raw, site, now) if st == 200 and raw is not None else None
            if got is None:
                self.faults[site] = _fault(st)
                continue
            self.faults.pop(site, None)
            self.ok_at[site] = now
            out += [x for x in got if now - max_age <= x.published_at <= now + timedelta(minutes=5)]
        return sorted(out, key=lambda x: x.published_at)


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def read_mood(d: Any, now: datetime) -> Optional[str]:
    x = d.get("data") if isinstance(d, Mapping) else None
    v = _f(x.get("value")) if isinstance(x, Mapping) else None
    return None if v is None else (f"fear and greed {v:.0f} of 100 "
                                   f"({str(x.get('value_classification') or '?')[:20].lower()})")


def _rows(d: Any) -> list:
    r = d.get("data") if isinstance(d, Mapping) and str(d.get("code")) == "0" else None
    return r if isinstance(r, list) else []


def read_funding(d: Any, now: datetime) -> Optional[str]:
    r = _rows(d)
    v = _f(r[0].get("fundingRate")) if r and isinstance(r[0], Mapping) else None
    if v is None:
        return None
    who = "buyers pay sellers" if v > 0 else "sellers pay buyers" if v < 0 else "nobody pays"
    return f"holding a bet costs {v * 100:+.4f}% per 8 h ({who})"


def read_bets(d: Any, now: datetime) -> Optional[str]:
    r = [(_f(x[0]), _f(x[1])) for x in _rows(d) if isinstance(x, list) and len(x) > 1]
    r = sorted((x for x in r if x[0] and x[1]), reverse=True)
    if not r:
        return None
    old = next((v for t, v in r if r[0][0] - t >= 24 * 3600_000), None)
    return (f"open bets ${r[0][1] / 1e9:.2f}B"
            + (f" ({(r[0][1] / old - 1) * 100:+.1f}% in 24 h)" if old else ""))


def read_forced(d: Any, now: datetime) -> Optional[str]:
    if not (isinstance(d, Mapping) and str(d.get("code")) == "0"):
        return None
    since, usd, n = (now - timedelta(hours=1)).timestamp() * 1000, {"long": 0.0, "short": 0.0}, 0
    full = False
    for g in _rows(d):
        rows = g.get("details") or [] if isinstance(g, Mapping) else []
        for x in rows:
            t, sz, px = _f(x.get("ts")), _f(x.get("sz")), _f(x.get("bkPx"))
            if t is None or sz is None or px is None or x.get("posSide") not in usd:
                continue
            n += 1
            if t >= since:
                usd[x["posSide"]] += sz * CONTRACT_BTC * px
            else:
                full = True                # the list goes back past the hour: nothing is missing
    least = "" if full or n < 100 else "at least "
    return (f"forced out in the last hour: {least}${usd['long'] / 1e6:.2f}M of buyers, "
            f"{least}${usd['short'] / 1e6:.2f}M of sellers")


READ: dict[str, Callable[[Any, datetime], Optional[str]]] = {
    "mood": read_mood, "funding": read_funding, "bets": read_bets, "forced": read_forced}


class Crowd:
    def __init__(self, *, get: Optional[Get] = None, clock: Callable[[], datetime] = _utcnow):
        self._get, self._clock = get or HttpBytes(), clock
        self._said: dict[str, str] = {}
        self.faults: dict[str, str] = {}
        self.ok_at: dict[str, datetime] = {}

    async def check(self, keys: Iterable[str] = tuple(CROWD)) -> None:
        for k in keys:
            st, raw = await self._get(CROWD[k][1])
            said = None
            if st == 200 and raw is not None:
                try:
                    said = READ[k](json.loads(raw), self._clock())
                except (ValueError, TypeError, AttributeError, KeyError, IndexError):
                    said = None
            if said is None:
                self.faults[k] = _fault(st)
                continue
            self.faults.pop(k, None)
            self._said[k], self.ok_at[k] = said, self._clock()

    def words(self) -> str:
        """What is known now; a number older than half an hour is not said."""
        now = self._clock()
        return "; ".join(s for k, s in self._said.items() if now - self.ok_at[k] <= CROWD_MAX_AGE)
