"""Route a heard item to the watched ticker(s) it is about (spec §18.3).

* ``item.symbols`` (Benzinga's tags, an 8-K's issuer) ∩ watched symbols;
* X posts: the author's handle → the tickers its registry rows map to;
* wire / EDGAR / RSS / web items that carry no symbols → company-name / alias match
  on headline + text, whole words, case-insensitive — except aliases that are also
  common words (``movers_map.CASE_SENSITIVE_ALIASES``, e.g. "Meta"), which must match
  with their exact casing. Index / data-only symbols and ETFs (``NO_ALIAS_TICKERS``)
  are never routed by alias, only by an explicit symbol.

Matching reuses ``movers_map.MoversMap`` (same rules as the webhook intake). Pure,
synchronous, never raises.
"""
from __future__ import annotations

import logging
from typing import Iterable

from app.path_a.listen.models import DESK, RawItem, Targets
from app.path_a.listen.etfs import ETFS
from app.path_a.movers_map import CASE_SENSITIVE_ALIASES, NO_ALIAS_TICKERS as _NO_ALIAS, MoversMap

#: Index symbols and every ETF are routed only by an explicit symbol (or the desk),
#: never by a name match ("Technology Select Sector SPDR" in a headline is not news).
NO_ALIAS_TICKERS = _NO_ALIAS | ETFS

log = logging.getLogger("edgelane.path_a.listen.router")

ALIAS_PLATFORMS = frozenset({"wire", "edgar", "rss", "web", "ir"})


def _norm_handle(h: object) -> str:
    return str(h or "").strip().lstrip("@").lower()


class Router:
    def __init__(self, targets: Targets | None = None):
        self._t = Targets()
        self._map = MoversMap({}, {}, universe=())
        self._x: dict[str, frozenset[str]] = {}
        self._global: frozenset[str] = frozenset()
        self.set_targets(targets or Targets())

    def set_targets(self, targets: Targets) -> None:
        try:
            syms = frozenset(s.upper() for s in targets.symbols if s)
            loose: dict[str, list[str]] = {}
            exact: dict[str, list[str]] = {}
            for t, names in (targets.aliases or {}).items():
                t = t.upper()
                if t not in syms or t in NO_ALIAS_TICKERS:
                    continue
                cs = set(CASE_SENSITIVE_ALIASES.get(t, ()))
                for n in names or ():
                    (exact if n in cs else loose).setdefault(t, []).append(n)
            for t in syms:
                if t in CASE_SENSITIVE_ALIASES and t not in NO_ALIAS_TICKERS:
                    exact.setdefault(t, []).extend(CASE_SENSITIVE_ALIASES[t])
            self._map = MoversMap(loose, exact, universe=syms)
            self._x = {_norm_handle(h): frozenset(x.upper() for x in ts) & syms
                       for h, ts in (targets.x_handles or {}).items() if _norm_handle(h)}
            self._global = frozenset(_norm_handle(h) for h in (targets.global_handles or ())
                                     if _norm_handle(h))
            self._t = Targets(symbols=syms, x_handles=dict(self._x),
                              aliases=dict(targets.aliases or {}),
                              ciks=dict(targets.ciks or {}), global_handles=self._global)
        except Exception as e:                                    # noqa: BLE001
            log.warning("router targets rejected: %s", type(e).__name__)

    @property
    def targets(self) -> Targets:
        return self._t

    def route(self, item: RawItem) -> list[str]:
        """Sorted, unique watched tickers ``item`` is about ([] = none). An X post
        from a global account also routes to the market desk (``DESK`` = "*",
        which sorts first)."""
        try:
            syms = self._t.symbols
            hits: set[str] = {s.upper() for s in (item.symbols or ()) if s} & syms
            if item.platform == "x":
                author = _norm_handle(item.author)
                hits |= self._x.get(author, frozenset())
                if author in self._global and not (item.meta or {}).get("desk"):
                    hits.add(DESK)
            if not item.symbols and item.platform in ALIAS_PLATFORMS:
                hits |= self._map.match_text(f"{item.headline}\n{item.text}") & syms
            return sorted(hits)
        except Exception as e:                                    # noqa: BLE001
            log.warning("route failed: %s", type(e).__name__)
            return []


def watched(items: Iterable[RawItem], router: Router) -> list[tuple[RawItem, list[str]]]:
    """Convenience: (item, tickers) for every item that routes somewhere."""
    out = []
    for it in items:
        ts = router.route(it)
        if ts:
            out.append((it, ts))
    return out
