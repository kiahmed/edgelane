"""Shared data shapes for Path A (spec §5A–§5C, §7.3–§7.4, §8, §10).

Every Path A module builds against these. Change a field only by agreement of
every module that uses it (the lab team coordinates through the lead). Pure
dataclasses — no I/O, no Path B imports.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Literal, Optional

Direction = Literal["up", "down", "none"]
Character = Literal["impulse", "trend_day", "unclear"]
State = Literal["quiet", "watch", "go"]


class EventType(str, Enum):
    """Fixed taxonomy (spec §5C). Each type carries its own reaction history."""
    EARNINGS = "earnings"                 # beat / miss
    GUIDANCE = "guidance"
    ANALYST = "analyst"                   # up/downgrade, target change
    MNA = "mna"                           # target or acquirer
    REGULATORY = "regulatory"             # FDA, approvals, rulings
    CONTRACT = "contract"                 # contract / partnership
    PRODUCT = "product"                   # launch / recall
    EXEC_CHANGE = "exec_change"
    LEGAL = "legal"                       # lawsuit / probe
    OFFERING = "offering"                 # dilution
    BUYBACK = "buyback"
    INDEX = "index"                       # add / drop
    MACRO = "macro"                       # macro / policy
    KEY_PERSON = "key_person"             # a key person's post or remark
    OTHER = "other"
    NONE = "none"                         # no findable news


@dataclass(frozen=True)
class Trade:
    """One stock print (Tradier stream or time-and-sales)."""
    ts: datetime
    price: float
    size: int
    bid: Optional[float] = None           # NBBO at the print, when known
    ask: Optional[float] = None


@dataclass(frozen=True)
class Bar:
    """One 1-minute bar."""
    ts: datetime                          # bar start, tz-aware (ET)
    open: float
    high: float
    low: float
    close: float
    volume: int
    vwap: Optional[float] = None


@dataclass
class TapeFeatures:
    """Stock-side order flow at one moment (spec §5B)."""
    ts: datetime
    ret_pct: float                        # move over the lookback window, %
    move_z: float                         # move vs normal for this time of day (×)
    rel_volume: float                     # volume vs time-of-day baseline (×)
    rel_volume_premove: float             # volume vs the rolling pre-move window (×)
    buy_sell_imbalance: float             # −1 … +1 (signed volume / total)
    cum_delta: float                      # signed shares since window start
    large_print_share: float              # 0 … 1
    vwap_distance_pct: float
    sector_ret_pct: Optional[float] = None
    # % vs the reference close (prior close; today's 16:00 close after hours) —
    # gaps show move_z ≈ 0 and no pre-move volume, so day moves need this.
    session_ret_pct: Optional[float] = None


@dataclass
class Breakout:
    """The detector fired (spec §5A step 1)."""
    ticker: str
    ts: datetime                          # detection time
    move_start: datetime                  # estimated start of the move
    direction: Direction
    features: TapeFeatures
    session: Literal["premarket", "regular", "after"] = "regular"


@dataclass
class Source:
    url: str
    publisher: str
    published_at: Optional[datetime]      # None = unknown
    quote: str
    verified: bool = False                # publish time checked by code (§7.3)
    # How it was verified: "page" | "feed" | "feed_match" | "x_post" | None (unverified)
    origin: Optional[str] = None


@dataclass
class NewsItem:
    """Every intake item, normalised (spec §5C row 1)."""
    ticker: str
    event_type: EventType
    headline: str
    published_at: Optional[datetime]
    direction: Direction                  # what the news implies
    relevance: float                      # 0 … 1
    novelty: float                        # 0 … 1 (first report = 1, repeat → low)
    credibility: float                    # 0 … 1
    sources: list[Source] = field(default_factory=list)
    origin: Literal["webhook", "search", "feed", "golden"] = "feed"


@dataclass
class Explanation:
    """Result of the fast 'why did it move' call (spec §5A step 2)."""
    ticker: str
    asked_at: datetime
    event_type: EventType
    cause: str                            # ≤ 12 words, never empty
    direction: Direction
    novelty: float
    credibility: float
    sources: list[Source]
    prompt_version: str
    backend: str                          # "gemini" | "openai" | "fake"
    latency_s: float
    cost_usd: float = 0.0
    nothing_found: bool = False
    # "research unavailable" (backend failed, cost cap, OpenAI 09:20–09:45 blackout,
    # timeout) — distinct from "nothing new" (nothing_found).
    error: Optional[str] = None
    dropped_sources: int = 0              # cited sources dropped by the §7.3 date check
    flags: list[str] = field(default_factory=list)   # validator notes


@dataclass
class Decision:
    """Deterministic decision (spec §5A steps 3–4, §8.1)."""
    ticker: str
    ts: datetime
    state: State
    direction: Direction
    conviction: int                       # 0 … 100
    character: Character
    expected_move_pct: float
    horizon_min: int
    reasons: list[str]
    rule_version: str


@dataclass
class ExitPlan:
    """Default long-premium exits (spec §16 D4) — tuned on graded results."""
    tp_ladder: list[tuple[float, float]] = field(
        default_factory=lambda: [(0.50, 0.50), (1.00, 0.25)])  # (gain, fraction sold)
    runner_trail_pct: float = 0.30
    stop_pct: float = -0.35
    max_hold_min: int = 60


@dataclass
class GoldenCase:
    """One labelled past move (spec §7.4)."""
    case_id: str
    ticker: str
    move_start: datetime                  # ET, tz-aware
    session: Literal["premarket", "regular", "after"]
    direction: Direction                  # what the stock actually did
    move_pct: float                       # size of the move to its peak in the window
    knowable: list[NewsItem]              # what was knowable at move_start (dated)
    fwd_ret_pct: dict[str, float]         # {"15m": .., "30m": .., "60m": .., "close": ..}
    peak_min: Optional[int]               # minutes from start to the impulse peak
    giveback_pct: Optional[float]         # retrace from peak by +30 min, % of move
    character: Character                  # labelled after the fact
    event_type: EventType
    regime: Optional[Direction] = None    # market direction that day (QQQ/SPY)
    source: str = ""                      # where the case came from (path_b | reflex | earnings | manual)
    notes: str = ""


@dataclass
class Score:
    """Scorecard for one prompt / rule version (spec §7.4)."""
    version: str
    n: int
    direction_hit_rate: float
    calibration_error: float              # mean |predicted p − observed| per bucket
    false_alarm_rate: float               # go on cases with no follow-through
    median_lead_s: Optional[float]
    stale_source_rate: float
    cost_per_case_usd: float
    beats_coin_flip: bool
    beats_follow_regime: bool
