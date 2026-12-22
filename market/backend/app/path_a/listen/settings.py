"""Listener settings — the ``path_a_listen`` row of ``simmer_engine_settings``.

Separate from the ``path_a`` section (the trade loop), so Stage 1 can be turned
on and tuned without touching the loop's fail-closed switches. Code defaults,
DB overrides, every value type-checked and clamped; unknown keys ignored with a
warning. Fail closed: a failed or unreadable read → ``enabled=False``.

Shape of the row (every key optional):

    {"enabled": true,
     "listeners": {"benzinga": true, "x": true, "edgar": true, "wires": true, "tape": true},
     "fresh_max_min": 15, "min_sentiment": 0.6, "min_materiality": 0.6,
     "tape_poll_s": 60, "tape_quiet_poll_s": 180,
     "options_snapshot_s": 600, "confirm_after_s": 120,
     "volume_surge_x": 2.5, "move_min_pct": 0.4,
     "momentum_quiet_min": 10,
     "source_map_days": 7,
     "llm": {"free_models": ["…:free", …], "paid_models": ["…"],
             "paid_max_price_prompt": 1.0, "paid_max_price_completion": 4.0,
             "data_collection": "allow", "daily_cap_usd": 5.0,
             "free_timeout_s": 12, "paid_timeout_s": 25},
     "desk": {"enabled": true, "per_author_daily": 30, "total_daily": 120,
              "min_ticker_confidence": 0.6, "max_on_demand_daily": 20,
              "publish_min_materiality": 0.7}}
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("edgelane.path_a.listen.settings")

SECTION = "path_a_listen"
TABLE = "simmer_engine_settings"
LISTENERS = ("benzinga", "x", "edgar", "wires", "tape")

#: Default OpenRouter models. Free ones are tried in order (OpenRouter ``models``
#: fallback array); swap them in the DB row without a code change.
DEFAULT_FREE_MODELS: tuple[str, ...] = (
    # best quality first (owner, 2026-12-21); openrouter/free (auto-picks a free model) last
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "z-ai/glm-5.3:free",
    "prime-intellect/intellect-4:free",
    "google/gemma-4-31b-it:free",
    "openrouter/free",
)
DEFAULT_PAID_MODELS: tuple[str, ...] = (
    # cheap + fast (OpenRouter list 2026-12-21, USD per 1M in/out)
    "google/gemini-3.5-flash-lite",   # 0.30 / 2.50
    "openai/gpt-6-luna",              # 0.10 / 0.50
)


@dataclass(frozen=True)
class LLMSettings:
    free_models: tuple[str, ...] = DEFAULT_FREE_MODELS
    paid_models: tuple[str, ...] = DEFAULT_PAID_MODELS
    paid_max_price_prompt: float = 1.0          # USD per 1M prompt tokens (OpenRouter max_price)
    paid_max_price_completion: float = 4.0      # USD per 1M completion tokens
    data_collection: str = "allow"              # OpenRouter provider.data_collection
    daily_cap_usd: float = 5.0                  # listen-pipeline LLM + search spend per ET day
    free_timeout_s: float = 12.0
    paid_timeout_s: float = 25.0


@dataclass(frozen=True)
class DeskSettings:
    """The market desk (spec §18.11): global accounts → affected tickers."""
    enabled: bool = True                        # inside the listen switch
    min_text_chars: int = 40                    # shorter posts dropped (no $CASHTAG/keyword)
    min_reply_chars: int = 80                   # replies to non-global users shorter → dropped
    per_author_daily: int = 30                  # triage calls per author per ET day
    total_daily: int = 120                      # triage calls per ET day, all authors
    min_ticker_confidence: float = 0.6
    max_tickers_per_post: int = 6
    max_new_per_post: int = 5                   # on-demand analysts a post may start
    max_on_demand_daily: int = 20
    publish_min_materiality: float = 0.7


@dataclass(frozen=True)
class ListenSettings:
    enabled: bool = False                       # kill switch (fail closed)
    listeners: dict = field(default_factory=lambda: {k: True for k in LISTENERS})
    fresh_max_min: float = 15.0                 # item older than this (published) → dropped
    min_sentiment: float = 0.6                  # |sentiment| needed to go past the judge
    min_materiality: float = 0.6
    tape_poll_s: float = 60.0                   # 1-min bars poll per ticker
    tape_quiet_poll_s: float = 180.0            # inside the C4 window (07:00–09:30 ET)
    options_snapshot_s: float = 600.0           # pre-news option baseline, per ticker
    confirm_after_s: float = 120.0              # wait before the stock/options re-check
    volume_surge_x: float = 2.5                 # 1-min volume vs pre-story baseline
    move_min_pct: float = 0.4                   # price move in the verdict's direction, %
    momentum_quiet_min: float = 10.0            # volume back to baseline this long → story spent
    source_map_days: float = 7.0                # source map refresh cadence
    # X spend caps (review MED 4). Pay-per-use bills each post delivered ($0.005) and
    # each user lookup (~$0.01, counted as 2 units). At the daily cap the stream
    # closes (state "cap") until the next ET day.
    x_max_handles: float = 200                  # stream rules follow at most this many
    x_daily_post_cap: float = 2000              # ≈ $10/day
    llm: LLMSettings = LLMSettings()
    desk: DeskSettings = DeskSettings()


DEFAULTS = ListenSettings()
FAIL_CLOSED = replace(DEFAULTS, enabled=False)

_RANGES: dict[str, tuple[float, float]] = {
    "fresh_max_min": (1, 240),
    "min_sentiment": (0.0, 1.0),
    "min_materiality": (0.0, 1.0),
    "tape_poll_s": (60, 600),           # ≥ 60 s: Tradier load at 60 tickers (review note 14)
    "tape_quiet_poll_s": (60, 1800),
    "options_snapshot_s": (120, 3600),
    "confirm_after_s": (30, 900),
    "volume_surge_x": (1.0, 20.0),
    "move_min_pct": (0.05, 10.0),
    "momentum_quiet_min": (2, 120),
    "source_map_days": (1, 60),
    "x_max_handles": (0, 1000),
    "x_daily_post_cap": (0, 100_000),
}
_LLM_RANGES: dict[str, tuple[float, float]] = {
    "paid_max_price_prompt": (0.0, 50.0),
    "paid_max_price_completion": (0.0, 200.0),
    "daily_cap_usd": (0.0, 100.0),
    "free_timeout_s": (3.0, 60.0),
    "paid_timeout_s": (5.0, 120.0),
}


_DESK_INTS: dict[str, tuple[int, int]] = {
    "min_text_chars": (0, 500),
    "min_reply_chars": (0, 1000),
    "per_author_daily": (0, 1000),
    "total_daily": (0, 5000),
    "max_tickers_per_post": (1, 10),
    "max_new_per_post": (0, 10),
    "max_on_demand_daily": (0, 60),              # inside the 60-ticker budget,
}
_DESK_FLOATS: dict[str, tuple[float, float]] = {
    "min_ticker_confidence": (0.0, 1.0),
    "publish_min_materiality": (0.0, 1.0),
}


def _num(key: str, v: Any, default: float, rng: tuple[float, float], warn: list[str]) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        warn.append(f"{key}: not a number ({v!r}) — default")
        return default
    lo, hi = rng
    c = min(max(float(v), lo), hi)
    if c != float(v):
        warn.append(f"{key}: {v} clamped to {c}")
    return c


def _models(key: str, v: Any, default: tuple[str, ...], warn: list[str]) -> tuple[str, ...]:
    if not isinstance(v, list):
        warn.append(f"llm.{key}: not a list — default")
        return default
    out = tuple(dict.fromkeys(str(m).strip() for m in v
                              if isinstance(m, str) and m.strip() and len(m) <= 120))[:8]
    if not out:
        warn.append(f"llm.{key}: empty — default")
        return default
    return out


def _is_free_model(m: str) -> bool:
    return m.endswith(":free") or m == "openrouter/free"


def _llm(v: Any, warn: list[str]) -> LLMSettings:
    d = LLMSettings()
    if not isinstance(v, dict):
        warn.append("llm: not an object — defaults")
        return d
    vals: dict[str, Any] = {}
    for k, x in v.items():
        if k in ("free_models", "paid_models"):
            ms = _models(k, x, getattr(d, k), warn)
            if k == "free_models":
                # the free tier must never bill (review LOW 11)
                bad = [m for m in ms if not _is_free_model(m)]
                if bad:
                    warn.append(f"llm.free_models: not free, ignored {bad}")
                ms = tuple(m for m in ms if _is_free_model(m)) or d.free_models
            vals[k] = ms
        elif k in _LLM_RANGES:
            vals[k] = _num(f"llm.{k}", x, getattr(d, k), _LLM_RANGES[k], warn)
        elif k == "data_collection":
            if x in ("allow", "deny"):
                vals[k] = x
            else:
                warn.append(f"llm.data_collection: {x!r} not allow|deny — default")
        else:
            warn.append(f"llm.{k}: unknown key ignored")
    return replace(d, **vals)


def _desk(v: Any, warn: list[str]) -> DeskSettings:
    d = DeskSettings()
    if not isinstance(v, dict):
        warn.append("desk: not an object — defaults")
        return d
    vals: dict[str, Any] = {}
    for k, x in v.items():
        if k == "enabled":
            if isinstance(x, bool):
                vals[k] = x
            else:
                warn.append(f"desk.enabled: not a bool ({x!r}) — desk off")
                vals[k] = False
        elif k in _DESK_INTS:
            vals[k] = int(_num(f"desk.{k}", x, getattr(d, k), _DESK_INTS[k], warn))
        elif k in _DESK_FLOATS:
            vals[k] = _num(f"desk.{k}", x, getattr(d, k), _DESK_FLOATS[k], warn)
        else:
            warn.append(f"desk.{k}: unknown key ignored")
    return replace(d, **vals)


def parse(raw: Any) -> tuple[ListenSettings, list[str]]:
    """The row's jsonb → (settings, warnings). Never raises."""
    warn: list[str] = []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return FAIL_CLOSED, ["path_a_listen: not valid JSON — fail closed"]
    if not isinstance(raw, dict):
        return FAIL_CLOSED, ["path_a_listen: not an object — fail closed"]
    vals: dict[str, Any] = {}
    for k, v in raw.items():
        if k == "enabled":
            if isinstance(v, bool):
                vals[k] = v
            else:
                return FAIL_CLOSED, [f"enabled: not a bool ({v!r}) — fail closed"]
        elif k == "listeners":
            if isinstance(v, dict):
                ls = dict(DEFAULTS.listeners)
                for name, on in v.items():
                    if name in LISTENERS and isinstance(on, bool):
                        ls[name] = on
                    else:
                        warn.append(f"listeners.{name}: ignored ({on!r})")
                vals[k] = ls
            else:
                warn.append("listeners: not an object — defaults")
        elif k in _RANGES:
            vals[k] = _num(k, v, getattr(DEFAULTS, k), _RANGES[k], warn)
        elif k == "llm":
            vals[k] = _llm(v, warn)
        elif k == "desk":
            vals[k] = _desk(v, warn)
        else:
            warn.append(f"{k}: unknown key ignored")
    s = replace(DEFAULTS, **vals)
    for w in warn:
        log.warning("path_a_listen settings: %s", w)
    return s, warn


FetchRows = Callable[[], Awaitable[Optional[list]]]


async def _default_fetch() -> Optional[list]:
    from app import supabase_admin   # lazy
    return await supabase_admin.select_many(TABLE, filters={"section": f"eq.{SECTION}"})


async def load(fetch: Optional[FetchRows] = None) -> tuple[ListenSettings, list[str], str]:
    """→ (settings, warnings, source) with source "db" | "no_row" | "error". Never raises."""
    try:
        rows = await (fetch or _default_fetch)()
    except Exception as e:                                   # noqa: BLE001
        return FAIL_CLOSED, [f"read failed: {type(e).__name__} — fail closed"], "error"
    if not isinstance(rows, list):
        return FAIL_CLOSED, ["read failed (Supabase unavailable) — fail closed"], "error"
    row = next((r for r in rows if isinstance(r, dict)
                and str(r.get("section") or "").strip() == SECTION), None)
    if row is None:
        return FAIL_CLOSED, [], "no_row"
    s, warn = parse(row.get("settings"))
    return s, warn, "db"
