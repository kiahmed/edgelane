"""Dated headlines for the golden set's ``knowable`` lists (spec §7.3, §7.4).

Uses v1's own fetchers (``app.simmer_news`` — Path A's, C1-allowed): Alpaca news
(``start``/``end`` to the second, history for years) and Finnhub company-news
(date-granular, epoch ``datetime``). Headlines only — bodies never transit
(``simmer_news`` drops them at the parse boundary).

Everything that turns a headline into a :class:`NewsItem` is deterministic code here —
keyword taxonomy, keyword direction, relevance, novelty, publisher credibility. These
are *lab labels* for the replay, not the production classifier (that is the LLM's job,
spec §5C, C5). A feed timestamp counts as **verified** (``Source.verified=True``): it is
the feed's own publish time, not a time an LLM claimed.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional, Sequence

from app.path_a.contracts import Direction, EventType, NewsItem, Source
from app.path_a.lab.golden import ET

#: Keyword taxonomy, checked in this order (first hit wins). Lower-case regexes.
_TYPE_RULES: list[tuple[EventType, str]] = [
    (EventType.MNA, r"\b(acquir\w*|acquisition|merger|merge|buyout|takeover|deal to buy|agrees to buy|"
                    r"tender offer|go[- ]private)\b"),
    (EventType.OFFERING, r"\b(offering|priced? .*shares|dilut\w*|convertible notes?|"
                         r"secondary|at-the-market|share sale)\b"),
    (EventType.EARNINGS, r"\b(earnings|quarterly results|q[1-4] results|results|eps|revenue beat|"
                         r"beats?|miss(es|ed)?|tops estimates|reports? (fiscal|q[1-4]))\b"),
    (EventType.GUIDANCE, r"\b(guidance|outlook|forecast|raises (its )?(full[- ]year|fy)|"
                         r"cuts (its )?(full[- ]year|fy)|sees (fy|q[1-4]))\b"),
    (EventType.ANALYST, r"\b(upgrade[sd]?|downgrade[sd]?|price target|initiat\w* (coverage|at)|"
                        r"overweight|underweight|outperform|underperform|"
                        r"buy rating|sell rating|neutral rating|reiterat\w*)\b"),
    (EventType.REGULATORY, r"\b(fda|approval|approves?|approved|clearance|antitrust|"
                           r"regulator\w*|ftc|doj|sec (probe|charges)|export (curbs|controls|ban)|"
                           r"tariff\w*|license)\b"),
    (EventType.LEGAL, r"\b(lawsuit|sues?|sued|probe|investigation|settle\w*|class action|"
                      r"verdict|court|subpoena|fine[sd]?)\b"),
    (EventType.BUYBACK, r"\b(buyback|repurchase)\b"),
    (EventType.INDEX, r"\b(s&p 500|nasdaq[- ]100|index) (inclusion|addition|to join|join\w*|"
                      r"add\w*|remov\w*)\b|\bto join the s&p\b"),
    (EventType.EXEC_CHANGE, r"\b(ceo|cfo|chief executive|chairman|president) "
                            r"(steps? down|resign\w*|depart\w*|named|appoint\w*|to step down|"
                            r"retire\w*)\b|\b(appoints|names) .* (ceo|cfo)\b"),
    (EventType.CONTRACT, r"\b(contract|partnership|partner\w*|agreement|collaborat\w*|"
                         r"supply deal|order from|awarded|wins? .* deal)\b"),
    (EventType.PRODUCT, r"\b(launch\w*|unveil\w*|recall\w*|new (chip|model|product)|"
                        r"releases?|introduc\w*)\b"),
    (EventType.KEY_PERSON, r"\b(musk|huang|zuckerberg|altman|cook|nadella|pichai|bezos|"
                           r"trump|powell)\b"),
    (EventType.MACRO, r"\b(fed|fomc|cpi|inflation|jobs report|payrolls|rates?|yields?|"
                      r"treasur\w*|gdp|recession|stimulus|shutdown)\b"),
]
_TYPE_RES = [(t, re.compile(p, re.I)) for t, p in _TYPE_RULES]

_UP = re.compile(r"\b(beat\w*|tops?|surg\w*|soar\w*|jump\w*|rall\w*|rais\w*|upgrade\w*|"
                 r"record|strong|approv\w*|win\w*|gain\w*|climb\w*|rise[sn]?|rose|higher|"
                 r"boost\w*|bullish|outperform|buyback)\b", re.I)
_DOWN = re.compile(r"\b(miss\w*|plung\w*|sink\w*|sank|tumbl\w*|slump\w*|fall\w*|fell|drop\w*|"
                   r"cut\w*|downgrade\w*|weak\w*|warn\w*|probe|lawsuit|recall\w*|lower\w*|"
                   r"slid\w*|slide|bearish|underperform|halt\w*|delay\w*|reject\w*)\b", re.I)

#: Publisher → credibility (0…1). Unknown publishers get ``DEFAULT_CREDIBILITY``.
CREDIBILITY = {
    "reuters": 0.9, "bloomberg": 0.9, "wsj": 0.9, "dow jones": 0.9, "cnbc": 0.8,
    "benzinga": 0.75, "businesswire": 0.85, "business wire": 0.85, "globenewswire": 0.85,
    "prnewswire": 0.85, "pr newswire": 0.85, "marketwatch": 0.75, "barrons": 0.8,
    "seekingalpha": 0.5, "yahoo": 0.6, "motley fool": 0.4, "zacks": 0.4,
}
DEFAULT_CREDIBILITY = 0.5
NOVELTY_JACCARD = 0.5                  # ≥ this similar to an earlier headline = repeat


def classify_headline(text: str) -> EventType:
    """First matching keyword rule, else ``OTHER``."""
    for t, rx in _TYPE_RES:
        if rx.search(text or ""):
            return t
    return EventType.OTHER


def headline_direction(text: str) -> Direction:
    """Keyword direction: up words minus down words; ties → ``none``."""
    u = len(_UP.findall(text or ""))
    d = len(_DOWN.findall(text or ""))
    return "up" if u > d else "down" if d > u else "none"


def credibility_of(publisher: str) -> float:
    p = (publisher or "").lower()
    for k, v in CREDIBILITY.items():
        if k in p:
            return v
    return DEFAULT_CREDIBILITY


RELEVANCE_NAMED = 1.0
RELEVANCE_TAGGED = 0.3
RELEVANCE_ROUNDUP = 0.1


def relevance_of(ticker: str, headline: str, symbols: Sequence[str],
                 aliases: Sequence[str] = ()) -> float:
    """``RELEVANCE_NAMED`` (1.0) when the ticker (``$NVDA`` / ``NVDA``, case-sensitive) or
    a company alias ("Nvidia", any case) is in the headline; ``RELEVANCE_TAGGED`` (0.3) a
    story the feed tags with the symbol (≤ 3 symbols) that doesn't name it — usually
    sector colour; ``RELEVANCE_ROUNDUP`` (0.1) a wide round-up."""
    h = headline or ""
    names = [ticker.upper(), *[a for a in aliases if a and len(a) >= 3]]
    if any(re.search(rf"(?<![A-Za-z]){re.escape(n)}(?![A-Za-z])", h,
                     re.I if n != ticker.upper() else 0) for n in names):
        return RELEVANCE_NAMED
    return RELEVANCE_TAGGED if len(symbols) <= 3 else RELEVANCE_ROUNDUP


def company_aliases(description: str) -> list[str]:
    """Tradier quote ``description`` ("NVIDIA Corp", "Micron Technology Inc") → aliases
    for headline matching: the first word, and the first two words when the first is
    short or a generic word ("Advanced Micro", "Western Digital")."""
    words = re.findall(r"[A-Za-z][A-Za-z0-9&.\-]*", description or "")
    stop = {"inc", "corp", "corporation", "co", "ltd", "plc", "holdings", "group", "class",
            "the", "company", "technologies", "technology", "ord", "shs", "sa", "nv", "ag"}
    words = [w for w in words if w.lower().strip(".") not in stop]
    if not words:
        return []
    generic = {"advanced", "applied", "united", "general", "american", "first", "global",
               "international", "national", "micro", "digital", "data", "super", "western"}
    two = f"{words[0]} {words[1]}" if len(words) > 1 else None
    if two and (len(words[0]) <= 3 or words[0].lower() in generic):
        return [two]
    return [words[0]]


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    """``simmer_news`` returns naive UTC → aware ET."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ET)


def articles_to_items(ticker: str, articles: Iterable[dict],
                      aliases: Sequence[str] = ()) -> list[NewsItem]:
    """``simmer_news`` article dicts → dated :class:`NewsItem` (oldest first), with
    deterministic novelty (a near-repeat of an earlier headline gets 0.2). Deduped by
    normalised headline. Undated articles are dropped (C6)."""
    from app.simmer_news import jaccard, normalize_headline, shingles
    rows = []
    for a in articles:
        ts = _aware(a.get("published_at"))
        h = str(a.get("headline") or "").strip()
        if ts is None or not h:
            continue
        rows.append((ts, h, a))
    rows.sort(key=lambda r: (r[0], r[1]))
    seen: list[frozenset] = []
    seen_norm: set[str] = set()
    out: list[NewsItem] = []
    for ts, h, a in rows:
        norm = normalize_headline(h)
        if norm in seen_norm:
            continue
        seen_norm.add(norm)
        sh = shingles(norm)
        repeat = any(jaccard(sh, s) >= NOVELTY_JACCARD for s in seen)
        seen.append(sh)
        pub = str(a.get("source") or "")
        out.append(NewsItem(
            ticker=ticker.upper(), event_type=classify_headline(h), headline=h[:300],
            published_at=ts, direction=headline_direction(h),
            relevance=relevance_of(ticker, h, a.get("symbols") or [], aliases),
            novelty=0.2 if repeat else 1.0, credibility=credibility_of(pub),
            sources=[Source(url=str(a.get("url") or ""), publisher=pub, published_at=ts,
                            quote=h[:200], verified=True)],
            origin="golden"))
    return out


class HeadlineFetcher:
    """Alpaca first (second-precision windows), Finnhub merged in when Alpaca is thin."""

    def __init__(self, settings=None):
        from app import simmer_news as sn
        if settings is None:
            from app.config import load_settings
            settings = load_settings()
        cfg = sn._news_settings(settings)
        self.alpaca = (sn.AlpacaNewsClient(cfg["alpaca_key_id"], cfg["alpaca_secret_key"])
                       if cfg["alpaca_key_id"] and cfg["alpaca_secret_key"] else None)
        self.finnhub = (sn.FinnhubNewsClient(cfg["finnhub_api_key"])
                        if cfg["finnhub_api_key"] else None)
        self.requests = 0

    async def fetch(self, ticker: str, start: datetime, end: datetime) -> list[dict]:
        """Raw article dicts for ``ticker`` published in ``[start, end)``."""
        out: list[dict] = []
        s_utc = start.astimezone(timezone.utc).replace(tzinfo=None)
        e_utc = end.astimezone(timezone.utc).replace(tzinfo=None)
        if self.alpaca is not None:
            try:
                self.requests += 1
                out.extend(await self.alpaca.fetch_news([ticker], start=s_utc, end=e_utc,
                                                        max_pages=2))
            except Exception:                 # best-effort; Finnhub may still answer
                pass
        if len(out) < 3 and self.finnhub is not None:
            self.requests += 1
            fh = await self.finnhub.fetch_news([ticker], start=s_utc - timedelta(days=1),
                                               end=e_utc)
            out.extend(a for a in fh if a.get("published_at") is not None
                       and s_utc <= a["published_at"] < e_utc)
        return out

    async def close(self) -> None:
        for c in (self.alpaca, self.finnhub):
            if c is not None:
                await c.close()
