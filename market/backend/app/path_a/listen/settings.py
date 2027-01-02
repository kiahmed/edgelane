"""Listener settings — the ``path_a_listen`` row of ``simmer_engine_settings``.

Separate from the ``path_a`` section (the trade loop), so Stage 1 can be turned
on and tuned without touching the loop's fail-closed switches. Code defaults,
DB overrides, every value type-checked and clamped; unknown keys ignored with a
warning. Fail closed: a failed or unreadable read → ``enabled=False``.

Shape of the row (every key optional):

    {"enabled": true,
     "listeners": {"benzinga": true, "x": true, "edgar": true, "wires": true, "tape": true,
                   "options_flow": true},
     "fresh_max_min": 15, "min_sentiment": 0.6, "min_materiality": 0.6,
     "tape_poll_s": 60, "tape_quiet_poll_s": 180,
     "options_snapshot_s": 600, "confirm_window_s": 300, "confirm_every_s": 30,
     "big_volume_x": 0, "big_move_pct": 0,
     "flow_poll_s": 180, "flow_max_tickers": 12, "flow_volume_x": 5,
     "flow_min_contracts": 200, "flow_premium_pct": 15, "flow_cooldown_min": 20,
     "flow_why_daily": 10, "big_min_shares": 50000, "big_min_dollars": 2000000,
     "min_regular_bars": 5, "pre_big_volume_x": 0, "pre_big_move_pct": 0,
     "same_move_min": 25, "tradier_calls_per_min": 45, "options_open": "09:33",
     "volume_surge_x": 2.5, "move_min_pct": 0.4,
     "momentum_quiet_min": 10,
     "source_map_days": 7, "source_map_budget_usd": 0.75, "tape_slow_poll_s": 120,
     "listen_start": "07:00", "listen_end": "16:00",
     "paper": true, "paper_test_unexplained": true,
     "paper_until": "15:40", "paper_late_until": "15:50",
     "paper_max_spread_pct": 15,
     "paper_min_mid": 0.2, "paper_mark_s": 30, "paper_sl_default_pct": 25,
     "paper_tp_default_pct": 40, "paper_max_per_ticker_day": 2, "paper_max_open": 3,
     "exclude": ["XOM"],     # legacy, read only — the page writes its own row,
                             # section path_a_listen_exclude {"tickers": [...]}
     "llm": {"free_models": ["…:free", …], "paid_models": ["…"],
             "paid_max_price_prompt": 1.0, "paid_max_price_completion": 4.0,
             "data_collection": "allow", "daily_cap_usd": 5.0,
             "free_timeout_s": 18, "paid_timeout_s": 25},
     "desk": {"enabled": true, "per_author_daily": 30, "total_daily": 120,
              "min_ticker_confidence": 0.6, "max_on_demand_daily": 20,
              "publish_min_materiality": 0.7}}
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from typing import Any, Awaitable, Callable, Mapping, Optional

log = logging.getLogger("edgelane.path_a.listen.settings")

SECTION = "path_a_listen"
TABLE = "simmer_engine_settings"
LISTENERS = ("benzinga", "x", "edgar", "wires", "tape", "options_flow")

#: Default OpenRouter models. Free ones are tried in order (OpenRouter ``models``
#: fallback array); swap them in the DB row without a code change.
DEFAULT_FREE_MODELS: tuple[str, ...] = (
    # free-vs-paid comparison on real items (2026-12-22): GLM 5.3 matched every desk
    # call and 94% of judges; Nemotron next; openrouter/free (auto-picks) last.
    "z-ai/glm-5.3:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "openrouter/free",
)
#: Dropped 2026-12-22: 0 answers out of 28 (every call 429). Listed in an older
#: settings row → ignored with a warning, never sent.
RETIRED_FREE_MODELS: frozenset[str] = frozenset({
    "prime-intellect/intellect-4:free",
    "google/gemma-4-31b-it:free",
})
DEFAULT_PAID_MODELS: tuple[str, ...] = (
    # OpenRouter paid: only the verdict's fallback when Gemini direct fails (2026-12-22)
    # (OpenRouter list 2026-12-21, USD per 1M in/out)
    "google/gemini-3.5-flash-lite",   # 0.30 / 2.50
    "openai/gpt-6-luna",              # 0.10 / 0.50
)


READ_MODEL_RE = re.compile(r"gemini-[a-z0-9.\-]{1,40}")


@dataclass(frozen=True)
class LLMSettings:
    free_models: tuple[str, ...] = DEFAULT_FREE_MODELS
    paid_models: tuple[str, ...] = DEFAULT_PAID_MODELS
    paid_max_price_prompt: float = 1.0          # USD per 1M prompt tokens (OpenRouter max_price)
    paid_max_price_completion: float = 4.0      # USD per 1M completion tokens
    data_collection: str = "allow"              # OpenRouter provider.data_collection
    daily_cap_usd: float = 5.0                  # listen-pipeline LLM + search spend per ET day
    free_timeout_s: float = 18.0               # Nemotron misses 29% of calls at 12 s
    paid_timeout_s: float = 25.0
    # One read per headline (owner, 2026-12-24): the cheapest Gemini model reads every
    # item that passes the filter; "" = off (the bigger Gemini model reads them).
    # A failed call falls to the bigger model after read_timeout_s.
    read_model: str = "gemini-3.5-flash-lite"
    read_timeout_s: float = 8.0


@dataclass(frozen=True)
class DeskSettings:
    """The market desk (spec §18.11): global accounts → affected tickers."""
    enabled: bool = True                        # inside the listen switch
    min_text_chars: int = 40                    # shorter posts dropped (no $CASHTAG/keyword)
    min_reply_chars: int = 80                   # replies to non-global users shorter → dropped
    hot_text_chars: int = 8                     # …both, for an author with a material post
    hot_window_min: int = 120                   # in the last this-many minutes (a burst)
    per_author_daily: int = 30                  # triage calls per author per ET day
    total_daily: int = 120                      # triage calls per ET day, all authors
    min_ticker_confidence: float = 0.6
    max_tickers_per_post: int = 6
    max_new_per_post: int = 5                   # on-demand analysts a post may start
    max_on_demand_daily: int = 20
    publish_min_materiality: float = 0.7
    # Parent post on demand (owner, 2026-12-22): a thin reply / quote ("Yes", "True")
    # gets the post it answers — from memory if we heard it, else one X post read.
    parent_below_chars: int = 80                # own text shorter than this is "thin"
    parent_daily: int = 50                      # X parent reads per ET day (0 = off)
    parent_per_author_daily: int = 15           # …per author (an active replier can't use it all)


@dataclass(frozen=True)
class RepoSettings:
    """The repo watch (spec "Future listeners", FL-1; owner 2026-12-27): what the
    organisations listed as GitHub sources on the market desk publish. Round the clock;
    records what it finds and its verdict — no trade, no alert, no market data."""
    enabled: bool = True
    # seconds between checks of every watched organisation
    check_s: int = 1800
    # model calls per ET day, counted apart from everything else (the one allowance
    # that is not held by the listening window)
    reads_daily: int = 40
    # newly published repositories read per organisation per check; the rest of a
    # burst is recorded as seen and not read
    per_check: int = 3
    # a verdict at or above this materiality, with a stance and a ticker, is "noted";
    # below it the item is "weak"
    min_materiality: float = 0.2
    # how many days of repo items the page shows
    show_days: int = 7


@dataclass(frozen=True)
class BtcSettings:
    """The Bitcoin listener (spec "Future listeners", FL-3; owner 2026-12-31). The
    thresholds are first guesses: nothing has been measured yet."""
    # X accounts read for Bitcoin round the clock. Each was looked up on X on 2027-01-01
    # (@GeminiApp is Google's, not the exchange: its founders are tyler and cameron)
    x_handles: tuple[str, ...] = (
        "cz_binance", "_richardteng", "heyibinance", "brian_armstrong", "tyler", "cameron",
        "arjunsethi", "paoloardoino", "jerallaire", "saylor", "vitalikbuterin",
        "ericbalchunas", "jseyff", "senlummis", "secpaulsatkins", "cftc", "thebluematt",
        "tier10k", "watcherguru", "coindesk", "lookonchain")
    # what Bitcoin has been moving on lately, told to the model with every post and case: it
    # cannot know it. It ages: ``background_days`` after ``background_on`` it is no longer
    # used and the page says so, until a new text with its date is set here
    background: str = ("In December 2026 the fear that AI or quantum computers break bitcoin's "
                       "signatures was the main worry behind its sharp fall. Credible news that made "
                       "that fear smaller came with sharp rises. How far and how long bitcoin moves "
                       "is different every time.")
    background_on: str = "2027-01-01"
    background_days: int = 30
    # calls per ET day that read X posts and headlines: one call reads all that wait,
    # at once after a quiet time, else this many minutes after the last
    posts_daily: int = 120
    posts_gap_min: int = 5
    cases_daily: int = 12           # … and cases built (one web search each)
    case_min: float = 0.7          # a case this strong goes on to the price check
    case_gap_min: int = 30          # the same direction is not judged again sooner …
    strong_clue: float = 0.8        # … unless the new clue matters this much
    gather_min: int = 180           # small clues from ``gather_voices`` different voices
    gather_voices: int = 3          # within this time are worth a case
    # a signal says "may be late" (it is never held back for it): the volume burst was this
    # many times normal and as many times today's pace now, this long ago …
    burst_x: float = 3.0
    burst_min: int = 15
    # … or this part of what such news should be worth has happened
    spent_share: float = 0.5
    alarm_pct: float = 1.0          # the price moves this much …
    alarm_min: int = 15             # … within this time: a warning, and a case
    alarm_gap_min: int = 120
    hold_h: int = 24                # a test trade: its time, its stop, what it costs
    stop_pct: float = 2.0
    trade_cost_pct: float = 0.2
    enabled: bool = True
    # model reads per ET day, counted apart (allowed outside the listening window);
    # their cost counts toward the one daily spending limit
    reads_daily: int = 12
    check_s: int = 180              # seconds between looks at the forum and mailing list
    max_age_h: float = 24.0         # a thread older than this is not read
    fresh_min: int = 60             # published longer ago than this: shown, never a signal
    min_materiality: float = 0.5
    # the price check: this move the same way since the news was heard, on this many
    # times the hour's normal volume over the last ``volume_min`` minutes
    confirm_min: int = 60
    move_pct: float = 0.4
    volume_x: float = 1.5
    volume_min: int = 5
    quiet_min: int = 60             # no second signal the same way inside this

    def background_at(self, now: datetime) -> str:
        """The background while it is recent, else ""."""
        try:
            age = (now - datetime.fromisoformat(self.background_on).replace(tzinfo=timezone.utc)).days
        except ValueError:
            return ""
        return self.background if age <= self.background_days else ""


@dataclass(frozen=True)
class PromotionSettings:
    """The bar a test rule is judged by (spec §18.35). The verdicts are always counted
    and recorded; these say whether a rule that passed may act on it, and when a
    promoted rule is pulled back early. A value that cannot be read is "hold"."""
    auto: bool = True                 # off: verdicts are recorded and mailed, nothing goes live
    hold: bool = False                # on: test-only whatever the verdict
    stop_min_moves: int = 10          # the early stop: this many moves since promotion …
    stop_avg_pct: float = -10.0       # … averaging this or worse (percent of premium)


@dataclass(frozen=True)
class PendingSettings:
    """What is pending for a ticker (spec §18.32, owner 2026-12-29): the owner's notes
    and the morning lookup. Stage 1 knows and shows — no signal, no read of the live
    path changes."""
    enabled: bool = True
    # a ticker's own lookup: at the start of every week (it asks about this week only),
    # and again once this many days have passed since the last (7 = the weekly one only)
    lookup_days: int = 7
    # … and daily while one of its pending stories is dated within this many days
    near_days: int = 5
    # lookups a New York day (one web-grounded search each)
    daily: int = 12
    # note checks a New York day
    note_checks_daily: int = 10
    # live notes one ticker may hold
    notes_per_ticker: int = 5


@dataclass(frozen=True)
class TrialSettings:
    """Trial rules (spec §18.29, owner 2026-12-26): looser rules tried on the listeners'
    own test ledger only. They run after an item's own outcome is final and never change
    it; no user's paper account, no signal. One change per label."""
    enabled: bool = True
    # "own_story": a qualifying volume move takes today's own passing headline in the
    # same direction as its reason (no search)
    own_story: bool = True
    # "options": the stock confirmed and the options do not contradict — the options'
    # backing is not required (what they did is recorded on the item)
    options: bool = True
    # "weak_reason" (§18.31): a volume move the stock AND the options confirmed whose
    # search found a reason in the move's direction that is below the news bar
    weak_reason: bool = True
    # "window": a passing headline's stock check goes on this many seconds after we
    # heard it instead of confirm_window_s (0 = off)
    window_s: int = 1800
    # paid reason searches a day for the "options" trial's volume moves (0 = none: only
    # headlines are tried)
    search_daily: int = 5
    # a booked trial trade shows as an alert on the admin's dashboard (trial_alerts.py)
    alerts: bool = True


@dataclass(frozen=True)
class ListenSettings:
    enabled: bool = False                       # kill switch (fail closed)
    listeners: dict = field(default_factory=lambda: {k: True for k in LISTENERS})
    fresh_max_min: float = 15.0                 # item older than this (published) → dropped
    min_sentiment: float = 0.6                  # |sentiment| needed to go past the judge
    min_materiality: float = 0.6
    options_open: str = "09:33"                 # ET HH:MM — option data counts only from here
    # The listening window (owner, 2026-12-22): ET HH:MM, trading days only (a half
    # day ends at its early close). Outside it every listener is closed and no LLM is
    # called; the day closes out 25 min after the end.
    listen_start: str = "07:00"
    listen_end: str = "16:00"
    # Tickers never listened to, even on a watchlist or RQ (owner, 2026-12-22). Read
    # only here (a hand edit); the page's list is its own row (path_a_listen_exclude) so
    # writing it can never undo this row's kill switch (review MED 1). Both count.
    exclude: tuple[str, ...] = ()
    tape_poll_s: float = 60.0                   # 1-min bars poll per ticker
    tape_quiet_poll_s: float = 180.0            # inside the C4 window (07:00–09:30 ET)
    options_snapshot_s: float = 600.0           # pre-news option baseline, per ticker
    confirm_after_s: float = 120.0              # legacy (unused since early fire); kept for old rows
    # Early fire (owner, 2026-12-22): the stock is checked right after the verdict and
    # then every ``confirm_every_s`` until ``confirm_window_s`` after the item was heard.
    confirm_window_s: float = 300.0
    confirm_every_s: float = 30.0
    # A "big" stock confirm fires without the options read (tier stock_only); 0 = derived
    # as 2× volume_surge_x / 2× move_min_pct.
    big_volume_x: float = 0.0
    big_move_pct: float = 0.0
    # stock_only guards (review batch 4, MED 2): volume AND move on finished bars, still
    # holding on a second bar, a floor in shares AND dollars in the surge bar, a
    # same-session baseline (from 09:30 never premarket bars), stricter premarket
    # thresholds (0 = derived as 2× the regular big thresholds).
    big_min_shares: float = 50_000
    big_min_dollars: float = 2_000_000
    min_regular_bars: float = 5
    pre_big_volume_x: float = 0.0
    pre_big_move_pct: float = 0.0
    # One would_trade per ticker + direction per this many minutes; later ones are
    # linked as "same move" (outcome repeat) and not counted twice (LOW 9).
    same_move_min: float = 25.0
    # One shared budget for every listener Tradier call (MED 3).
    tradier_calls_per_min: float = 45.0
    # Options-first ear (the reverse analysis): unusual near-the-money volume + premium
    # before the stock moves → an "options" item (regular hours only).
    flow_poll_s: float = 180.0
    flow_max_tickers: float = 12               # focus set: live story / news today + RQ
    flow_volume_x: float = 5.0                  # side volume delta vs its per-interval median
    flow_min_contracts: float = 200             # floor of that baseline, contracts
    flow_premium_pct: float = 15.0              # side's average mid change, %
    flow_cooldown_min: float = 20.0             # at most one options item per ticker per …
    flow_why_daily: float = 10                  # grounded "why" searches for options items / ET day
    volume_surge_x: float = 2.5                 # 1-min volume vs pre-story baseline
    move_min_pct: float = 0.4                   # price move in the verdict's direction, %
    momentum_quiet_min: float = 10.0            # volume back to baseline this long → story spent
    source_map_days: float = 7.0                # source map refresh cadence
    # Grounded (paid, Google-search) source maps: at most this many $ per ET day,
    # inside the listen cap (owner review 2026-12-22: 12 maps cost $1.61).
    source_map_budget_usd: float = 0.75
    # Tape tiers (review MED): focus names (live story / RQ / desk on-demand) every
    # tape_poll_s; the rest every tape_slow_poll_s.
    tape_slow_poll_s: float = 120.0
    # X spend caps (review MED 4). Pay-per-use bills each post delivered ($0.005) and
    # each user lookup (~$0.01, counted as 2 units). At the daily cap the stream
    # closes (state "cap") until the next ET day.
    # Stage 2 paper trades (owner, 2026-12-22): a would_trade books a debit paper trade
    # for every watching user (paper on), from options_open until the calendar's close
    # minus the gap paper_until keeps before 16:00 (15:40 → 20 min; 12:40 on a half
    # day); exits at each user's SL / TP (defaults below, % of the entry premium) or
    # 5 min before the close.
    paper: bool = True
    # A volume move the stock and the options confirmed, with no public reason found,
    # books a TEST trade in the listeners' own test ledger (never a user's account,
    # never a signal) — owner, 2026-12-24.
    paper_test_unexplained: bool = True
    # the volume watch makes one more item inside its 15-minute pause when the move
    # keeps growing (§18.34)
    pause_recheck: bool = True
    paper_until: str = "15:40"
    # The last 20 minutes (owner, 2026-12-22): from paper_until to paper_late_until only
    # the strongest calls (stock and options both back it) still open a trade. Read as
    # a gap before a normal 16:00 close too (15:50 → 10 min before the day's close).
    paper_late_until: str = "15:50"
    paper_max_spread_pct: float = 15.0          # the entry contract's (ask − bid) / mid, %
    paper_min_mid: float = 0.20                 # $ per share
    paper_mark_s: float = 30.0                  # open positions re-marked this often
    paper_sl_default_pct: float = 25.0
    paper_tp_default_pct: float = 40.0
    # Trade limits, per user (review 2026-12-22): news trades on one ticker per ET
    # day, and news trades open at once. Counted from the ledger.
    paper_max_per_ticker_day: float = 2
    paper_max_open: float = 3
    x_max_handles: float = 200                  # stream rules follow at most this many
    x_daily_post_cap: float = 2000              # ≈ $10/day
    llm: LLMSettings = LLMSettings()
    desk: DeskSettings = DeskSettings()
    trial: TrialSettings = TrialSettings()
    repos: RepoSettings = RepoSettings()
    btc: BtcSettings = BtcSettings()
    pending: PendingSettings = PendingSettings()
    promotion: PromotionSettings = PromotionSettings()


def big_thresholds(s: "ListenSettings", premarket: bool = False) -> tuple[float, float]:
    """(volume ×, move %) that make a stock confirm "big" (fires without options).
    ``premarket`` (outside the regular session) → the stricter pair."""
    vx = s.big_volume_x if s.big_volume_x > 0 else 2.0 * s.volume_surge_x
    mp = s.big_move_pct if s.big_move_pct > 0 else 2.0 * s.move_min_pct
    if premarket:
        vx = s.pre_big_volume_x if s.pre_big_volume_x > 0 else 2.0 * vx
        mp = s.pre_big_move_pct if s.pre_big_move_pct > 0 else 2.0 * mp
    return vx, mp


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
    "confirm_window_s": (30, 1800),
    "confirm_every_s": (10, 120),
    "big_volume_x": (0.0, 50.0),
    "big_move_pct": (0.0, 20.0),
    "big_min_shares": (0, 10_000_000),
    "big_min_dollars": (0, 1_000_000_000),
    "min_regular_bars": (1, 60),
    "pre_big_volume_x": (0.0, 100.0),
    "pre_big_move_pct": (0.0, 30.0),
    "same_move_min": (0, 240),
    "tradier_calls_per_min": (5, 110),
    "flow_why_daily": (0, 200),
    "flow_poll_s": (60, 1800),
    "flow_max_tickers": (1, 60),
    "flow_volume_x": (1.5, 50.0),
    "flow_min_contracts": (0, 100_000),
    "flow_premium_pct": (0.0, 500.0),
    "flow_cooldown_min": (1, 240),
    "volume_surge_x": (1.0, 20.0),
    "move_min_pct": (0.05, 10.0),
    "momentum_quiet_min": (2, 120),
    "source_map_days": (1, 60),
    "source_map_budget_usd": (0.0, 10.0),
    "tape_slow_poll_s": (60, 1800),
    "paper_max_spread_pct": (1.0, 50.0),
    "paper_min_mid": (0.01, 20.0),
    "paper_mark_s": (10, 300),
    "paper_sl_default_pct": (5.0, 90.0),
    "paper_tp_default_pct": (5.0, 500.0),
    "paper_max_per_ticker_day": (1, 20),
    "paper_max_open": (1, 50),
    "x_max_handles": (0, 1000),
    "x_daily_post_cap": (0, 100_000),
}
#: How often each polled source is read: the settings the Listeners page may change
#: ("Sources & costs"; owner, 2026-12-29). Setting → (lowest, highest) seconds. The
#: page writes its OWN row (section ``path_a_listen_pace``, {"<setting>": seconds}) —
#: the path_a_listen row is never written by the page; a value in the pace row wins
#: over the one in path_a_listen. The SEC and wire feeds had a pace fixed in code
#: (60 s, still the default); 30 s is the floor for a public feed we must not hammer.
PACE_SECTION = "path_a_listen_pace"
PACE_RANGES: dict[str, tuple[float, float]] = {
    "tape_poll_s": (60, 600),
    "tape_slow_poll_s": (60, 1800),
    "tape_quiet_poll_s": (60, 1800),
    "flow_poll_s": (60, 1800),
    "edgar_poll_s": (30, 1800),
    "wires_poll_s": (30, 1800),
    "repos.check_s": (300, 21600),
}
#: Pace settings that are not a ListenSettings field: setting → the listener it paces.
PACE_LISTENERS = {"edgar_poll_s": "edgar", "wires_poll_s": "wires"}


def parse_pace(raw: Any) -> Optional[dict[str, float]]:
    """The pace row's jsonb → {setting: seconds}, each inside its range. An unknown
    setting or a value that is not a number is left out. None = not an object (the
    caller keeps its last good row)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    out: dict[str, float] = {}
    for k, v in raw.items():
        rng = PACE_RANGES.get(k)
        if rng is None or isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        try:
            sec = float(v)                      # an absurd integer overflows here
        except (OverflowError, ValueError):
            continue
        if sec != sec:
            continue
        out[k] = float(min(max(sec, rng[0]), rng[1]))
    return out


def with_pace(s: "ListenSettings", pace: Mapping[str, float]) -> "ListenSettings":
    """``s`` with the pace row laid over it (the fields ListenSettings holds)."""
    vals: dict[str, Any] = {}
    for k, v in pace.items():
        if k == "repos.check_s":
            vals["repos"] = replace(s.repos, check_s=int(v))
        elif k in PACE_RANGES and k not in PACE_LISTENERS:
            vals[k] = float(v)
    return replace(s, **vals) if vals else s


_LLM_RANGES: dict[str, tuple[float, float]] = {
    "paid_max_price_prompt": (0.0, 50.0),
    "paid_max_price_completion": (0.0, 200.0),
    "daily_cap_usd": (0.0, 100.0),
    "free_timeout_s": (3.0, 60.0),
    "paid_timeout_s": (5.0, 120.0),
    "read_timeout_s": (2.0, 30.0),
}


_DESK_INTS: dict[str, tuple[int, int]] = {
    "min_text_chars": (0, 500),
    "min_reply_chars": (0, 1000),
    "hot_text_chars": (0, 500),
    "hot_window_min": (0, 720),
    "per_author_daily": (0, 1000),
    "parent_below_chars": (0, 500),
    "parent_daily": (0, 1000),
    "parent_per_author_daily": (0, 1000),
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
                old = [m for m in ms if m in RETIRED_FREE_MODELS]
                if old:
                    warn.append(f"llm.free_models: retired (always 429), ignored {old}")
                ms = tuple(m for m in ms if m not in RETIRED_FREE_MODELS) or d.free_models
            vals[k] = ms
        elif k in _LLM_RANGES:
            vals[k] = _num(f"llm.{k}", x, getattr(d, k), _LLM_RANGES[k], warn)
        elif k == "read_model":
            if x == "" or (isinstance(x, str) and READ_MODEL_RE.fullmatch(x)):
                vals[k] = x
            else:
                warn.append(f"llm.read_model: {x!r} is not a Gemini model name — default")
        elif k == "data_collection":
            if x in ("allow", "deny"):
                vals[k] = x
            else:
                warn.append(f"llm.data_collection: {x!r} not allow|deny — default")
        else:
            warn.append(f"llm.{k}: unknown key ignored")
    return replace(d, **vals)


OPTIONS_OPEN_RANGE = ("09:30", "11:00")
#: The window stays inside the hours Tradier's 1-min bars exist (04:00–20:00 ET), so an
#: item heard in it can always be checked on the tape — nothing is ever held overnight.
LISTEN_START_RANGE = ("04:00", "15:00")
LISTEN_END_RANGE = ("09:30", "20:00")
PAPER_UNTIL_RANGE = ("09:40", "15:50")
PAPER_LATE_RANGE = ("09:40", "15:54")      # never inside the last 5 min (the day's close-out)
MAX_EXCLUDE = 200


def _hhmm(key: str, v: Any, rng: tuple[str, str], default: str, warn: list[str]) -> str:
    from app.path_a.listen.hours import parse_hhmm
    t = parse_hhmm(v)
    lo, hi = (parse_hhmm(x) for x in rng)
    if t is None or not (lo <= t <= hi):
        warn.append(f"{key}: not an ET HH:MM in {rng[0]}–{rng[1]} ({v!r}) — {default}")
        return default
    return t.strftime("%H:%M")


def _exclude(v: Any, warn: list[str]) -> tuple[str, ...]:
    import re
    if not isinstance(v, list):
        warn.append("exclude: not a list — none excluded")
        return ()
    out: list[str] = []
    for x in v:
        t = str(x or "").strip().upper() if isinstance(x, str) else ""
        if re.match(r"^[A-Z][A-Z0-9.\-]{0,9}$", t):
            out.append(t)
        else:
            warn.append(f"exclude: {x!r} is not a ticker — ignored")
    return tuple(sorted(dict.fromkeys(out)))[:MAX_EXCLUDE]


def _options_open(v: Any, warn: list[str]) -> str:
    """ET "HH:MM" between 09:30 and 11:00 (the owner's rule, 2026-12-22: option data
    counts only from 09:33 ET — the opening auction's quotes are not prices)."""
    from app.path_a.listen.hours import parse_hhmm
    t = parse_hhmm(v)
    lo, hi = (parse_hhmm(x) for x in OPTIONS_OPEN_RANGE)
    if t is None or not (lo <= t <= hi):
        warn.append(f"options_open: not an ET HH:MM in {OPTIONS_OPEN_RANGE[0]}–"
                    f"{OPTIONS_OPEN_RANGE[1]} ({v!r}) — {DEFAULTS.options_open}")
        return DEFAULTS.options_open
    return t.strftime("%H:%M")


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


_TRIAL_BOOLS = ("enabled", "own_story", "options", "weak_reason", "alerts")
_TRIAL_INTS: dict[str, tuple[int, int]] = {
    "window_s": (0, 3600),
    "search_daily": (0, 50),
}


_REPO_NUMS: dict[str, tuple[float, float]] = {
    "check_s": (300, 21600),
    "reads_daily": (0, 500),
    "per_check": (1, 20),
    "min_materiality": (0.0, 1.0),
    "show_days": (1, 30),
}


def _repos(v: Any, warn: list[str]) -> RepoSettings:
    d = RepoSettings()
    if not isinstance(v, dict):
        warn.append("repos: not an object — repo watch off")
        return replace(d, enabled=False)
    vals: dict[str, Any] = {}
    for k, x in v.items():
        if k == "enabled":
            if isinstance(x, bool):
                vals[k] = x
            else:
                warn.append(f"repos.enabled: not a bool ({x!r}) — off")
                vals[k] = False
        elif k in _REPO_NUMS:
            n = _num(f"repos.{k}", x, getattr(d, k), _REPO_NUMS[k], warn)
            vals[k] = n if k == "min_materiality" else int(n)
        else:
            warn.append(f"repos.{k}: unknown key ignored")
    return replace(d, **vals)


_BTC_NUMS: dict[str, tuple[float, float]] = {
    "reads_daily": (0, 200),
    "check_s": (60, 3600),
    "max_age_h": (1.0, 24.0),
    "fresh_min": (5, 1440),
    "posts_daily": (0, 2000), "posts_gap_min": (1, 45), "background_days": (1, 365), "cases_daily": (0, 100), "case_min": (0.0, 1.0),
    "case_gap_min": (0, 1440), "strong_clue": (0.0, 1.0), "gather_min": (10, 1440),
    "gather_voices": (2, 20), "burst_x": (1.5, 50.0), "burst_min": (5, 240), "spent_share": (0.1, 1.0), "alarm_pct": (0.2, 20.0),
    "alarm_min": (5, 240), "alarm_gap_min": (15, 1440),
    "hold_h": (1, 240), "stop_pct": (0.2, 50.0), "trade_cost_pct": (0.0, 5.0),
    "min_materiality": (0.0, 1.0),
    "confirm_min": (5, 240),
    "move_pct": (0.05, 10.0),
    "volume_x": (1.0, 20.0),
    "volume_min": (2, 30),
    "quiet_min": (0, 1440),
}


def _btc(v: Any, warn: list[str]) -> BtcSettings:
    d = BtcSettings()
    if not isinstance(v, dict):
        warn.append("btc: not an object — Bitcoin listener off")
        return replace(d, enabled=False)
    vals: dict[str, Any] = {}
    for k, x in v.items():
        if k == "enabled":
            if isinstance(x, bool):
                vals[k] = x
            else:
                warn.append(f"btc.enabled: not a bool ({x!r}) — off")
                vals[k] = False
        elif k == "background":
            if isinstance(x, str) and len(x) <= 600:
                vals[k] = " ".join(x.split())
            else:
                warn.append("btc.background: not a text of at most 600 characters — the built-in one is used")
        elif k == "background_on":
            try:
                vals[k] = date.fromisoformat(x).isoformat()
            except (TypeError, ValueError):
                warn.append("btc.background_on: not a date (YYYY-MM-DD) — the built-in one is used")
        elif k == "x_handles":
            if isinstance(x, list) and all(isinstance(h, str) for h in x):
                vals[k] = tuple(dict.fromkeys(h.strip().lstrip("@").lower() for h in x if h.strip()))
            else:
                warn.append("btc.x_handles: not a list of names — the built-in list is used")
        elif k in _BTC_NUMS:
            n = _num(f"btc.{k}", x, getattr(d, k), _BTC_NUMS[k], warn)
            vals[k] = int(n) if isinstance(getattr(d, k), int) else float(n)
        else:
            warn.append(f"btc.{k}: unknown key ignored")
    return replace(d, **vals)


_PENDING_NUMS: dict[str, tuple[float, float]] = {
    "lookup_days": (1, 60),
    "near_days": (0, 30),
    "daily": (0, 200),
    "note_checks_daily": (0, 200),
    "notes_per_ticker": (1, 20),
}


_PROMOTION_NUMS: dict[str, tuple[float, float]] = {
    "stop_min_moves": (5, 30),
    "stop_avg_pct": (-50.0, -1.0),
}


def _promotion(v: Any, warn: list[str]) -> PromotionSettings:
    """Anything here that cannot be read puts the rule on hold (it fails to test-only),
    with a warning that names ``promotion`` — the Listeners page shows it as a fault."""
    d = PromotionSettings()
    if not isinstance(v, dict):
        warn.append("promotion: not an object — held")
        return replace(d, hold=True)
    vals: dict[str, Any] = {}
    bad = False
    for k, x in v.items():
        if k in ("auto", "hold"):
            if isinstance(x, bool):
                vals[k] = x
            else:
                warn.append(f"promotion.{k}: not a bool ({x!r}) — held")
                bad = True
        elif k in _PROMOTION_NUMS:
            before = len(warn)
            got = _num(f"promotion.{k}", x, getattr(d, k), _PROMOTION_NUMS[k], warn)
            vals[k] = int(got) if k == "stop_min_moves" else float(got)
            bad = bad or len(warn) > before
        else:
            warn.append(f"promotion.{k}: unknown key ignored")
    if bad:
        vals["hold"] = True
    return replace(d, **vals)


def _pending(v: Any, warn: list[str]) -> PendingSettings:
    d = PendingSettings()
    if not isinstance(v, dict):
        warn.append("pending: not an object — pending stories off")
        return replace(d, enabled=False)
    vals: dict[str, Any] = {}
    for k, x in v.items():
        if k == "enabled":
            if isinstance(x, bool):
                vals[k] = x
            else:
                warn.append(f"pending.enabled: not a bool ({x!r}) — off")
                vals[k] = False
        elif k in _PENDING_NUMS:
            vals[k] = int(_num(f"pending.{k}", x, getattr(d, k), _PENDING_NUMS[k], warn))
        else:
            warn.append(f"pending.{k}: unknown key ignored")
    return replace(d, **vals)


def _trial(v: Any, warn: list[str]) -> TrialSettings:
    d = TrialSettings()
    if not isinstance(v, dict):
        warn.append("trial: not an object — trial rules off")
        return replace(d, enabled=False)
    vals: dict[str, Any] = {}
    for k, x in v.items():
        if k in _TRIAL_BOOLS:
            if isinstance(x, bool):
                vals[k] = x
            else:
                warn.append(f"trial.{k}: not a bool ({x!r}) — off")
                vals[k] = False
        elif k in _TRIAL_INTS:
            vals[k] = int(_num(f"trial.{k}", x, getattr(d, k), _TRIAL_INTS[k], warn))
        else:
            warn.append(f"trial.{k}: unknown key ignored")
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
        elif k == "options_open":
            vals[k] = _options_open(v, warn)
        elif k == "listen_start":
            vals[k] = _hhmm(k, v, LISTEN_START_RANGE, DEFAULTS.listen_start, warn)
        elif k == "listen_end":
            vals[k] = _hhmm(k, v, LISTEN_END_RANGE, DEFAULTS.listen_end, warn)
        elif k == "exclude":
            vals[k] = _exclude(v, warn)
        elif k == "paper":
            if isinstance(v, bool):
                vals[k] = v
            else:
                warn.append(f"paper: not a bool ({v!r}) — paper off")
                vals[k] = False
        elif k in ("paper_test_unexplained", "pause_recheck"):
            if isinstance(v, bool):
                vals[k] = v
            else:
                warn.append(f"{k}: not a bool ({v!r}) — off")
                vals[k] = False
        elif k == "paper_until":
            vals[k] = _hhmm(k, v, PAPER_UNTIL_RANGE, DEFAULTS.paper_until, warn)
        elif k == "paper_late_until":
            vals[k] = _hhmm(k, v, PAPER_LATE_RANGE, DEFAULTS.paper_late_until, warn)
        elif k in _RANGES:
            vals[k] = _num(k, v, getattr(DEFAULTS, k), _RANGES[k], warn)
        elif k == "llm":
            vals[k] = _llm(v, warn)
        elif k == "desk":
            vals[k] = _desk(v, warn)
        elif k == "trial":
            vals[k] = _trial(v, warn)
        elif k == "repos":
            vals[k] = _repos(v, warn)
        elif k == "btc":
            vals[k] = _btc(v, warn)
        elif k == "pending":
            vals[k] = _pending(v, warn)
        elif k == "promotion":
            vals[k] = _promotion(v, warn)
        else:
            warn.append(f"{k}: unknown key ignored")
    s = replace(DEFAULTS, **vals)
    if s.listen_end <= s.listen_start:             # "HH:MM" strings order like times
        warn.append(f"listen window: end {s.listen_end} not after start {s.listen_start} — "
                    f"{DEFAULTS.listen_start}–{DEFAULTS.listen_end}")
        s = replace(s, listen_start=DEFAULTS.listen_start, listen_end=DEFAULTS.listen_end)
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
