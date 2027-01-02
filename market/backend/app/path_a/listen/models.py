"""Shared shapes for the Path A2 listeners (spec §18). Pure dataclasses.

Every module under ``app/path_a/listen`` builds against these; change a field
only together with every user of it. No I/O, no clock reads, no Path B imports.

Flow (§18.5): a platform listener hears a ``RawItem`` → the router matches it to
the watched ticker(s) → that ticker's analyst runs it through the steps
(filter → judge → verdict → stock → options → decision) and records a
``FlowItem``. Stage 1 never trades: the last step only says "would trade".
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, Optional

from app.path_a.contracts import Direction

#: The platforms a source / item can come from (matches pa_sources.platform).
Platform = Literal["x", "benzinga", "edgar", "wire", "ir", "rss", "stocktwits", "web", "tape",
                   "options"]
#: "tape" and "options" are item-only platforms (the market itself — no pa_sources rows).
PLATFORMS: tuple[str, ...] = ("x", "benzinga", "edgar", "wire", "ir", "rss", "stocktwits", "web",
                              "github", "tape", "options", "delving", "bitcoindev", "news", "price")
#: "github" = an organisation the repo watch follows (market desk only; repo_watch.py).
#: "delving" / "bitcoindev" = Bitcoin's developer forum and mailing list (btc_forums.py);
#: "news" = the crypto newsrooms' feeds (btc_feeds.py); "price" = Bitcoin's own sharp move.

#: The steps of §18.5, in order.
StepName = Literal["filter", "judge", "verdict", "stock", "options", "decision", "paper",
                   "test", "trial", "move_signal"]
#: "paper" exists only on a would-trade, "test" only on a test trade (§18.20), "trial"
#: only on an item a trial rule looked at (§18.29) — after its outcome, never part of it.
#: "move_signal" (§18.35): only while the "confirmed move" rule has passed its bar, on an
#: item whose test or weak-reason trade was booked — a paper trade beside the item, whose
#: outcome stays what it was
STEPS: tuple[str, ...] = ("filter", "judge", "verdict", "stock", "options", "decision",
                          "paper", "test", "trial", "move_signal")

#: The pseudo-ticker the market desk's items are filed under (pa_sources / pa_listen_items).
DESK = "*"
#: Bitcoin's own entry on the Listeners page (btc.py). Not "BTC": a US-listed fund trades
#: under that ticker. Never on a watch list, never asked of Tradier.
BTC = "BTC-USD"

#: Where an item ended (matches pa_listen_items.outcome).
Outcome = Literal["pending", "dropped", "repeat", "weak", "unconfirmed", "would_trade", "routed",
                  "noted", "error"]
#: "routed" = a market-desk item (ticker "*") that was handed to ticker analysts / published.
#: "noted" = a repo-watch item (ticker "*", platform "github") whose verdict names an
#: asset: recorded with its verdict, handed to nobody — no trade, no alert.

#: A listener's health state (shown on the flow page and /healthz).
# "no_key": none is configured. "key_rejected": one IS configured and the provider
# refuses it (regenerated, revoked, account reset) — a different fault with a
# different fix, never worded as "no key" (owner, 2026-12-29: Alpaca refused the key
# and the page said "no API key configured").
ListenerState = Literal["off", "starting", "up", "down", "no_key", "key_rejected",
                        "no_credit"]

MAX_TEXT = 2000          # item text kept in memory / sent to the LLM, chars
MAX_HEADLINE = 400


#: Benzinga's tags for the coin itself: always let through, for the Bitcoin listener only
#: (they are on no watch list, so no stock analyst ever gets one).
COIN_SYMBOLS = frozenset({"BTCUSD", "BTC/USD", "BTC"})


@dataclass(frozen=True)
class RawItem:
    """One thing a listener heard. Times are tz-aware UTC.

    ``symbols`` are tickers the platform itself attached (Benzinga's symbols, an
    8-K's issuer); the router adds tickers matched by X author / company aliases.
    ``text`` is short (headline + an X post's text); article bodies are never
    carried (licensing posture of simmer_news, decision 1)."""
    platform: str                       # one of PLATFORMS
    item_key: str                       # platform-unique id (post id, accession no., guid)
    headline: str
    heard_at: datetime
    published_at: Optional[datetime] = None
    url: Optional[str] = None
    author: Optional[str] = None        # X username (lower, no @), wire name, form type
    symbols: tuple[str, ...] = ()
    text: str = ""
    meta: dict = field(default_factory=dict)


#: The note of a source the owner removed (``removed_mark``). The row is kept,
#: switched off and hidden, so the automatic source list — which never overwrites
#: an existing row — cannot bring it back. Adding it again by hand does.
REMOVED_RE = re.compile(r"\[removed \d{4}-\d{2}-\d{2} by hand\]")


def removed_mark(note: Optional[str], day: Any) -> str:
    """The note of a row the owner removes on ``day`` (its old note is kept behind
    the mark, for the record)."""
    old = REMOVED_RE.sub("", note or "").strip()
    return f"[removed {day.isoformat()} by hand] {old}".strip()[:300]


@dataclass(frozen=True)
class SourceRow:
    """One pa_sources row."""
    ticker: str
    platform: str
    handle: str                         # X username lower (no @) | wire name | URL | CIK
    origin: Literal["auto", "manual"] = "auto"
    weight: float = 1.0
    enabled: bool = True
    label: Optional[str] = None
    note: Optional[str] = None
    id: Optional[int] = None
    built_at: Optional[datetime] = None  # when the source map last confirmed it (auto rows)

    @property
    def removed(self) -> bool:
        """Removed by the owner: kept only so it is not added back; shown nowhere."""
        return REMOVED_RE.search(self.note or "") is not None


@dataclass
class Targets:
    """What the listeners should listen for right now (rebuilt every refresh).

    ``symbols``   every watched ticker (watchlist ∪ RQ)
    ``x_handles`` X username (lower) → tickers it maps to (enabled rows only)
    ``aliases``   ticker → company names / aliases (wire & EDGAR text matching)
    ``ciks``      ticker → SEC CIK (zero-padded 10), when known
    ``global_handles`` X usernames (lower) followed for the market desk, whatever
                  the ticker (pa_sources rows with ticker '*', spec §18.11)
    """
    symbols: frozenset[str] = frozenset()
    x_handles: dict[str, frozenset[str]] = field(default_factory=dict)
    aliases: dict[str, tuple[str, ...]] = field(default_factory=dict)
    ciks: dict[str, str] = field(default_factory=dict)
    global_handles: frozenset[str] = frozenset()
    #: X usernames (lower) followed for Bitcoin, at any hour it is listened to (btc.py)
    btc_handles: frozenset[str] = frozenset()


@dataclass
class Step:
    """One step of an item's path. ``ok`` None = skipped / not reached."""
    name: str                           # one of STEPS
    ok: Optional[bool]
    reason: str
    at: datetime
    data: dict = field(default_factory=dict)
    cost_usd: float = 0.0
    latency_s: Optional[float] = None


@dataclass
class Verdict:
    """The LLM's structured read of an item (judge = free tier, verdict = paid tier)."""
    relevant: bool
    is_new: bool                        # new information vs today's story
    direction: Direction
    sentiment: float                    # −1 … +1
    materiality: float                  # 0 … 1
    gist: str                           # ≤ 20 words
    event_type: str = "other"           # contracts.EventType value
    published_guess: Optional[str] = None   # what the model thinks the publish time is
    model: str = ""
    tier: Literal["free", "paid", "gemini", "fake"] = "free"
    confidence: float = 0.0             # 0 … 1


@dataclass
class StoryLine:
    """One line of a ticker's day story (§18.4)."""
    at: datetime
    platform: str
    gist: str
    direction: Direction
    materiality: float
    item_id: str
    live: bool = True                   # False once the momentum window is spent


@dataclass
class FlowItem:
    """One item's trip through a ticker's analyst — a pa_listen_items row."""
    id: str                             # uuid4 hex
    ticker: str
    day: date
    item: RawItem
    steps: list[Step] = field(default_factory=list)
    outcome: str = "pending"            # Outcome
    direction: Optional[Direction] = None
    verdict: Optional[Verdict] = None
    grading: dict = field(default_factory=dict)
    cost_usd: float = 0.0

    def step(self, name: str) -> Optional[Step]:
        return next((s for s in self.steps if s.name == name), None)


#: Namespace for FlowItem ids: the same (ticker, platform, item_key) always gets the
#: same id, so a restart upserts its pa_listen_items row instead of colliding with
#: the table's unique (ticker, platform, item_key).
FLOW_NS = uuid.UUID("6f1c2a52-3b0e-4c1e-9a55-2f1e4f0a7d11")


def flow_id(ticker: str, platform: str, item_key: str) -> str:
    return uuid.uuid5(FLOW_NS, f"{ticker.upper()}|{platform}|{item_key}").hex


def result_of(outcome: Any, steps: Any) -> dict[str, Any]:
    """What became of an item, for the mark a page puts beside a direction: its outcome
    (``unconfirmed`` split into ``cut_off`` — heard too close to the close — and
    ``session_ended``) and the first check it did not pass (``stopped``; None when none
    failed). The
    direction is what the headline SAYS; only this says whether the stock agreed —
    a page that shows the first without the second reads as a call (owner, 2026-12-30:
    three desk tickers showed a green up arrow while the stock had not followed)."""
    def of(s: Any, key: str) -> Any:
        return s.get(key) if isinstance(s, dict) else getattr(s, key, None)

    stopped, cut, ended = None, False, False
    for s in steps or ():
        name, data = of(s, "name"), of(s, "data")
        if stopped is None and of(s, "ok") is False and name:
            stopped = str(name)
        if name == "decision" and isinstance(data, dict) and data.get("cut_by_close"):
            cut = True
        if str(of(s, "reason") or "").startswith("session ended"):
            ended = True
    out = str(outcome) if outcome else None
    # "unconfirmed" covers two cases where the stock was never given its chance; a page
    # must not read them as "did not follow" (the same split the row's own label makes)
    if out == "unconfirmed":
        out = "cut_off" if cut else "session_ended" if ended else out
    return {"outcome": out, "stopped": stopped}


def item_row(f: FlowItem) -> dict[str, Any]:
    """FlowItem → the pa_listen_items row (jsonable values only)."""
    def iso(t: Optional[datetime]) -> Optional[str]:
        return t.isoformat() if t else None
    v = f.verdict
    return {
        "id": f.id,
        "ticker": f.ticker,
        "day": f.day.isoformat(),
        "platform": f.item.platform,
        "item_key": f.item.item_key[:300],
        "author": f.item.author,
        "headline": f.item.headline[:MAX_HEADLINE],
        "url": f.item.url,
        "published_at": iso(f.item.published_at),
        "heard_at": iso(f.item.heard_at),
        "outcome": f.outcome,
        "direction": f.direction,
        "steps": [{"name": s.name, "ok": s.ok, "reason": s.reason, "at": iso(s.at),
                   "data": s.data, "cost_usd": round(s.cost_usd, 6),
                   "latency_s": s.latency_s} for s in f.steps],
        "verdict": None if v is None else {
            "relevant": v.relevant, "is_new": v.is_new, "direction": v.direction,
            "sentiment": v.sentiment, "materiality": v.materiality, "gist": v.gist,
            "event_type": v.event_type, "published_guess": v.published_guess,
            "model": v.model, "tier": v.tier, "confidence": v.confidence},
        "grading": f.grading,
        "cost_usd": round(f.cost_usd, 6),
    }
