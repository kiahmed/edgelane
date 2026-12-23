"""ETFs and index symbols for the listeners (owner, 2026-12-22).

- ``INDEX_SYMBOLS`` (cash indexes / volatility indexes) are never listened to.
- ``ETFS`` may get an *on-demand* analyst from the market desk (a market-wide or
  sector post → SPY / QQQ / SMH …) when the Tradier symbol check passes. They are
  not taken from the watchlist (Path B's own index tickers stay out of the 60-ticker
  budget) and are never routed by company-name alias — only by an explicit symbol
  or the desk.
- ``etfs_for(sectors, market_wide, market_direction)`` maps the desk triage's
  sectors to their ETFs, by keyword on the sector name. Pure.
"""
from __future__ import annotations

from typing import Iterable, Mapping

INDEX_SYMBOLS = frozenset({"VIX", "VIX3M", "SPX", "NDX", "RUT", "DJX"})
#: Broad-market ETFs Path B already treats as index tickers (kept off the watchlist).
BROAD_ETFS = frozenset({"SPY", "QQQ", "IWM", "DIA"})

#: Sector keyword (lower-case, matched as a substring of the triage's sector name) → ETFs.
SECTOR_ETFS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    # Order matters: the first matching row wins ("biotech" is health, not tech).
    # Crypto is an asset class like any other (owner, 2026-12-22): the spot ETFs with
    # listed options. First, so "bitcoin mining" / "blockchain technology" are crypto,
    # not materials / tech. An ether-only story reaches ETHA first.
    ((" ether ", "ethereum", " eth "), ("ETHA", "IBIT")),
    (("crypto", "bitcoin", " btc", "digital asset", "blockchain", "stablecoin"),
     ("IBIT", "ETHA")),
    (("semiconductor", "semis", "chip", "foundry", "gpu"), ("SMH", "SOXX")),
    (("health", "pharma", "biotech", "drug", "medical"), ("XLV",)),
    (("regional bank",), ("KRE",)),
    (("bank", "financ", "lender", "insur", "broker"), ("XLF", "KRE")),
    (("energy", " oil", "natural gas", "crude", "refin"), ("XLE",)),
    (("software", "cloud", "cyber", "internet", "technology", " tech", " ai ",
      "artificial intelligence"), ("XLK", "QQQ")),
    (("retail", "consumer discretionary", " ev ", "electric vehicle", " auto"), ("XLY",)),
    (("industrial", "defense", "aerospace", "airline", "transport"), ("XLI",)),
    (("utilit",), ("XLU",)),
    (("material", "steel", "metal", "mining", "copper"), ("XLB",)),
    (("real estate", "reit", "homebuild", "housing"), ("XLRE",)),
    (("communication", "media", "telecom"), ("XLC",)),
    (("staple",), ("XLP",)),
    (("small cap", "small-cap", "russell"), ("IWM",)),
)
MARKET_WIDE_ETFS = ("SPY", "QQQ")

ETFS = frozenset({e for _, es in SECTOR_ETFS for e in es} | BROAD_ETFS | set(MARKET_WIDE_ETFS)
                 | {"SOXL", "SOXS", "TQQQ", "SQQQ", "XBI"})


def is_etf(sym: str) -> bool:
    return str(sym or "").upper() in ETFS


def etfs_for(sectors: Iterable[Mapping], market_wide: bool, market_direction: str,
             *, limit: int = 3) -> list[tuple[str, str, str]]:
    """→ [(etf, direction, why)], market-wide first, unique, at most ``limit``.
    A sector / market with no clear direction ("none") maps to nothing."""
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()

    def add(etf: str, direction: str, why: str) -> None:
        if etf not in seen and direction in ("up", "down") and len(out) < limit:
            seen.add(etf)
            out.append((etf, direction, why))

    if market_wide:
        for e in MARKET_WIDE_ETFS:
            add(e, market_direction, "market-wide")
    for sec in sectors or ():
        name = f" {str(sec.get('name') or '').lower()} "
        d = str(sec.get("direction") or "none")
        for keys, etfs in SECTOR_ETFS:
            if any(k in name for k in keys):
                for e in etfs:
                    add(e, d, f"sector: {name.strip()}"[:120])
                break
    return out
