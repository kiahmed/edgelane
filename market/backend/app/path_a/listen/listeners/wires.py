"""Press-release wires — where companies publish material news first (§18.2, Reg FD).

Polls each wire's public RSS every minute (conditional GET), matches releases to
watched tickers — first by the exchange tag every US release carries
("(NASDAQ: ALAB)", "(NYSE: KLAC)"), else by company name / alias from
``Targets.aliases`` (same word-boundary / case rules as the movers map) — and
emits the release headline. The description is read for matching only; it is
never stored or emitted (bodies are not carried — simmer_news decision 1).

Feeds (verified 2026-12-21 with one GET each, honest non-browser User-Agent):
- PR Newswire  news-releases-list.rss      200, ~20 items
- Business Wire home feed                   200, ~18 items, ETag + Last-Modified
- GlobeNewswire public-companies feed       403 to automated clients — NOT used
  (not worked around; can be re-added in ``feeds`` if they ever allow it)

First poll after start primes the seen-set without emitting releases older
than 15 minutes.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

import httpx
from defusedxml import ElementTree as SafeET

from app.path_a.listen.listeners.base import Emit, Health, SeenSet, clean_line, utcnow
from app.path_a.listen.models import MAX_HEADLINE, RawItem, Targets
from app.path_a.movers_map import CASE_SENSITIVE_ALIASES, MoversMap

log = logging.getLogger("edgelane.path_a.listen.wires")

USER_AGENT = "FacadesSimmer/1.0 (+https://facades.trade)"
POLL_S = 60.0
PRIME_FRESH = timedelta(minutes=15)
MAX_FEED_BYTES = 3 * 1024 * 1024
ERROR_BACKOFF_MAX_S = 600.0


@dataclass(frozen=True)
class Feed:
    name: str
    url: str


DEFAULT_FEEDS: tuple[Feed, ...] = (
    Feed("prnewswire", "https://www.prnewswire.com/rss/news-releases-list.rss"),
    Feed("businesswire", "https://feed.businesswire.com/rss/home/?rss=G1QFDERJXkJeEFtRWA=="),
)

_EXCH = (r"(?:NASDAQ(?:\s*(?:GS|GM|CM|Global Select|Global Market|Capital Market))?|Nasdaq(?:GS|GM|CM)?"
         r"|NYSE(?:\s+American|\s+Arca|\s+MKT)?|AMEX|Cboe(?:\s+BZX)?|BATS)")
EXCH_TICKER_RE = re.compile(_EXCH + r"\s*:\s*([A-Za-z][A-Za-z0-9.\-]{0,9})\b", re.IGNORECASE)
TAG_RE = re.compile(r"<[^>]+>")


def _unescape(s: str) -> str:
    # Business Wire double-escapes some entities ("&amp;apos;")
    return html.unescape(html.unescape(s or ""))


def _rfc822(raw: Optional[str]) -> Optional[datetime]:
    if not raw or not raw.strip():
        return None
    try:
        dt = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_rss(content: bytes) -> list[dict]:
    """RSS bytes → [{title, link, guid, description, published}]. Malformed items are
    skipped; an unparseable feed raises ValueError."""
    if not content:
        return []
    try:
        root = SafeET.fromstring(content[:MAX_FEED_BYTES])
    except Exception as e:                                        # noqa: BLE001
        raise ValueError(f"wire rss: unparseable ({type(e).__name__})") from e
    out: list[dict] = []
    for it in root.iter("item"):
        title = clean_line(_unescape(it.findtext("title") or ""), MAX_HEADLINE)
        if not title:
            continue
        link = (it.findtext("link") or "").strip()
        guid = (it.findtext("guid") or "").strip() or link or title
        desc = TAG_RE.sub(" ", _unescape(it.findtext("description") or ""))
        out.append({"title": title, "link": link if link.startswith("http") else None,
                    "guid": guid, "description": clean_line(desc, 4000),
                    "published": _rfc822(it.findtext("pubDate"))})
    return out


def exchange_tickers(text: str) -> list[str]:
    """Tickers named with an exchange tag ("NASDAQ: ALAB", "NYSE: KLAC")."""
    return list(dict.fromkeys(m.group(1).upper() for m in EXCH_TICKER_RE.finditer(text or "")))


def build_matcher(aliases: Mapping[str, Sequence[str]], symbols: frozenset[str]) -> MoversMap:
    exact = {t: CASE_SENSITIVE_ALIASES[t] for t in symbols if t in CASE_SENSITIVE_ALIASES}
    return MoversMap({t: list(v) for t, v in aliases.items() if t in symbols}, exact,
                     universe=symbols)


def match_release(entry: dict, watched: frozenset[str], matcher: Optional[MoversMap]
                  ) -> tuple[tuple[str, ...], str]:
    """→ (watched tickers, how): exchange tag first, else alias in the title (or the
    description's first ~400 chars, where releases name the company)."""
    text = f"{entry['title']} {entry['description']}"
    tagged = [t for t in exchange_tickers(text) if t in watched]
    if tagged:
        return tuple(tagged), "exchange"
    if exchange_tickers(text):
        return (), "other_company"           # tagged for someone else: no alias guessing
    if matcher is None:
        return (), "none"
    hits = matcher.match_text(entry["title"]) or matcher.match_text(entry["description"][:400])
    return tuple(sorted(t for t in hits if t in watched)), "alias" if hits else "none"


class WiresListener:
    name = "wire"

    def __init__(self, settings: Any = None, *, feeds: Sequence[Feed] = DEFAULT_FEEDS,
                 transport: Optional[httpx.AsyncBaseTransport] = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], datetime] = utcnow, poll_s: float = POLL_S,
                 seen_cap: int = 5000):
        self._settings = settings
        self.feeds = tuple(feeds)
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self.poll_s = poll_s
        self._client: Optional[httpx.AsyncClient] = None
        self._watched: frozenset[str] = frozenset()
        self._matcher: Optional[MoversMap] = None
        self._seen = SeenSet(seen_cap)
        self._primed: set[str] = set()                       # feed names primed
        self._cond: dict[str, dict[str, str]] = {}
        self._feed_state: dict[str, str] = {}
        self._health = Health()
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------- surface --

    def set_targets(self, targets: Targets) -> None:
        try:
            self._watched = frozenset(s.upper() for s in targets.symbols)
            self._matcher = build_matcher(targets.aliases or {}, self._watched)
        except Exception:                                         # noqa: BLE001
            pass

    def feed_names(self) -> tuple[str, ...]:
        """The wire feeds polled (the coverage labels)."""
        return tuple(f.name for f in self.feeds)

    def feed_states(self) -> dict[str, str]:
        """Feed name → its last poll: "ok" or the error ("HTTP 403", "ReadTimeout").
        A feed not polled yet is absent."""
        return dict(self._feed_state)

    def health(self) -> dict:
        return {**self._health.as_dict(), "feeds": dict(self._feed_state),
                "watched": len(self._watched)}

    async def run(self, emit: Emit) -> None:
        if self._lock.locked():
            return
        async with self._lock:
            try:
                await self._run(emit)
            finally:
                if self._client is not None:
                    try:
                        await self._client.aclose()
                    except Exception:                             # noqa: BLE001
                        pass
                    self._client = None

    # ------------------------------------------------------------ internals --

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport, timeout=20.0, follow_redirects=True,
                headers={"User-Agent": USER_AGENT,
                         "Accept": "application/rss+xml, application/xml"})
        return self._client

    async def poll_feed(self, feed: Feed, emit: Emit) -> int:
        r = await self._http().get(feed.url, headers=self._cond.get(feed.url, {}))
        if r.status_code == 304:
            self._feed_state[feed.name] = "ok"
            return 0
        if r.status_code >= 400:
            self._feed_state[feed.name] = f"HTTP {r.status_code}"
            raise httpx.HTTPStatusError(f"{feed.name} {r.status_code}", request=r.request,
                                        response=r)
        cond = {}
        if r.headers.get("etag"):
            cond["If-None-Match"] = r.headers["etag"]
        if r.headers.get("last-modified"):
            cond["If-Modified-Since"] = r.headers["last-modified"]
        if cond:
            self._cond[feed.url] = cond
        entries = parse_rss(r.content)
        self._feed_state[feed.name] = "ok"
        now = self._clock()
        primed = feed.name in self._primed
        n = 0
        for e in entries:
            key = "wire-" + hashlib.sha1(e["guid"].encode("utf-8")).hexdigest()[:16]
            if not self._seen.add(key):
                continue
            if not primed and (e["published"] is None or now - e["published"] > PRIME_FRESH):
                continue
            syms, how = match_release(e, self._watched, self._matcher)
            if not syms:
                continue
            item = RawItem(platform="wire", item_key=key, headline=e["title"],
                           heard_at=self._clock(), published_at=e["published"], url=e["link"],
                           author=feed.name, symbols=syms, text=e["title"],
                           meta={"feed": feed.name, "match": how})
            self._health.item(item.heard_at)
            n += 1
            try:
                await emit(item)
            except asyncio.CancelledError:
                raise
            except Exception as ex:                               # noqa: BLE001
                log.warning("wires: emit failed: %s", type(ex).__name__)
        self._primed.add(feed.name)
        return n

    async def poll_once(self, emit: Emit) -> int:
        """Every feed once; one bad feed never stops the others. Raises only if all fail."""
        n, failed = 0, 0
        for f in self.feeds:
            try:
                n += await self.poll_feed(f, emit)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                failed += 1
                self._health.error(f"{f.name}: {type(e).__name__}")
                self._feed_state.setdefault(f.name, type(e).__name__)
                if self._feed_state.get(f.name) == "ok":
                    self._feed_state[f.name] = type(e).__name__
        if self.feeds and failed == len(self.feeds):
            raise RuntimeError("every wire feed failed")
        return n

    async def _run(self, emit: Emit) -> None:
        errors = 0
        while True:
            wait = self.poll_s
            try:
                if self._watched:
                    await self.poll_once(emit)
                    bad = [k for k, v in self._feed_state.items() if v != "ok"]
                    self._health.set("up", "polling " + ", ".join(f.name for f in self.feeds)
                                     + (f" (failing: {', '.join(bad)})" if bad else ""))
                else:
                    self._health.set("off", "no watched tickers")
                errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                errors += 1
                wait = min(ERROR_BACKOFF_MAX_S, self.poll_s * 2 ** min(errors, 4))
                self._health.set("down", f"{type(e).__name__} — retry in {wait:.0f}s")
            await self._sleep(wait)
