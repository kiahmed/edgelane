"""The per-ticker source map — who to listen to (spec §18.3). Auto-fills ``pa_sources``.

Built LLM-first: the **free tier** answers from model knowledge (owner's ask — it
named real, active handles in the RKLB test, cost 0). Only when that answer is
empty, has no X account, or is low-confidence is it **supplemented by a Gemini
grounded search** (live web). Rows are validated in code, merged, capped, and
inserted as ``origin='auto'``; the store never overwrites an existing row, so a
manual row (or an auto row the owner disabled) stays exactly as it is.

**Implicit sources — no registry row needed.** Every watched ticker is always heard
on: Benzinga (Alpaca news stream, by symbol), SEC EDGAR filings (by the ticker's
CIK), and the press-release wires (by company-name / alias match). Registry rows
are mainly for what can't be derived from the symbol: X handles (company, CEO,
executives, IR, reporters), the IR news page, and the company's named newswire.

Cost: source-map calls count toward the free tier's daily quota (50/day before
credits are bought, 1,000/day after) and grounded supplements toward the daily
cap, so ``SourceMapScheduler`` limits builds per hour and per day, and grounded
supplements to ``source_map_budget_usd`` per ET day (owner review 2026-12-22:
12 grounded maps cost $1.61 while a watched name still had none).

**Order** (owner, 2026-12-22): the caller hands tickers in priority order —
watched RQ names, other watched names by traded dollar volume, then the desk's
on-demand single names. ETFs never get a map (no CEO / IR to follow).
"""
from __future__ import annotations

import logging
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Any, Iterable, Mapping, Optional, Sequence
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from app.path_a import research
from app.path_a.listen import prompts
from app.path_a.listen.models import SourceRow

log = logging.getLogger("edgelane.path_a.listen.source_map")

X_HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
MIN_CONFIDENCE = 0.5
GOOD_CONFIDENCE = 0.7                 # below this (best row) → grounded supplement
MISSING_CONFIDENCE = 0.5              # a row the model gave no confidence for
MAX_ROWS = 12
MAX_URL = 300
MAX_LABEL = 60
PLATFORMS = ("x", "wire", "ir", "web")
_PLATFORM_ORDER = {p: i for i, p in enumerate(PLATFORMS)}
#: X paths that are not accounts
_X_RESERVED = frozenset({"home", "search", "explore", "i", "intent", "share", "hashtag",
                         "settings", "messages", "notifications", "login", "signup", "tos"})
WIRES: dict[str, str] = {
    "prnewswire": "PR Newswire", "pr newswire": "PR Newswire", "cision": "PR Newswire",
    "businesswire": "Business Wire", "business wire": "Business Wire",
    "globenewswire": "GlobeNewswire", "globe newswire": "GlobeNewswire",
    "accesswire": "ACCESSWIRE", "newsfile": "Newsfile", "accesswire newswire": "ACCESSWIRE",
}
RETRY_EMPTY_AFTER = timedelta(hours=24)
_ET = ZoneInfo("America/New_York")
#: The free answer is enough at this many usable rows; fewer → grounded supplement.
MIN_FREE_ROWS = 3
#: Upper bound of one grounded source map (search + extract), for the daily budget.
GROUNDED_EST_USD = 0.15


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ================================================================ validation

def clean_x_handle(raw: Any) -> Optional[str]:
    s = str(raw or "").strip()
    m = re.match(r"^(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter)\.com/([^/?#\s]+)", s, re.I)
    if m:
        s = m.group(1)
    s = s.lstrip("@").strip()
    if not X_HANDLE.match(s) or s.lower() in _X_RESERVED:
        return None
    return s.lower()


def clean_url(raw: Any) -> Optional[str]:
    s = str(raw or "").strip()
    if not s or len(s) > MAX_URL or any(c.isspace() for c in s):
        return None
    try:
        p = urlparse(s)
    except ValueError:
        return None
    if p.scheme != "https" or not p.hostname or "." not in p.hostname:
        return None
    return s


def clean_wire(raw: Any) -> Optional[str]:
    s = " ".join(str(raw or "").split()).strip()
    if not s or len(s) > MAX_LABEL:
        return None
    key = re.sub(r"[^a-z ]", "", s.lower()).strip()
    for k, name in WIRES.items():
        if k in key or k.replace(" ", "") in key.replace(" ", ""):
            return name
    return s


def _confidence(v: Any) -> float:
    if v is None or isinstance(v, bool):
        return MISSING_CONFIDENCE
    return research.to_unit(v)[0]


def clean_sources(raw: Any, ticker: str, *, origin_note: str,
                  now: Optional[datetime] = None) -> list[dict]:
    """Model output (``{"sources": [...]}`` or a bare list) → validated pa_sources rows,
    deduped on (platform, handle) keeping the highest confidence, best first, ≤ 12."""
    items = raw.get("sources") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    best: dict[tuple[str, str], tuple[float, str]] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        plat = str(it.get("platform") or "").strip().lower()
        if plat in ("twitter",):
            plat = "x"
        if plat not in PLATFORMS:
            continue
        h = it.get("handle")
        handle = (clean_x_handle(h) if plat == "x" else clean_wire(h) if plat == "wire"
                  else clean_url(h))
        if not handle:
            continue
        conf = _confidence(it.get("confidence"))
        if conf < MIN_CONFIDENCE:
            continue
        label = " ".join(str(it.get("label") or "").split())[:MAX_LABEL]
        key = (plat, handle)
        if key not in best or conf > best[key][0]:
            best[key] = (conf, label)
    ranked = sorted(best.items(), key=lambda kv: (_PLATFORM_ORDER[kv[0][0]], -kv[1][0], kv[0][1]))
    stamp = (now or _utcnow()).isoformat()
    t = ticker.upper()
    return [{"ticker": t, "platform": p, "handle": h, "label": label or None, "weight": 1.0,
             "enabled": True, "note": f"{origin_note} conf={conf:.2f}", "built_at": stamp}
            for (p, h), (conf, label) in ranked[:MAX_ROWS]]


def _merge(a: Sequence[dict], b: Sequence[dict]) -> list[dict]:
    seen = {(r["platform"], r["handle"]) for r in a}
    out = list(a) + [r for r in b if (r["platform"], r["handle"]) not in seen]
    out.sort(key=lambda r: _PLATFORM_ORDER.get(r["platform"], 9))
    return out[:MAX_ROWS]


def _best_conf(rows: Sequence[dict]) -> float:
    vals = []
    for r in rows:
        m = re.search(r"conf=([0-9.]+)", str(r.get("note") or ""))
        if m:
            vals.append(float(m.group(1)))
    return max(vals, default=0.0)


# ================================================================ building

@dataclass
class SourceMapResult:
    ticker: str
    rows: list[dict] = field(default_factory=list)
    used: list[str] = field(default_factory=list)     # "free", "grounded"
    errors: list[str] = field(default_factory=list)
    cost_usd: float = 0.0


def needs_supplement(rows: Sequence[dict]) -> bool:
    """Grounded search only when the free answer has fewer than 3 usable rows."""
    return len(rows) < MIN_FREE_ROWS


async def build_source_map(ticker: str, company: str, llm: Any, now: Optional[datetime] = None,
                           *, supplement: bool = True) -> SourceMapResult:
    """Free tier first, then (only if needed) a grounded Gemini supplement.

    ``llm`` is a ``TieredLLM`` (duck-typed: ``free_json`` / ``grounded_json``).
    Never raises."""
    now = now or _utcnow()
    res = SourceMapResult(ticker.upper())
    try:
        system, user = prompts.source_map_free_prompt(ticker, company)
        data, err, model = await llm.free_json(ticker, system, user, stage="listen_source_map")
        if data is not None:
            res.used.append("free")
            res.rows = clean_sources(data, ticker, origin_note=f"source map free {model}"[:80],
                                     now=now)
        elif err:
            res.errors.append(f"free: {err}")
        if supplement and needs_supplement(res.rows) and hasattr(llm, "grounded_json"):
            g, gerr, cost, _ = await llm.grounded_json(
                ticker, prompts.source_map_prompt(ticker, company),
                prompts.source_map_extract_prompt, prompts.SOURCE_MAP_SCHEMA,
                stage="listen_source_map_grounded", priority="low")
            res.cost_usd += float(cost or 0.0)
            if g is not None:
                res.used.append("grounded")
                res.rows = _merge(res.rows, clean_sources(g, ticker,
                                                          origin_note="source map grounded",
                                                          now=now))
            elif gerr:
                res.errors.append(f"grounded: {gerr}")
    except Exception as e:                                        # noqa: BLE001
        log.warning("source map %s failed: %s", ticker, type(e).__name__)
        res.errors.append(f"error: {type(e).__name__}")
    return res


# ================================================================ scheduling

class SourceMapScheduler:
    """Which tickers need a (re)build, within a build budget.

    Due when: the ticker has no auto rows (and wasn't attempted in the last 24 h),
    or its newest auto ``built_at`` is older than ``source_map_days`` (or unknown).
    Manual rows don't count either way — a ticker with only manual rows still gets
    an auto map alongside them (inserts never overwrite).
    Budget: ≤ ``max_per_hour`` and ≤ ``max_per_day`` builds (in memory)."""

    def __init__(self, *, max_per_hour: int = 6, max_per_day: int = 20, clock=_utcnow,
                 budget_usd: Callable[[], float] = lambda: 0.75,
                 spend_reader: Optional[Callable[[datetime], Any]] = None):
        self.max_per_hour = max(0, int(max_per_hour))
        self.max_per_day = max(0, int(max_per_day))
        self._clock = clock
        self._builds: deque[datetime] = deque()
        self._attempted: dict[str, datetime] = {}
        self._budget_usd = budget_usd
        # today's grounded source-map spend; seeded once per ET day from pa_llm_calls
        # (``spend_reader(since) -> float|None``) so a restart keeps the budget
        self._spend_reader = spend_reader
        self._spend_day: Optional[Any] = None
        self.spent_today = 0.0
        self._seeded_day: Optional[Any] = None

    def _prune(self, now: datetime) -> None:
        while self._builds and now - self._builds[0] > timedelta(days=1):
            self._builds.popleft()

    def budget(self) -> int:
        now = self._clock()
        self._prune(now)
        hour = sum(1 for t in self._builds if now - t <= timedelta(hours=1))
        return max(0, min(self.max_per_hour - hour, self.max_per_day - len(self._builds)))

    @staticmethod
    def _et_day(now: datetime):
        return now.astimezone(_ET).date()

    async def _seed(self, now: datetime) -> None:
        day = self._et_day(now)
        if self._spend_day != day:
            self._spend_day, self.spent_today = day, 0.0
        if self._seeded_day == day or self._spend_reader is None:
            return
        try:
            start = datetime.combine(day, datetime.min.time(), tzinfo=_ET)
            got = await self._spend_reader(start)
        except Exception:                                         # noqa: BLE001
            got = None
        if got is not None:
            self.spent_today = max(self.spent_today, float(got))
            self._seeded_day = day

    def grounded_left(self) -> float:
        """$ left for grounded source maps today. With a spend reader, nothing until
        today's spend has been read back (review batch 6, LOW 5: a failed read must
        not hand out the full budget again after a restart)."""
        if self._spend_reader is not None and (self._seeded_day is None
                                               or self._seeded_day != self._spend_day):
            return 0.0
        try:
            cap = max(0.0, float(self._budget_usd()))
        except Exception:                                         # noqa: BLE001
            cap = 0.0
        return max(0.0, cap - self.spent_today)

    def due(self, tickers: Iterable[str], sources: Sequence[SourceRow],
            source_map_days: float) -> list[str]:
        """Due tickers in the CALLER's order (priority), ETFs skipped, within budget."""
        from app.path_a.listen.etfs import is_etf
        now = self._clock()
        newest: dict[str, Optional[datetime]] = {}
        for s in sources:
            if s.origin != "auto":
                continue
            if s.ticker not in newest:
                newest[s.ticker] = s.built_at
            elif s.built_at and (newest[s.ticker] is None or s.built_at > newest[s.ticker]):
                newest[s.ticker] = s.built_at
        out: list[str] = []
        order = list(dict.fromkeys(x.upper() for x in tickers if x and x != "*"))
        for t in [x for x in order if not is_etf(x)]:
            last_try = self._attempted.get(t)
            if t not in newest:
                if last_try is None or now - last_try >= RETRY_EMPTY_AFTER:
                    out.append(t)
                continue
            b = newest[t]
            if b is None or now - b >= timedelta(days=source_map_days):
                if last_try is None or now - last_try >= RETRY_EMPTY_AFTER:
                    out.append(t)
        return out[: self.budget()]

    def record(self, ticker: str) -> None:
        now = self._clock()
        self._builds.append(now)
        self._attempted[ticker.upper()] = now

    async def refresh(self, tickers: Iterable[str], store: Any, llm: Any,
                      companies: Mapping[str, str], source_map_days: float, *,
                      keep_going: Callable[[], bool] = lambda: True) -> dict:
        """Build every due ticker within budget and store the rows. Never raises.
        ``keep_going()`` is checked before each build (the Simmer lease / kill switch,
        review MED 2): False stops the run. → {"built": [...], "rows": n, "errors": {...}}."""
        summary: dict = {"built": [], "rows": 0, "errors": {}}
        try:
            sources = await store.sources()
            if sources is None:
                summary["errors"]["_"] = "sources read failed"
                return summary
            for t in self.due([x for x in tickers if x != "*"], sources, source_map_days):
                try:
                    go = bool(keep_going())
                except Exception:                                 # noqa: BLE001
                    go = False
                if not go:
                    summary["errors"]["_"] = "stopped (lease / switch)"
                    break
                await self._seed(self._clock())
                self.record(t)
                allowed = self.grounded_left() >= GROUNDED_EST_USD
                res = await build_source_map(t, companies.get(t, t), llm, self._clock(),
                                             supplement=allowed)
                self.spent_today += float(res.cost_usd or 0.0)
                if not allowed and needs_supplement(res.rows):
                    res.errors.append("grounded: skipped (daily source-map budget spent)")
                if res.rows:
                    summary["rows"] += await store.upsert_auto_sources(res.rows)
                    await store.mark_source_built(t, self._clock().isoformat())
                    summary["built"].append(t)
                if res.errors:
                    summary["errors"][t] = "; ".join(res.errors)[:200]
        except Exception as e:                                    # noqa: BLE001
            log.warning("source map refresh failed: %s", type(e).__name__)
            summary["errors"]["_"] = type(e).__name__
        return summary
