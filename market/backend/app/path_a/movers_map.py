"""Path A movers map — P1 minimal (spec §6, §9 "Matching").

P1 needs one thing from the map: **matching**. A webhook headline that names a
company ("Tesla recalls…") but carries no ticker must still reach TSLA. So for now
the map is a per-ticker list of company names / aliases:

1. a small built-in alias table (``BUILTIN_ALIASES``) for the Simmer universe;
2. merged with ``simmer_tickers_setup`` rows (read-only) — the table has no name
   column today, so a row adds a ticker to the universe and, if it ever carries
   ``name`` / ``company`` / ``aliases``, those names too;
3. optional user edits (``add_aliases``), which win over the built-ins.

The LLM-built map of people / regulators / policy themes / peers (§6) comes in P2;
it will extend this same object. Pure module: no I/O except the injected reader
in ``load_movers_map``; no Path B imports (C1).
"""
from __future__ import annotations

import logging
import re
from typing import Awaitable, Callable, Iterable, Mapping, Optional

log = logging.getLogger("edgelane.path_a.movers_map")

TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")

#: Built-in company names / aliases (matched case-insensitively on word boundaries).
#: Deliberately short: names that almost always mean the company in a headline.
BUILTIN_ALIASES: dict[str, tuple[str, ...]] = {
    "AAPL": ("Apple", "Apple Inc", "iPhone"),
    "AMD": ("Advanced Micro Devices", "AMD"),
    "AMZN": ("Amazon", "Amazon.com", "AWS", "Amazon Web Services"),
    "AVGO": ("Broadcom",),
    "GOOGL": ("Alphabet", "Google", "YouTube", "Waymo"),
    "META": ("Meta Platforms", "Facebook", "Instagram", "WhatsApp"),
    "MSFT": ("Microsoft", "Azure"),
    "MU": ("Micron", "Micron Technology"),
    "NFLX": ("Netflix",),
    "NVDA": ("Nvidia",),
    "PLTR": ("Palantir",),
    "SMCI": ("Super Micro", "Supermicro", "Super Micro Computer"),
    "TSLA": ("Tesla",),
}

#: Aliases that are also common words: matched only with this exact casing.
CASE_SENSITIVE_ALIASES: dict[str, tuple[str, ...]] = {
    "META": ("Meta", "META"),
}

#: Index / data-only symbols never matched by company text (explicit tickers only).
NO_ALIAS_TICKERS = frozenset({"SPY", "QQQ", "VIX", "VIX3M", "SPX", "NDX", "RUT", "DJX", "IWM",
                              "DIA"})

MAX_ALIAS_LEN = 80


def _norm(text: str) -> str:
    """Lower-case, every non-alphanumeric run → one space, padded for word matching."""
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower()).strip() + " "


def _clean_alias(a: object) -> Optional[str]:
    s = re.sub(r"\s+", " ", str(a or "")).strip()
    if not s or len(s) > MAX_ALIAS_LEN or not re.search(r"[A-Za-z0-9]", s):
        return None
    return s


class MoversMap:
    """Per-ticker company names / aliases, plus the ticker universe."""

    def __init__(self, aliases: Optional[Mapping[str, Iterable[str]]] = None,
                 case_sensitive: Optional[Mapping[str, Iterable[str]]] = None,
                 universe: Optional[Iterable[str]] = None):
        self._aliases: dict[str, list[str]] = {}
        self._exact: dict[str, list[str]] = {}
        for t, names in (aliases or {}).items():
            self.add_aliases(t, names)
        for t, names in (case_sensitive or {}).items():
            t = t.upper()
            for n in names:
                n = _clean_alias(n)
                if n and n not in self._exact.setdefault(t, []):
                    self._exact[t].append(n)
        if universe is None:
            universe = set(self._aliases) | set(self._exact)
        self._universe = frozenset(t.upper() for t in universe if TICKER_RE.match(t.upper()))
        self._compile()

    # ------------------------------------------------------------------ build --

    @classmethod
    def builtin(cls) -> "MoversMap":
        return cls(BUILTIN_ALIASES, CASE_SENSITIVE_ALIASES)

    @classmethod
    def from_setup_rows(cls, rows: Optional[Iterable[Mapping]]) -> "MoversMap":
        """Universe = enabled, unblocked, tradable (non data-only) setup rows; names =
        the built-ins for those tickers + any name/company/aliases the row carries.
        ``rows`` None (unknown) → the built-in map."""
        if rows is None:
            return cls.builtin()
        universe: list[str] = []
        extra: dict[str, list[str]] = {}
        for r in rows:
            t = str(r.get("ticker") or "").upper()
            if not TICKER_RE.match(t):
                continue
            if r.get("enabled") is False or r.get("blocked") is True or r.get("index_data") is True:
                continue
            universe.append(t)
            names: list[str] = []
            for k in ("name", "company", "company_name"):
                if r.get(k):
                    names.append(str(r[k]))
            al = r.get("aliases")
            if isinstance(al, (list, tuple)):
                names += [str(a) for a in al]
            if names:
                extra[t] = names
        aliases = {t: list(BUILTIN_ALIASES.get(t, ())) + extra.get(t, []) for t in universe}
        exact = {t: CASE_SENSITIVE_ALIASES[t] for t in universe if t in CASE_SENSITIVE_ALIASES}
        return cls(aliases, exact, universe=universe)

    def add_aliases(self, ticker: str, names: Iterable[str]) -> None:
        """User / setup edits. Names already present are ignored."""
        t = str(ticker).upper()
        if not TICKER_RE.match(t):
            return
        lst = self._aliases.setdefault(t, [])
        for n in names:
            n = _clean_alias(n)
            if n and n.lower() not in {x.lower() for x in lst}:
                lst.append(n)
        if hasattr(self, "_universe"):
            self._universe = self._universe | {t}
            self._compile()

    def _compile(self) -> None:
        self._norm_index: list[tuple[str, str]] = []      # (normalised alias, ticker)
        for t, names in self._aliases.items():
            if t in NO_ALIAS_TICKERS or t not in self._universe:
                continue
            for n in names:
                na = _norm(n)
                if na.strip():
                    self._norm_index.append((na, t))
        self._exact_pats: list[tuple[re.Pattern, str]] = []
        for t, names in self._exact.items():
            if t in NO_ALIAS_TICKERS or t not in self._universe:
                continue
            for n in names:
                self._exact_pats.append(
                    (re.compile(r"(?<![A-Za-z0-9])" + re.escape(n) + r"(?![A-Za-z0-9])"), t))

    # ----------------------------------------------------------------- lookup --

    @property
    def tickers(self) -> frozenset[str]:
        return self._universe

    def knows(self, ticker: str) -> bool:
        return str(ticker).upper() in self._universe

    def aliases_for(self, ticker: str) -> list[str]:
        t = str(ticker).upper()
        return list(self._aliases.get(t, [])) + list(self._exact.get(t, []))

    def match_text(self, text: str) -> set[str]:
        """Tickers whose company name / alias appears in ``text`` (whole words)."""
        if not text:
            return set()
        norm = _norm(text)
        hits = {t for na, t in self._norm_index if na in norm}
        hits |= {t for pat, t in self._exact_pats if pat.search(text)}
        return hits

    def lookup_company(self, name: str) -> set[str]:
        """A company name (e.g. a webhook's ``companies[]`` entry) → tickers."""
        return self.match_text(name)


async def load_movers_map(read_setup: Callable[[], Awaitable[Optional[list[dict]]]]
                          ) -> MoversMap:
    """Build the map from ``simmer_tickers_setup`` (read-only; inject
    ``supabase_admin.get_simmer_tickers_setup``). Any failure → the built-in map."""
    try:
        rows = await read_setup()
    except Exception as exc:                          # never raise out of a load
        log.warning("[path_a] movers map setup read failed: %s", type(exc).__name__)
        rows = None
    return MoversMap.from_setup_rows(rows)
