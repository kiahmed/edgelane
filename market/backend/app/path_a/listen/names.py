"""Company names for every listened ticker, from Tradier quotes (spec §18.3).

The movers map's built-in aliases cover only a dozen mega caps, but the listeners
need a company name for every ticker. The analyst prompts use it, the router uses
it to match press-release text, and the X check uses it to confirm that a "CEO" or
"company" account belongs to the company. Tradier's quote ``description``
("Rocket Lab Corp", "Astera Labs, Inc. Common Stock") supplies it: one batched
quote per new ticker, refreshed daily. Never raises.
"""
from __future__ import annotations

import logging
import re
import time as _time
from typing import Any, Awaitable, Callable, Iterable, Optional

log = logging.getLogger("edgelane.path_a.listen.names")

REFRESH_S = 24 * 3600.0
RETRY_S = 15 * 60.0
CHUNK = 50

_SUFFIX = re.compile(
    r"(?:[\s,]+(?:inc\.?|incorporated|corp\.?|corporation|co\.?|company|holdings?|"
    r"group|ltd\.?|limited|plc|n\.?v\.?|s\.?a\.?|ag|se|lp|l\.?p\.?|llc|"
    r"class\s+[a-c]|cl\s+[a-c]|common\s+stock|capital\s+stock|ordinary\s+shares?|shares?|"
    r"american\s+depositary\s+shares?|ads|adr|new|the))+\s*$",
    re.IGNORECASE)


def distinctive(word: str) -> bool:
    """A one-word name that can't be an everyday word: an internal capital
    ("CoreWeave"), a digit ("3M"), or all caps of 3+ letters ("KLA", "AMD").
    "Strategy", "Target", "Visa" and "Gap" are not, so they never match loosely."""
    w = str(word or "").strip()
    if not w or " " in w:
        return False
    if any(c.isdigit() for c in w):
        return True
    letters = [c for c in w if c.isalpha()]
    if len(letters) >= 3 and all(c.isupper() for c in letters):
        return True
    return any(c.isupper() for c in w[1:])


_DASH_TAIL = re.compile(r"\s+[-–—]\s+.*\b(?:class|stock|shares?|units?|warrants?|adr|ads)\b.*$",
                        re.IGNORECASE)


def clean_description(desc: Any) -> str:
    """Whitespace-collapsed, with a share-class tail after a dash removed:
    'Alphabet Inc. - Class C Capital Stock' → 'Alphabet Inc.'."""
    if not isinstance(desc, str):
        return ""
    return _DASH_TAIL.sub("", " ".join(desc.split())[:120]).strip()


def short_name(desc: Any) -> str:
    """'Astera Labs, Inc. Common Stock' → 'Astera Labs' (display; '' for junk)."""
    if not isinstance(desc, str):
        return ""
    short = clean_description(desc)
    for _ in range(4):                          # peel repeated suffixes
        nxt = _SUFFIX.sub("", short).strip(" ,.-")
        if nxt == short:
            break
        short = nxt
    return short


def aliases_from_description(desc: Any) -> tuple[str, ...]:
    """Matching aliases: 'Astera Labs, Inc. Common Stock' → ('Astera Labs', full).

    The peeled short name is a loose alias only when it is multi-word ("Rocket
    Lab") or ``distinctive`` ("CoreWeave"). A one-word everyday name ("Strategy
    Inc" → "Strategy") keeps only its full form, so "…new growth strategy" never
    routes to MSTR (reviewer, batch 3)."""
    if not isinstance(desc, str):
        return ()
    full = clean_description(desc)
    if not full:
        return ()
    short = short_name(full)
    out = [full]
    # An all-caps description ("STRATEGY INC") hides which words are names, so
    # only its full form is used (reviewer, batch 3 LOW).
    if full.isupper():
        return (full,) if len(full) >= 3 else ()
    if len(short) >= 3 and (" " in short or distinctive(short)):
        out.insert(0, short)
    return tuple(dict.fromkeys(a for a in out if len(a) >= 3))


Fetch = Callable[[list[str]], Awaitable[Optional[dict]]]


class CompanyNames:
    """ticker → aliases from Tradier quote descriptions, cached per ticker."""

    def __init__(self, fetch: Optional[Fetch],
                 monotonic: Callable[[], float] = _time.monotonic):
        self._fetch = fetch
        self._mono = monotonic
        self._names: dict[str, tuple[str, ...]] = {}
        self._display: dict[str, str] = {}
        self._at: dict[str, float] = {}

    def aliases(self, ticker: str) -> tuple[str, ...]:
        return self._names.get(str(ticker or "").upper(), ())

    def display(self, ticker: str) -> str:
        """The short company name for prompts and the page ('' if unknown)."""
        return self._display.get(str(ticker or "").upper(), "")

    async def refresh(self, tickers: Iterable[str]) -> int:
        """Fetch names for tickers never seen or older than a day. → count updated."""
        if self._fetch is None:
            return 0
        now = self._mono()
        due = []
        for t in sorted({str(x).upper() for x in tickers if x and x != "*"}):
            at = self._at.get(t)
            ttl = REFRESH_S if self._names.get(t) else RETRY_S
            if at is None or now - at >= ttl:
                due.append(t)
        n = 0
        for i in range(0, len(due), CHUNK):
            chunk = due[i:i + CHUNK]
            try:
                got = await self._fetch(chunk) or {}
            except Exception as e:                                # noqa: BLE001
                log.warning("path_a.listen: company names fetch failed: %s", type(e).__name__)
                got = {}
            for t in chunk:
                self._at[t] = now
                desc = (got.get(t) or {}).get("description")
                a = aliases_from_description(desc)
                if a:
                    self._names[t] = a
                    self._display[t] = short_name(desc) or a[0]
                    n += 1
        return n


class MoversWithNames:
    """The movers map with Tradier company names added to ``aliases_for``. Other
    attributes are passed through to the wrapped map."""

    def __init__(self, movers: Any, names: CompanyNames):
        self._m = movers
        self._names = names

    def aliases_for(self, ticker: str) -> list[str]:
        out: list[str] = []
        if self._m is not None:
            try:
                out += list(self._m.aliases_for(ticker) or ())
            except Exception:                                     # noqa: BLE001
                pass
        out += list(self._names.aliases(ticker))
        return list(dict.fromkeys(out))

    def display_name(self, ticker: str) -> str:
        """Movers' first alias if it has one, else the Tradier short name."""
        if self._m is not None:
            try:
                a = list(self._m.aliases_for(ticker) or ())
            except Exception:                                     # noqa: BLE001
                a = []
            if a:
                return str(a[0])
        return self._names.display(ticker)

    def __getattr__(self, name: str) -> Any:
        if self._m is None:
            raise AttributeError(name)
        return getattr(self._m, name)


def tradier_fetch(client: Any) -> Optional[Fetch]:
    """A ``Fetch`` over TradierClient.stock_quotes (dict symbol → quote)."""
    if client is None or not hasattr(client, "stock_quotes"):
        return None

    async def fetch(symbols: list[str]) -> Optional[dict]:
        return await client.stock_quotes(symbols)
    return fetch
