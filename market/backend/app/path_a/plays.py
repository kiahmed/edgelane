"""Debit play selection for the move catcher (spec §5A step 5, §8.3, §8.4).

On a `go`: a short-dated, near-the-money **single long call/put** in the move's
direction — or a **debit vertical** when `playbook.play_type` says so (IV rank
already very high, or the single option's spread too wide). Liquidity gates
(bid/ask width %, open interest and volume floors) and the contract count
(`playbook.size_bucket → risk_budget_usd → contracts_for`) are applied here.

Pre-market (§8.4): for the extended-hours names a 07:30–09:30 `go` becomes a
**manual pre-market idea** priced from the prior close — shown, never filled
(paper fills at the first 09:30 quote, through `paper.py`).

The chain is passed in: raw Tradier `options_chain` rows (``option_type``,
``expiration_date``, ``strike``, ``bid``, ``ask``, ``bidsize``, ``asksize``,
``volume``, ``open_interest``, ``greeks``…), across one or more expiries. The
normalised Path B shape (``side`` instead of ``option_type``) is accepted too.

Pure: no I/O, no clock reads (`today` / `now` are passed in), no Path B imports
(§3 C1), no broker code — nothing here can trade; Path A P1 is paper only.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time
from typing import Iterable, Mapping, Optional, Sequence, Union
from zoneinfo import ZoneInfo

from app.path_a.contracts import Decision, EventType
from app.path_a.playbook import (
    PLAY_DEFAULTS, RISK_DEFAULTS, PlayType, SizeBucket, contracts_for, get_playbook,
    play_type, risk_budget_usd, should_trigger, size_bucket,
)

ET = ZoneInfo("America/New_York")
MULTIPLIER = 100

PLAYS_DEFAULTS: dict = {
    "min_dte": 1,                  # nearest expiry at least this many days out …
    "allow_0dte": False,           # … unless 0DTE is allowed (then same-day counts)
    "max_dte": 14,                 # short-dated: nothing further out than this
    "max_spread_pct": RISK_DEFAULTS["max_spread_pct"],   # a single option's play gate
    "max_vertical_spread_pct": 0.20,   # a net vertical's gate (two legs' spreads add up)
    "max_leg_spread_pct": 0.25,    # a vertical's legs may each be wider, up to this
    "min_open_interest": 100,      # per leg
    "min_volume": 0,               # per leg (0 at 09:30 is normal, so off by default)
    "min_bid": 0.05,               # a bid of nothing is not a market
    "vertical_min_width_steps": 1, # short leg at least this many strikes past the long
    "vertical_iv_rank": PLAY_DEFAULTS["vertical_iv_rank"],
    "vertical_spread_pct": PLAY_DEFAULTS["vertical_spread_pct"],
    "max_loss_per_trade_usd": RISK_DEFAULTS["max_loss_per_trade_usd"],
    "premarket_window": ("07:30", "09:30"),
}


@dataclass
class OptionLeg:
    symbol: str
    strike: float
    side: str                      # "call" | "put"
    expiration: str                # YYYY-MM-DD
    action: str                    # "buy" | "sell"
    bid: Optional[float]
    ask: Optional[float]
    bid_size: Optional[int] = None
    ask_size: Optional[int] = None
    open_interest: int = 0
    volume: int = 0
    delta: Optional[float] = None
    iv: Optional[float] = None
    ref_premium: Optional[float] = None    # last / prior close (pre-market ideas)

    @property
    def mid(self) -> Optional[float]:
        if self.bid is None or self.ask is None or self.ask <= 0:
            return None
        return (self.bid + self.ask) / 2

    @classmethod
    def from_dict(cls, d: Mapping) -> "OptionLeg":
        return cls(**{k: d.get(k) for k in cls.__dataclass_fields__ if k in d})


@dataclass
class PlayIdea:
    """One long-premium idea. Prices are per share (× 100 per contract)."""
    ticker: str
    play_type: Optional[PlayType]
    direction: str
    legs: list[OptionLeg] = field(default_factory=list)
    expiration: Optional[str] = None
    dte: Optional[int] = None
    bid: Optional[float] = None            # net: what selling the play gets now
    ask: Optional[float] = None            # net: what buying it costs now (the entry debit)
    mid: Optional[float] = None
    spread_pct: Optional[float] = None
    single_spread_pct: Optional[float] = None   # the ATM single's spread (play_type input)
    ask_size: Optional[int] = None
    max_spread_pct: Optional[float] = None      # the spread gate this play passed
    iv_rank: Optional[float] = None
    contracts: int = 0
    size_bucket: Optional[SizeBucket] = None
    budget_usd: float = 0.0
    spot: Optional[float] = None
    premarket: bool = False                # §8.4 manual pre-market idea (no fill)
    manual_only: bool = False
    trigger_price: Optional[float] = None
    reasons: list[str] = field(default_factory=list)
    skip_reason: Optional[str] = None      # set → not tradable; the reason says why

    @property
    def entry_debit(self) -> Optional[float]:
        return self.ask

    @property
    def tradable(self) -> bool:
        return self.skip_reason is None and self.contracts > 0

    def to_dict(self) -> dict:
        d = asdict(self)
        d["entry_debit"] = self.entry_debit
        return d


# ------------------------------------------------------------- chain rows ----

def _f(x) -> Optional[float]:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def _i(x) -> int:
    try:
        return int(x or 0)
    except (TypeError, ValueError):
        return 0


def row_side(row: Mapping) -> Optional[str]:
    s = row.get("option_type") or row.get("side")
    s = str(s).lower() if s else None
    return s if s in ("call", "put") else None


def row_expiration(row: Mapping) -> Optional[str]:
    e = row.get("expiration_date") or row.get("expiration")
    return str(e)[:10] if e else None


def leg_from_row(row: Mapping, action: str = "buy") -> Optional[OptionLeg]:
    side, exp, strike = row_side(row), row_expiration(row), _f(row.get("strike"))
    if side is None or exp is None or strike is None:
        return None
    g = row.get("greeks") if isinstance(row.get("greeks"), Mapping) else {}
    ref = _f(row.get("last"))
    if not ref:
        ref = _f(row.get("prevclose")) or _f(row.get("close"))
    return OptionLeg(
        symbol=str(row.get("symbol") or ""), strike=strike, side=side, expiration=exp,
        action=action, bid=_f(row.get("bid")), ask=_f(row.get("ask")),
        bid_size=_i(row.get("bidsize")) if row.get("bidsize") is not None else None,
        ask_size=_i(row.get("asksize")) if row.get("asksize") is not None else None,
        open_interest=_i(row.get("open_interest")), volume=_i(row.get("volume")),
        delta=_f(g.get("delta")), iv=_f(g.get("mid_iv")), ref_premium=ref)


def spread_pct(bid: Optional[float], ask: Optional[float]) -> Optional[float]:
    """(ask − bid) / mid; None without a two-sided quote."""
    if bid is None or ask is None or bid < 0 or ask <= 0 or ask < bid:
        return None
    mid = (bid + ask) / 2
    return (ask - bid) / mid if mid > 0 else None


def dte(expiration: str, today: date) -> Optional[int]:
    try:
        return (date.fromisoformat(expiration[:10]) - today).days
    except ValueError:
        return None


def pick_expiration(chain: Sequence[Mapping], today: date,
                    settings: Optional[dict] = None) -> Optional[str]:
    """Nearest expiry with DTE ≥ min_dte (0 when 0DTE is allowed) and ≤ max_dte."""
    s = {**PLAYS_DEFAULTS, **(settings or {})}
    floor = 0 if s["allow_0dte"] else max(1, int(s["min_dte"]))
    for e in sorted({e for e in (row_expiration(r) for r in chain) if e}):
        d = dte(e, today)
        if d is not None and floor <= d <= s["max_dte"]:
            return e
    return None


def _side_legs(chain: Sequence[Mapping], expiration: str, side: str) -> list[OptionLeg]:
    legs = [leg_from_row(r) for r in chain
            if row_expiration(r) == expiration and row_side(r) == side]
    return sorted((lg for lg in legs if lg is not None), key=lambda lg: lg.strike)


def near_the_money(legs: Sequence[OptionLeg], spot: float, side: str) -> Optional[OptionLeg]:
    """Strike nearest spot; a tie goes to the out-of-the-money one (cheaper)."""
    if not legs:
        return None

    def key(lg: OptionLeg):
        otm = lg.strike > spot if side == "call" else lg.strike < spot
        return (abs(lg.strike - spot), 0 if otm else 1)
    return min(legs, key=key)


def leg_gate(leg: OptionLeg, settings: Optional[dict] = None,
             max_spread: Optional[float] = None) -> Optional[str]:
    """Liquidity gate for one leg → None when it passes, else the reason."""
    s = {**PLAYS_DEFAULTS, **(settings or {})}
    name = leg.symbol or f"{leg.strike:g}{leg.side[0].upper()}"
    sp = spread_pct(leg.bid, leg.ask)
    if sp is None or leg.bid is None or leg.bid < s["min_bid"]:
        return f"{name}: no two-sided market (bid {leg.bid}, ask {leg.ask})"
    lim = s["max_spread_pct"] if max_spread is None else max_spread
    if sp > lim:
        return f"{name}: spread {sp:.1%} > {lim:.0%}"
    if leg.open_interest < s["min_open_interest"]:
        return f"{name}: OI {leg.open_interest} < {s['min_open_interest']}"
    if leg.volume < s["min_volume"]:
        return f"{name}: volume {leg.volume} < {s['min_volume']}"
    return None


def net_quote(legs: Sequence[Union[OptionLeg, Mapping]],
              leg_quotes: Optional[Mapping[str, tuple]] = None
              ) -> Optional[tuple[float, float]]:
    """Net (bid, ask) of a play from its legs: a buy leg adds (bid, ask), a sell
    leg subtracts (ask, bid) — a debit vertical's bid = long.bid − short.ask, ask =
    long.ask − short.bid. `leg_quotes` {symbol: (bid, ask)} overrides the legs'
    own quotes (live updates). None when any leg lacks a two-sided quote."""
    if not legs:
        return None
    nb = na = 0.0
    for lg in legs:
        if isinstance(lg, Mapping):
            lg = OptionLeg.from_dict(lg)
        q = leg_quotes.get(lg.symbol) if leg_quotes else None
        bid, ask = (_f(q[0]), _f(q[1])) if q else (lg.bid, lg.ask)
        if bid is None or ask is None or bid < 0 or ask <= 0 or ask < bid:
            return None
        if lg.action == "sell":
            nb -= ask
            na -= bid
        else:
            nb += bid
            na += ask
    return round(nb, 4), round(na, 4)


# ------------------------------------------------------------------ picker ----

def _vertical_short(legs: Sequence[OptionLeg], long_leg: OptionLeg, spot: float,
                    direction: str, expected_move_pct: float, steps: int
                    ) -> Optional[OptionLeg]:
    """Short leg nearest the projected target (spot × (1 ± expected move)), at
    least `steps` strikes past the long leg in the move's direction."""
    if direction == "up":
        beyond = [lg for lg in legs if lg.strike > long_leg.strike]
        target = spot * (1 + abs(expected_move_pct) / 100)
    else:
        beyond = sorted((lg for lg in legs if lg.strike < long_leg.strike),
                        key=lambda lg: -lg.strike)
        target = spot * (1 - abs(expected_move_pct) / 100)
    if len(beyond) < steps:
        return None
    return min(beyond[steps - 1:],
               key=lambda lg: (abs(lg.strike - target), abs(lg.strike - long_leg.strike)))


def _skip(idea: PlayIdea, why: str) -> PlayIdea:
    idea.skip_reason = why
    idea.reasons.append(f"skip: {why}")
    return idea


def pick_play(decision: Decision, chain: Sequence[Mapping], spot: float, *,
              today: date, event_type: EventType = EventType.OTHER,
              iv_rank: Optional[float] = None, rel_volume: Optional[float] = None,
              atr_pct: Optional[float] = None,
              max_loss_per_trade_usd: Optional[float] = None,
              check_trigger: bool = True, settings: Optional[dict] = None,
              playbook_overrides: Optional[Mapping] = None) -> Optional[PlayIdea]:
    """The long-premium play for a decision (§8.3). None when there is no
    direction; otherwise a PlayIdea, with `skip_reason` set when a gate fails
    (trigger rule, no expiry, liquidity, debit too rich for the budget)."""
    s = {**PLAYS_DEFAULTS, **(settings or {})}
    direction = decision.direction
    if direction not in ("up", "down"):
        return None
    side = "call" if direction == "up" else "put"
    idea = PlayIdea(ticker=decision.ticker, play_type=None, direction=direction,
                    iv_rank=iv_rank, spot=spot)
    if check_trigger:
        ok, why = should_trigger(decision, event_type, playbook_overrides)
        if not ok:
            return _skip(idea, why)
    if not spot or spot <= 0:
        return _skip(idea, "no spot price")
    exp = pick_expiration(chain, today, s)
    if exp is None:
        floor = 0 if s["allow_0dte"] else max(1, int(s["min_dte"]))
        return _skip(idea, f"no expiry between {floor} and {s['max_dte']} DTE")
    idea.expiration, idea.dte = exp, dte(exp, today)
    legs = _side_legs(chain, exp, side)
    atm = near_the_money(legs, spot, side)
    if atm is None:
        return _skip(idea, f"no {side}s listed for {exp}")
    idea.single_spread_pct = spread_pct(atm.bid, atm.ask)
    pt = play_type(direction, iv_rank,
                   idea.single_spread_pct if idea.single_spread_pct is not None else float("inf"),
                   {"vertical_iv_rank": s["vertical_iv_rank"],
                    "vertical_spread_pct": s["vertical_spread_pct"]})
    idea.play_type = pt
    if pt in ("long_call", "long_put"):
        why = leg_gate(atm, s)
        if why:
            return _skip(idea, why)
        idea.legs = [atm]
        idea.reasons.append(f"single {side} {atm.strike:g} {exp} ({idea.dte} DTE), "
                            f"spread {idea.single_spread_pct:.1%}")
    else:
        short_lg = _vertical_short(legs, atm, spot, direction, decision.expected_move_pct,
                                   max(1, int(s["vertical_min_width_steps"])))
        if short_lg is None:
            return _skip(idea, "no strike to sell for the vertical")
        short_lg.action = "sell"
        for lg in (atm, short_lg):
            why = leg_gate(lg, s, max_spread=s["max_leg_spread_pct"])
            if why:
                return _skip(idea, why)
        idea.legs = [atm, short_lg]
        because = (f"IV rank {iv_rank:.0f}" if iv_rank is not None
                   and iv_rank >= s["vertical_iv_rank"]
                   else "single spread too wide")
        idea.reasons.append(f"debit {side} vertical {atm.strike:g}/{short_lg.strike:g} "
                            f"{exp} ({idea.dte} DTE; {because})")
    nq = net_quote(idea.legs)
    if nq is None:
        return _skip(idea, "no net quote")
    idea.bid, idea.ask = nq
    idea.mid = round((nq[0] + nq[1]) / 2, 4)
    if idea.ask <= 0:
        return _skip(idea, "net debit ≤ 0")
    idea.spread_pct = spread_pct(max(nq[0], 0.0), nq[1])
    gate = s["max_spread_pct"] if len(idea.legs) == 1 else s["max_vertical_spread_pct"]
    idea.max_spread_pct = gate
    if idea.spread_pct is None or idea.spread_pct > gate:
        shown = "n/a" if idea.spread_pct is None else f"{idea.spread_pct:.1%}"
        return _skip(idea, f"play spread {shown} > {gate:.0%}")
    if len(idea.legs) == 2:
        width = abs(idea.legs[1].strike - idea.legs[0].strike)
        if idea.ask >= width:
            return _skip(idea, f"debit {idea.ask:.2f} ≥ width {width:g}")
    sizes = [lg.ask_size if lg.action == "buy" else lg.bid_size for lg in idea.legs]
    idea.ask_size = None if any(x is None for x in sizes) else min(sizes)
    bucket = size_bucket(event_type, decision.expected_move_pct, rel_volume, atr_pct,
                         overrides=playbook_overrides)
    cap = (max_loss_per_trade_usd if max_loss_per_trade_usd is not None
           else s["max_loss_per_trade_usd"])
    idea.size_bucket = bucket
    idea.budget_usd = risk_budget_usd(bucket, cap)
    idea.contracts = contracts_for(idea.budget_usd, idea.ask, MULTIPLIER)
    if idea.contracts <= 0:
        return _skip(idea, f"debit ${idea.ask * MULTIPLIER:,.0f}/contract > "
                           f"{bucket} budget ${idea.budget_usd:,.0f}")
    idea.reasons.append(f"{idea.contracts} × ${idea.ask:.2f} ({bucket} bucket, "
                        f"budget ${idea.budget_usd:,.0f})")
    return idea


# -------------------------------------------------------------- pre-market ----

def _hhmm(x: Union[str, time]) -> time:
    if isinstance(x, time):
        return x
    h, m = str(x).split(":")
    return time(int(h), int(m))


def parse_tickers(tickers: Union[str, Iterable[str], None]) -> set[str]:
    if tickers is None:
        return set()
    if isinstance(tickers, str):
        tickers = tickers.split(",")
    return {t.strip().upper() for t in tickers if t and t.strip()}


def in_premarket_window(now: datetime, settings: Optional[dict] = None) -> bool:
    s = {**PLAYS_DEFAULTS, **(settings or {})}
    lo, hi = (_hhmm(x) for x in s["premarket_window"])
    t = now.astimezone(ET).time() if now.tzinfo else now.time()
    return lo <= t < hi


def premarket_idea(decision: Decision, chain_prev_close: Sequence[Mapping],
                   prev_close: float, *, today: date, now: datetime,
                   extended_hours_tickers: Union[str, Iterable[str], None],
                   event_type: EventType = EventType.OTHER,
                   trigger_price: Optional[float] = None,
                   iv_rank: Optional[float] = None, rel_volume: Optional[float] = None,
                   atr_pct: Optional[float] = None,
                   max_loss_per_trade_usd: Optional[float] = None,
                   settings: Optional[dict] = None,
                   playbook_overrides: Optional[Mapping] = None) -> Optional[PlayIdea]:
    """§8.4: a manual pre-market idea for the extended-hours names, 07:30–09:30 ET.

    Strikes are picked around the stock's pre-market price (`trigger_price`,
    else the prior close) from the prior close's chain, priced at each leg's
    prior-close premium (`last`, else its mid). Those quotes are stale by
    definition, so the spread/volume gates are skipped (OI still applies) and the
    idea is flagged manual-only: no fill here — paper fills at the first 09:30
    quote. None when the ticker isn't eligible or it's outside the window.
    """
    if decision.ticker.upper() not in parse_tickers(extended_hours_tickers):
        return None
    if not in_premarket_window(now, settings):
        return None
    if prev_close is None or prev_close <= 0:
        return None
    s = {**PLAYS_DEFAULTS, **(settings or {})}
    loose = {**s, "max_spread_pct": 10.0, "max_leg_spread_pct": 10.0,
             "max_vertical_spread_pct": 10.0, "min_bid": 0.0,
             "min_volume": 0, "vertical_spread_pct": 10.0}
    rows = []
    for r in chain_prev_close:
        lg = leg_from_row(r)
        if lg is None:
            continue
        ref = lg.ref_premium or lg.mid
        if not ref:
            continue
        rr = dict(r)
        rr["bid"] = rr["ask"] = round(ref, 4)      # one price: the prior close
        rows.append(rr)
    spot = trigger_price if trigger_price and trigger_price > 0 else prev_close
    idea = pick_play(decision, rows, spot, today=today, event_type=event_type,
                     iv_rank=iv_rank, rel_volume=rel_volume, atr_pct=atr_pct,
                     max_loss_per_trade_usd=max_loss_per_trade_usd, settings=loose,
                     playbook_overrides=playbook_overrides)
    if idea is None:
        return None
    if not get_playbook(event_type, playbook_overrides).allow_premarket:
        idea.skip_reason = idea.skip_reason or f"{event_type.value}: no pre-market ideas"
    idea.premarket = True
    idea.manual_only = True
    idea.trigger_price = spot
    idea.spread_pct = None              # stale: no live market to judge
    idea.max_spread_pct = (s["max_spread_pct"] if len(idea.legs) <= 1
                           else s["max_vertical_spread_pct"])   # for the 09:30 fill
    idea.reasons.insert(0, f"pre-market idea (manual, no fill): strikes and premiums from "
                           f"the prior close {prev_close:g}; stock trigger {spot:g}")
    return idea
