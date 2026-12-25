"""SEC EDGAR current filings — 8-K (and 6-K for foreign issuers) as they land (§18.2).

Company announcements often appear first as an 8-K. We poll EDGAR's "latest
filings" Atom feed (100 newest) for 8-K every minute and 6-K every third poll,
map the filer's CIK to tickers (``company_tickers.json``, refreshed daily; plus
any ``Targets.ciks``) and emit filings of watched tickers only.

SEC fair access: a declared ``User-Agent`` with a contact (the same
``build_user_agent`` / ``resolve_contact_email`` the v1 EdgarClient uses — the
contact is never logged) and far below 10 req/s (~1–2 req/min). A 403 (the UA
was refused) or 429 backs off 10 minutes. Conditional GET headers are sent
when the server ever offers an ETag / Last-Modified.

First poll after start primes the seen-set: filings older than 15 minutes are
remembered, not emitted.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time as _time
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional

import httpx
from defusedxml import ElementTree as SafeET

from app.path_a.listen.listeners.base import (Emit, Health, SeenSet, clean_line, parse_iso,
                                              utcnow)
from app.path_a.listen.models import MAX_HEADLINE, RawItem, Targets
from app.simmer_catalysts import (build_user_agent, pad_cik, parse_company_tickers,
                                  resolve_contact_email)

log = logging.getLogger("edgelane.path_a.listen.edgar")

ATOM = "{http://www.w3.org/2005/Atom}"
FEED_URL = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type={form}"
            "&company=&dateb=&owner=include&start=0&count=100&output=atom")
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
POLL_S = 60.0
SIXK_EVERY = 3                   # 6-K every third poll
TICKER_MAP_TTL_S = 24 * 3600.0
BLOCKED_BACKOFF_S = 600.0        # 403 / 429
ERROR_BACKOFF_MAX_S = 600.0
PRIME_FRESH = timedelta(minutes=15)
MAX_FEED_BYTES = 5 * 1024 * 1024

TITLE_RE = re.compile(r"^\s*(?P<form>[\w\-/]+)\s+-\s+(?P<company>.+?)\s+\((?P<cik>\d{1,10})\)\s*"
                      r"\((?P<role>[^)]*)\)\s*$")
ACC_RE = re.compile(r"accession-number=(\d{10}-\d{2}-\d{6})")
ITEM_RE = re.compile(r"Item\s+(\d{1,2}\.\d{2}):\s*([^\n<]+)")


class Blocked(Exception):
    pass


def parse_feed(content: bytes) -> list[dict]:
    """Atom bytes → [{form, company, cik, role, accession, url, updated, items}].
    Malformed entries are skipped; an unparseable feed raises ValueError."""
    if not content:
        return []
    try:
        root = SafeET.fromstring(content[:MAX_FEED_BYTES])
    except Exception as e:                                        # noqa: BLE001
        raise ValueError(f"edgar atom: unparseable ({type(e).__name__})") from e
    out: list[dict] = []
    for e in root.iter(f"{ATOM}entry"):
        title = (e.findtext(f"{ATOM}title") or "").strip()
        m = TITLE_RE.match(title)
        if not m:
            continue
        acc = ACC_RE.search(e.findtext(f"{ATOM}id") or "")
        summary = html.unescape(e.findtext(f"{ATOM}summary") or "")
        if not acc:
            acc = re.search(r"AccNo:\s*</b>\s*(\d{10}-\d{2}-\d{6})", summary) or \
                re.search(r"(\d{10}-\d{2}-\d{6})", summary)
        if not acc:
            continue
        link = e.find(f"{ATOM}link")
        url = link.get("href") if link is not None else None
        items = [(n, clean_line(d, 140)) for n, d in ITEM_RE.findall(summary)]
        out.append({"form": m.group("form").upper(), "company": clean_line(m.group("company"), 120),
                    "cik": pad_cik(m.group("cik")), "role": m.group("role").strip().lower(),
                    "accession": acc.group(1), "url": url if url and url.startswith("http") else None,
                    "updated": parse_iso(e.findtext(f"{ATOM}updated")), "items": items})
    return out


def headline_for(f: dict) -> str:
    descs = [d for n, d in f.get("items") or [] if n != "9.01"] or \
            [d for _, d in f.get("items") or []]
    tail = "; ".join(descs) if descs else "filing"
    return clean_line(f"{f['form']} {f['company']}: {tail}", MAX_HEADLINE)


class EdgarListener:
    name = "edgar"

    def __init__(self, settings: Any = None, *,
                 transport: Optional[httpx.AsyncBaseTransport] = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], datetime] = utcnow,
                 monotonic: Callable[[], float] = _time.monotonic,
                 poll_s: float = POLL_S, seen_cap: int = 5000):
        self._settings = settings
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._mono = monotonic
        self.poll_s = poll_s
        self._client: Optional[httpx.AsyncClient] = None
        self._watched: frozenset[str] = frozenset()
        self._target_ciks: dict[str, set[str]] = {}            # cik10 → tickers from Targets
        self._cik_map: dict[str, list[str]] = {}               # cik10 → tickers (SEC file)
        self._cik_map_at: Optional[float] = None
        self._seen = SeenSet(seen_cap)
        self._primed = False
        self._polls = 0
        self._cond: dict[str, dict[str, str]] = {}             # url → conditional headers
        self._health = Health()
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------- surface --

    def set_targets(self, targets: Targets) -> None:
        try:
            self._watched = frozenset(s.upper() for s in targets.symbols)
            m: dict[str, set[str]] = {}
            for t, cik in (targets.ciks or {}).items():
                c = pad_cik(cik)
                if c:
                    m.setdefault(c, set()).add(t.upper())
            self._target_ciks = m
        except Exception:                                         # noqa: BLE001
            pass

    def covers(self, ticker: str) -> Optional[bool]:
        """Is a SEC company number known for this ticker (the coverage labels)?
        None while SEC's ticker list has not been read yet."""
        t = str(ticker or "").upper()
        if any(t in ts for ts in self._target_ciks.values()):
            return True
        if not self._cik_map:
            return None
        return any(t in (n.upper() for n in ts) for ts in self._cik_map.values())

    def health(self) -> dict:
        return {**self._health.as_dict(), "watched": len(self._watched),
                "cik_map": len(self._cik_map)}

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
            ua = build_user_agent(resolve_contact_email(self._settings))
            self._client = httpx.AsyncClient(
                transport=self._transport, timeout=20.0,
                headers={"User-Agent": ua, "Accept-Encoding": "gzip, deflate"})
        return self._client

    async def _get(self, url: str) -> Optional[httpx.Response]:
        """GET with conditional headers; None on 304."""
        r = await self._http().get(url, headers=self._cond.get(url, {}))
        if r.status_code == 304:
            return None
        if r.status_code in (403, 429):
            raise Blocked(f"SEC returned {r.status_code}")
        r.raise_for_status()
        cond = {}
        if r.headers.get("etag"):
            cond["If-None-Match"] = r.headers["etag"]
        if r.headers.get("last-modified"):
            cond["If-Modified-Since"] = r.headers["last-modified"]
        if cond:
            self._cond[url] = cond
        return r

    async def _refresh_ciks(self) -> None:
        now = self._mono()
        if self._cik_map_at is not None and now - self._cik_map_at < TICKER_MAP_TTL_S:
            return
        r = await self._http().get(TICKERS_URL)
        if r.status_code in (403, 429):
            raise Blocked(f"SEC returned {r.status_code}")
        r.raise_for_status()
        try:
            mapping = parse_company_tickers(r.json())
        except ValueError:
            mapping = {}
        if mapping:
            self._cik_map = mapping
            self._cik_map_at = now

    def tickers_for(self, cik: str) -> tuple[str, ...]:
        names = list(self._cik_map.get(cik, [])) + sorted(self._target_ciks.get(cik, set()))
        return tuple(t for t in dict.fromkeys(n.upper() for n in names) if t in self._watched)

    async def poll_once(self, emit: Emit) -> int:
        """One poll (8-K, plus 6-K every third). Returns items emitted."""
        await self._refresh_ciks()
        forms = ["8-K"] + (["6-K"] if self._polls % SIXK_EVERY == 0 else [])
        self._polls += 1
        n = 0
        now = self._clock()
        for form in forms:
            r = await self._get(FEED_URL.format(form=form))
            if r is None:
                continue
            for f in parse_feed(r.content):
                key = f"edgar-{f['accession']}"
                if key in self._seen:
                    continue
                self._seen.add(key)
                if not self._primed and (f["updated"] is None or now - f["updated"] > PRIME_FRESH):
                    continue
                syms = self.tickers_for(f["cik"])
                if not syms:
                    continue
                item = RawItem(platform="edgar", item_key=key, headline=headline_for(f),
                               heard_at=self._clock(), published_at=f["updated"], url=f["url"],
                               author=f["form"], symbols=syms, text=headline_for(f),
                               meta={"cik": f["cik"], "company": f["company"],
                                     "items": [i for i, _ in f["items"]], "role": f["role"]})
                self._health.item(item.heard_at)
                n += 1
                try:
                    await emit(item)
                except asyncio.CancelledError:
                    raise
                except Exception as e:                            # noqa: BLE001
                    log.warning("edgar: emit failed: %s", type(e).__name__)
        self._primed = True
        return n

    async def _run(self, emit: Emit) -> None:
        errors = 0
        while True:
            wait = self.poll_s
            try:
                if self._watched:
                    await self.poll_once(emit)
                    self._health.set("up", f"polling 8-K/6-K for {len(self._watched)} tickers")
                else:
                    self._health.set("off", "no watched tickers")
                errors = 0
            except asyncio.CancelledError:
                raise
            except Blocked as e:
                self._health.error(str(e))
                self._health.set("down", f"{e} — backing off 10 min")
                wait = BLOCKED_BACKOFF_S
            except Exception as e:                                # noqa: BLE001
                errors += 1
                self._health.error(type(e).__name__)
                wait = min(ERROR_BACKOFF_MAX_S, self.poll_s * 2 ** min(errors, 4))
                self._health.set("down", f"{type(e).__name__} — retry in {wait:.0f}s")
            await self._sleep(wait)
