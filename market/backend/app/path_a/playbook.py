"""Pre-set playbooks, pre-trade risk checks and the exits simulator (spec §5C, §8.3, §16 D4).

"Pre-set playbooks, not discretion" (§5C row 4): per event type a trigger rule,
the play type (long premium in the move's direction), a size bucket and the
default exits. Pre-trade risk checks (§5C row 7) are pure functions that return
pass/fail plus a reason. `simulate_exits` replays a premium path through the
take-profit ladder / runner trail / stop / max hold and returns the realised
P&L — grading uses it (§10, R31 "graded on captured gain").

Nothing here places, prices or sizes a real order; P0 is offline (§13).
Pure: no I/O, no clock reads, no Path B imports (§3 C1).
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Callable, Literal, Mapping, Optional, Sequence, Union

from app.path_a.contracts import Decision, Direction, EventType, ExitPlan

SizeBucket = Literal["small", "medium", "violent"]
PlayType = Literal["long_call", "long_put", "debit_call_vertical", "debit_put_vertical"]


@dataclass(frozen=True)
class Playbook:
    """One event type's pre-set rules (§5C row 4)."""
    event_type: EventType
    enabled: bool = True              # False = never trade this type (e.g. no news)
    min_conviction: int = 70          # on top of state == "go"
    catalyst_factor: float = 1.0      # how violent this type runs (size bucket)
    max_hold_min: int = 60            # hard max hold, per type (§8.3)
    allow_premarket: bool = True      # may be flagged pre-market eligible (§8.4)


def _pb(et: EventType, factor: float, hold: int, *, conv: int = 70,
        enabled: bool = True) -> Playbook:
    return Playbook(et, enabled=enabled, min_conviction=conv,
                    catalyst_factor=factor, max_hold_min=hold)


# Conservative defaults; tuned on graded results (§16 D4). Max holds follow the
# reaction profiles' impulse length with room for a runner.
DEFAULT_PLAYBOOKS: dict[EventType, Playbook] = {
    p.event_type: p for p in (
        _pb(EventType.EARNINGS, 1.5, 90),
        _pb(EventType.GUIDANCE, 1.3, 90),
        _pb(EventType.ANALYST, 0.8, 30, conv=75),
        _pb(EventType.MNA, 2.0, 120),
        _pb(EventType.REGULATORY, 1.5, 60),
        _pb(EventType.CONTRACT, 1.0, 45),
        _pb(EventType.PRODUCT, 1.0, 45),
        _pb(EventType.EXEC_CHANGE, 0.9, 30, conv=75),
        _pb(EventType.LEGAL, 1.0, 45),
        _pb(EventType.OFFERING, 1.2, 60),
        _pb(EventType.BUYBACK, 0.7, 30, conv=75),
        _pb(EventType.INDEX, 1.0, 60),
        _pb(EventType.MACRO, 0.8, 45, conv=80),
        _pb(EventType.KEY_PERSON, 1.0, 20, conv=75),
        _pb(EventType.OTHER, 0.8, 30, conv=80),
        _pb(EventType.NONE, 0.5, 15, enabled=False),   # no findable news → no chase
    )
}

PLAY_DEFAULTS = {
    "vertical_iv_rank": 80.0,          # IV rank at/above this → debit vertical (§8.3)
    "vertical_spread_pct": 0.10,       # single-option spread wider than this → vertical
    "bucket_medium": 1.0,              # violence index thresholds (size bucket)
    "bucket_violent": 2.0,
    "bucket_risk_frac": {"small": 0.5, "medium": 0.75, "violent": 1.0},
}


def get_playbook(event_type: EventType,
                 overrides: Optional[Mapping[EventType, Mapping]] = None) -> Playbook:
    """The playbook for a type, with optional per-type field overrides (settings)."""
    pb = DEFAULT_PLAYBOOKS.get(event_type, DEFAULT_PLAYBOOKS[EventType.OTHER])
    if overrides and event_type in overrides:
        pb = replace(pb, **dict(overrides[event_type]))
    return pb


def exit_plan_for(event_type: EventType, base: Optional[ExitPlan] = None,
                  overrides: Optional[Mapping[EventType, Mapping]] = None) -> ExitPlan:
    """D4 defaults (½ at +50 %, ¼ at +100 %, 30 % runner trail, −35 % stop) with
    the event type's max hold (§8.3 "hard max hold set per event type")."""
    plan = base or ExitPlan()
    return replace(plan, tp_ladder=list(plan.tp_ladder),
                   max_hold_min=get_playbook(event_type, overrides).max_hold_min)


def should_trigger(decision: Decision, event_type: EventType,
                   overrides: Optional[Mapping[EventType, Mapping]] = None
                   ) -> tuple[bool, str]:
    """Trigger rule (§5C row 4, §8.2): `go`, a real direction, the type enabled,
    conviction at the type's floor. No case-by-case judgment."""
    pb = get_playbook(event_type, overrides)
    if not pb.enabled:
        return False, f"{event_type.value}: playbook disabled (no chase)"
    if decision.state != "go":
        return False, f"state {decision.state}, not go"
    if decision.direction not in ("up", "down"):
        return False, "no direction"
    if decision.conviction < pb.min_conviction:
        return False, f"conviction {decision.conviction} < {pb.min_conviction} for {event_type.value}"
    return True, f"{event_type.value} go at {decision.conviction}"


def play_type(direction: Direction, iv_rank: Optional[float] = None,
              single_spread_pct: Optional[float] = None,
              settings: Optional[dict] = None) -> Optional[PlayType]:
    """Long premium in the move's direction (§8.3): a single call/put, or a debit
    vertical when IV is already very high or the single option's spread is too
    wide. None when there is no direction."""
    s = {**PLAY_DEFAULTS, **(settings or {})}
    if direction not in ("up", "down"):
        return None
    vertical = ((iv_rank is not None and iv_rank >= s["vertical_iv_rank"])
                or (single_spread_pct is not None
                    and single_spread_pct > s["vertical_spread_pct"]))
    if direction == "up":
        return "debit_call_vertical" if vertical else "long_call"
    return "debit_put_vertical" if vertical else "long_put"


def size_bucket(event_type: EventType, expected_move_pct: float,
                rel_volume: Optional[float], atr_pct: Optional[float],
                settings: Optional[dict] = None,
                overrides: Optional[Mapping[EventType, Mapping]] = None) -> SizeBucket:
    """small / medium / violent from catalyst type × relative volume × ATR (§8.1).

    violence = (|expected move| ÷ ATR%) × catalyst factor × clip(rel_volume/3, ½, 2).
    Unknown ATR → the move counts as one ATR; unknown volume → neutral (1).
    """
    s = {**PLAY_DEFAULTS, **(settings or {})}
    atr_units = abs(expected_move_pct) / atr_pct if atr_pct and atr_pct > 0 else 1.0
    vol = 1.0 if rel_volume is None else min(2.0, max(0.5, rel_volume / 3.0))
    v = atr_units * get_playbook(event_type, overrides).catalyst_factor * vol
    if v >= s["bucket_violent"]:
        return "violent"
    if v >= s["bucket_medium"]:
        return "medium"
    return "small"


def risk_budget_usd(bucket: SizeBucket, max_loss_per_trade_usd: float,
                    settings: Optional[dict] = None) -> float:
    """Dollars at risk for a bucket: a fraction of the per-trade max loss."""
    s = {**PLAY_DEFAULTS, **(settings or {})}
    return round(max_loss_per_trade_usd * s["bucket_risk_frac"][bucket], 2)


def contracts_for(budget_usd: float, premium: float, multiplier: int = 100) -> int:
    """Whole contracts whose full debit fits the budget (long premium: debit = max loss)."""
    if premium <= 0 or budget_usd <= 0:
        return 0
    return int(budget_usd // (premium * multiplier))


# ------------------------------------------------------- pre-trade checks ----

@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    reason: str


RISK_DEFAULTS = {
    "max_spread_pct": 0.10,            # (ask − bid) / mid
    "min_quote_size": 1,               # contracts shown at the ask, × order size
    "max_loss_per_trade_usd": 500.0,
    "max_open_trades": 3,
    "max_trades_per_ticker_day": 2,
    "daily_loss_limit_usd": 1000.0,
    "binary_blackout_min": 30,         # extra margin past the max hold
}


def check_spread(bid: Optional[float], ask: Optional[float],
                 max_spread_pct: float = RISK_DEFAULTS["max_spread_pct"]) -> CheckResult:
    """Liquidity: skip when the option spread is blown out (§5C row 7, §17)."""
    if bid is None or ask is None or bid <= 0 or ask <= 0 or ask < bid:
        return CheckResult("spread", False, f"no two-sided quote (bid {bid}, ask {ask})")
    mid = (bid + ask) / 2
    w = (ask - bid) / mid
    ok = w <= max_spread_pct
    return CheckResult("spread", ok, f"spread {w:.1%} {'≤' if ok else '>'} {max_spread_pct:.0%}")


def check_quote_size(ask_size: Optional[int], contracts: int,
                     min_mult: int = RISK_DEFAULTS["min_quote_size"]) -> CheckResult:
    """Liquidity: enough size at the ask for the order."""
    if contracts <= 0:
        return CheckResult("quote_size", False, "order of 0 contracts")
    if ask_size is None:
        return CheckResult("quote_size", False, "ask size unknown")
    ok = ask_size >= contracts * min_mult
    return CheckResult("quote_size", ok, f"ask size {ask_size} vs order {contracts}")


def check_max_loss(premium: float, contracts: int,
                   max_loss_usd: float = RISK_DEFAULTS["max_loss_per_trade_usd"],
                   multiplier: int = 100) -> CheckResult:
    """Max loss per trade: the full debit (long premium can go to zero)."""
    debit = premium * contracts * multiplier
    ok = 0 < debit <= max_loss_usd
    return CheckResult("max_loss", ok, f"debit ${debit:,.0f} vs cap ${max_loss_usd:,.0f}")


def check_open_trades(open_count: int,
                      max_open: int = RISK_DEFAULTS["max_open_trades"]) -> CheckResult:
    ok = open_count < max_open
    return CheckResult("open_trades", ok, f"{open_count} open, max {max_open}")


def check_ticker_day(trades_today: int,
                     max_per_day: int = RISK_DEFAULTS["max_trades_per_ticker_day"]) -> CheckResult:
    ok = trades_today < max_per_day
    return CheckResult("ticker_day", ok, f"{trades_today} today on this ticker, max {max_per_day}")


def check_daily_loss(pnl_today_usd: float,
                     limit_usd: float = RISK_DEFAULTS["daily_loss_limit_usd"]) -> CheckResult:
    """Daily loss limit on realised + open P&L (negative = loss)."""
    ok = pnl_today_usd > -abs(limit_usd)
    return CheckResult("daily_loss", ok, f"P&L today ${pnl_today_usd:,.0f}, limit −${abs(limit_usd):,.0f}")


def check_binary_event(now: datetime, events: Sequence[tuple[datetime, str]],
                       max_hold_min: int,
                       blackout_min: int = RISK_DEFAULTS["binary_blackout_min"]) -> CheckResult:
    """No new trade into a scheduled binary event (earnings, FDA date, FOMC…):
    fail when one falls between now and now + max hold + blackout."""
    end = now + timedelta(minutes=max_hold_min + blackout_min)
    for when, label in events:
        try:
            inside = now <= when <= end
        except TypeError:
            return CheckResult("binary_event", False, f"event time not comparable: {label}")
        if inside:
            mins = (when - now).total_seconds() / 60
            return CheckResult("binary_event", False, f"{label} in {mins:.0f} min")
    return CheckResult("binary_event", True, "no scheduled binary event in the hold window")


def pretrade_checks(*, bid: Optional[float], ask: Optional[float], ask_size: Optional[int],
                    contracts: int, open_count: int, trades_today_ticker: int,
                    pnl_today_usd: float, now: datetime,
                    events: Sequence[tuple[datetime, str]], max_hold_min: int,
                    limits: Optional[dict] = None) -> list[CheckResult]:
    """All §5C pre-trade checks; the trade may go only if every one passed."""
    lim = {**RISK_DEFAULTS, **(limits or {})}
    premium = ask if ask is not None else 0.0
    return [
        check_spread(bid, ask, lim["max_spread_pct"]),
        check_quote_size(ask_size, contracts, lim["min_quote_size"]),
        check_max_loss(premium, contracts, lim["max_loss_per_trade_usd"]),
        check_open_trades(open_count, lim["max_open_trades"]),
        check_ticker_day(trades_today_ticker, lim["max_trades_per_ticker_day"]),
        check_daily_loss(pnl_today_usd, lim["daily_loss_limit_usd"]),
        check_binary_event(now, events, max_hold_min, lim["binary_blackout_min"]),
    ]


def all_passed(results: Sequence[CheckResult]) -> tuple[bool, list[str]]:
    """(ok, failure reasons)."""
    fails = [f"{r.name}: {r.reason}" for r in results if not r.passed]
    return not fails, fails


# --------------------------------------------------------- exit simulator ----

@dataclass(frozen=True)
class Fill:
    minute: float
    price: float
    fraction: float               # of the original position
    reason: str                   # tp1 | tp2 | … | stop | trail | no_runner | max_hold | not_validated | hard_exit | end_of_path


@dataclass
class ExitResult:
    fills: list[Fill] = field(default_factory=list)
    realised_pct: float = 0.0     # P&L on the debit, e.g. 0.42 = +42 %
    realised_usd: float = 0.0
    max_gain_pct: float = 0.0     # best premium on the path vs entry
    captured_ratio: Optional[float] = None   # realised ÷ max gain (None if no gain was there)
    exit_minute: Optional[float] = None


def path_from_ts(entry_ts: datetime, points: Sequence[tuple[datetime, float]]
                 ) -> list[tuple[float, float]]:
    """[(ts, premium)] → [(minutes since entry, premium)], sorted, pre-entry dropped."""
    out = [((ts - entry_ts).total_seconds() / 60.0, p) for ts, p in points]
    return sorted((m, p) for m, p in out if m >= 0)


def simulate_exits(path: Sequence[tuple[float, float]], entry_premium: float,
                   plan: Optional[ExitPlan] = None, *,
                   keep_runner: Union[bool, Callable[[float], bool]] = True,
                   validate_within_min: Optional[float] = None,
                   validate_min_gain: float = 0.0,
                   hard_exit_min: Optional[float] = None,
                   contracts: int = 1, multiplier: int = 100) -> ExitResult:
    """Replay a premium path through the exits (§8.3, §16 D4) → realised P&L.

    `path` = [(minutes since entry, premium)], in time order. Per point, in order:
    1. stop — gain ≤ stop_pct: everything left is sold at the observed price
       (a gap through the stop fills worse, which is the honest case);
    2. take-profit ladder — each rung (gain, fraction of the original) fills once,
       at its limit price entry × (1 + gain);
    3. runner — once every rung has filled the rest is the runner: kept while
       `keep_runner` (bool, or f(minute) → bool: projection still trend day and
       tape agrees) on a trailing stop of `runner_trail_pct` off its peak;
       otherwise sold at once ("no_runner");
    4. validation — if `validate_within_min` is set and the premium never reached
       entry × (1 + validate_min_gain) by then, cut ("not_validated");
    5. max hold / hard exit (15:55) — everything left at the observed price.
    Anything still open when the path ends is marked at the last price.
    """
    plan = plan or ExitPlan()
    res = ExitResult()
    if entry_premium <= 0 or not path:
        return res
    rungs = sorted(plan.tp_ladder)
    filled = [False] * len(rungs)
    left = 1.0
    runner_peak: Optional[float] = None
    validated = validate_within_min is None
    best = entry_premium

    def sell(minute: float, price: float, frac: float, why: str) -> None:
        nonlocal left
        frac = min(frac, left)
        if frac <= 1e-12:
            return
        res.fills.append(Fill(minute, round(price, 4), round(frac, 6), why))
        left -= frac
        res.exit_minute = minute

    for minute, prem in path:
        if left <= 1e-12:
            break
        best = max(best, prem)
        gain = prem / entry_premium - 1.0
        if not validated and (gain >= validate_min_gain if validate_min_gain > 0
                              else gain > 0):
            validated = True
        if gain <= plan.stop_pct:
            sell(minute, prem, left, "stop")
            break
        for i, (g, frac) in enumerate(rungs):
            if not filled[i] and gain >= g:
                filled[i] = True
                sell(minute, entry_premium * (1 + g), frac, f"tp{i + 1}")
        if all(filled) and left > 1e-12:
            keep = keep_runner(minute) if callable(keep_runner) else keep_runner
            if not keep:
                sell(minute, prem, left, "no_runner")
                break
            runner_peak = prem if runner_peak is None else max(runner_peak, prem)
            if prem <= runner_peak * (1 - plan.runner_trail_pct):
                sell(minute, prem, left, "trail")
                break
        if not validated and validate_within_min is not None and minute >= validate_within_min:
            sell(minute, prem, left, "not_validated")
            break
        if hard_exit_min is not None and minute >= hard_exit_min:
            sell(minute, prem, left, "hard_exit")
            break
        if minute >= plan.max_hold_min:
            sell(minute, prem, left, "max_hold")
            break
    if left > 1e-12:
        m, p = path[-1]
        sell(m, p, left, "end_of_path")

    res.realised_pct = round(sum(f.fraction * (f.price / entry_premium - 1.0)
                                 for f in res.fills), 6)
    res.realised_usd = round(res.realised_pct * entry_premium * multiplier * contracts, 2)
    res.max_gain_pct = round(best / entry_premium - 1.0, 6)
    res.captured_ratio = (round(res.realised_pct / res.max_gain_pct, 4)
                          if res.max_gain_pct > 0 else None)
    return res
