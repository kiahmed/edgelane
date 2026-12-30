"""Path A's paper trading, booked into the shared per-user Simmer paper account
(spec §5A steps 5–7, §5C risk/TCA rows, §8.3; owner decision 2026-12-21: one
paper account per user takes every trade).

Simulated fills only — nothing here can reach a broker (§3 C2/C7, §13 P1). The
only way out is `app.simmer_paper.open_trade` / `close_trade` (origin
"watchlist"); a live copy, if a user has one, is Path B's business.

- **Open** at the first tradable quote: buys fill at the **ask** (never better
  than the NBBO), only while the spread is sane and the ask hasn't run past the
  idea's mid by more than the slippage cap ("never chase", §5C execution row).
  One Path A position = one ExitEngine; it books one shared row (1 contract,
  `entry_price` = the fill) for **each user who holds the ticker on their
  watchlist** (`users_for(ticker)`, injected). Users whose paper is off, or whose
  slot is already open, are skipped by `open_trade` (it returns None).
- **Exits**, applied incrementally on every premium update by `ExitEngine`, a
  step-by-step mirror of `playbook.simulate_exits` (same rules, same order, same
  numbers — tested on the same paths): stop → take-profit ladder → runner (kept
  only while the caller says the projection is `trend_day` *and* the tape agrees)
  on a trailing stop → momentum-fade exit hook → "no premium validation within N
  minutes → cut" → hard exit at session close − 5 min (15:55; the loop passes
  the half-day close) → max hold per event type.
- Partial TP rungs are tracked here only. The shared rows are closed **once**,
  when the position is fully out, at the contract-weighted average of every exit
  fill, so the shared P&L is the ladder's P&L (to the cent the shared account
  rounds prices to). Path B's 15:55 backstop closes anything still open.
- Exits are marked on the **bid** by default (what a sell would get), so the
  spread is paid honestly; TP rungs fill at their limit price, as in the simulator.
- P&L on the debit, captured vs max available, and TCA timestamps (news,
  detection, decision, fill, exit; slippage vs mid) for grading (§10).

`pa_paper_trades` (through an injected `PaperStore`, intake's `store.PathAStore`;
None = nothing persisted) is Path A's exit-state ledger: one row per position,
keyed by the first user's shared trade id, the other users' ids alongside, so a
restart picks the exits up where they were. There is no Path A cash balance any
more (the shared account holds the money; nothing gates on cash here).
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Awaitable, Callable, Mapping, Optional, Protocol, Sequence
from zoneinfo import ZoneInfo

from app.path_a.contracts import Decision, EventType, ExitPlan
from app.path_a.playbook import ExitResult, Fill
from app.path_a.plays import OptionLeg, PlayIdea, spread_pct

log = logging.getLogger("edgelane.path_a.paper")

ET = ZoneInfo("America/New_York")
MULTIPLIER = 100
EPS = 1e-12
REGULAR_OPEN = time(9, 30)
ORIGIN = "watchlist"                  # the only origin Path A books under

PAPER_DEFAULTS: dict = {
    "account_key": "path_a",          # pa_paper_trades.account_key (the ledger's partition)
    "max_entry_spread_pct": 0.10,     # wait while the spread is blown out (idea's own gate wins)
    "max_slippage_pct": 0.10,         # ask may be at most this much above the idea's mid
    "open_window_min": 10.0,          # no tradable quote within this → the idea expires
    "validate_within_min": 5.0,       # premium must expand within this, else cut (§5A step 6)
    "validate_min_gain": 0.0,         # … by more than this (0 = any gain over entry)
    "flatten_before_close_min": 5.0,  # 15:55 on a normal day
    "exit_mark": "bid",               # "bid" (honest) | "mid"
    "fee_per_contract_usd": 0.65,     # per contract per leg, each side (Path A's own net P&L)
    "persist_every_s": 60.0,          # premium-path writes between fills are throttled
}

# Path A play type → shared-account structure (all debit: long premium only)
STRUCTURES: dict[str, str] = {
    "long_call": "buy_call", "long_put": "buy_put",
    "debit_call_vertical": "buy_bull_call", "debit_put_vertical": "buy_bear_put",
}


class PaperStore(Protocol):
    """What paper needs from intake's store (pa_paper_trades only). Writes
    return False on failure and never raise; loads return []."""

    async def upsert_paper_trade(self, row: dict) -> bool: ...
    async def load_open_paper_trades(self, account_key: str) -> list[dict]: ...


class PaperBook(Protocol):
    """The shared per-user paper account — `app.simmer_paper`'s two booking calls."""

    async def open_trade(self, user_id: str, symbol: str, **kw: Any) -> Optional[dict]: ...
    async def close_trade(self, trade_id: str, exit_price: float, **kw: Any) -> bool: ...


class SharedBook:
    """Default PaperBook: `app.simmer_paper` (imported lazily, by name — the
    isolation guard allows exactly open_trade / close_trade / PaperRefused)."""

    async def open_trade(self, user_id: str, symbol: str, **kw: Any) -> Optional[dict]:
        from app.simmer_paper import open_trade
        return await open_trade(user_id, symbol, **kw)

    async def close_trade(self, trade_id: str, exit_price: float, **kw: Any) -> bool:
        from app.simmer_paper import close_trade
        return await close_trade(trade_id, exit_price, **kw)


def structure_for(idea: PlayIdea) -> Optional[tuple[str, Optional[float], float]]:
    """(structure, short_strike, long_strike) for the shared account, or None.
    The bought leg is the long strike; a vertical's sold leg the short one."""
    buys = [lg for lg in idea.legs if lg.action == "buy"]
    sells = [lg for lg in idea.legs if lg.action == "sell"]
    if len(buys) != 1 or len(sells) > 1:
        return None
    st = STRUCTURES.get(str(idea.play_type or ""))
    if st is None:                                       # infer from the legs
        call = buys[0].side == "call"
        st = (("buy_bull_call" if call else "buy_bear_put") if sells
              else ("buy_call" if call else "buy_put"))
    if (st in ("buy_bull_call", "buy_bear_put")) != bool(sells):
        return None
    side = "call" if st in ("buy_call", "buy_bull_call") else "put"
    if any(lg.side != side for lg in idea.legs):
        return None
    return st, (float(sells[0].strike) if sells else None), float(buys[0].strike)


def shared_reason(reason: Optional[str]) -> str:
    """ExitEngine reason → the shared account's exit_reason vocabulary."""
    if reason == "stop":
        return "stop"
    if reason and (reason.startswith("tp") or reason in ("trail", "no_runner")):
        return "target"
    if reason == "hard_exit":
        return "close"
    return "exit"


def average_exit(fills: Sequence[Fill]) -> Optional[float]:
    """Contract-weighted average price of all exit fills (fractions of the position)."""
    tot = sum(f.fraction for f in fills)
    if tot <= EPS:
        return None
    return sum(f.price * f.fraction for f in fills) / tot


# ------------------------------------------------------------ exit engine ----

@dataclass
class ExitEngine:
    """`playbook.simulate_exits`, one premium point at a time.

    Feeding a path point by point through `step` and calling `finish()` at the
    end gives the same fills and `result()` as `simulate_exits` on that path
    (with `keep_runner` evaluated at each point, and no fade signal).
    """
    entry_premium: float
    plan: ExitPlan
    validate_within_min: Optional[float] = None
    validate_min_gain: float = 0.0
    hard_exit_min: Optional[float] = None
    contracts: int = 1
    multiplier: int = MULTIPLIER
    filled: list[bool] = field(default_factory=list)
    left: float = 1.0
    runner_peak: Optional[float] = None
    validated: bool = False
    best: float = 0.0
    fills: list[Fill] = field(default_factory=list)
    exit_minute: Optional[float] = None
    last: Optional[tuple[float, float]] = None      # last (minute, premium) seen

    def __post_init__(self) -> None:
        self.rungs = sorted(self.plan.tp_ladder)
        if not self.filled:
            self.filled = [False] * len(self.rungs)
        if not self.best:
            self.best = self.entry_premium
        if self.validate_within_min is None:
            self.validated = True

    @property
    def done(self) -> bool:
        return self.left <= EPS

    def _sell(self, minute: float, price: float, frac: float, why: str, out: list) -> None:
        frac = min(frac, self.left)
        if frac <= EPS:
            return
        f = Fill(minute, round(price, 4), round(frac, 6), why)
        self.fills.append(f)
        out.append(f)
        self.left -= frac
        self.exit_minute = minute

    def step(self, minute: float, prem: float, *, keep_runner: bool = True,
             fading: bool = False) -> list[Fill]:
        """Apply one premium point; return the fills it caused."""
        out: list[Fill] = []
        if self.done or self.entry_premium <= 0:
            return out
        plan = self.plan
        self.last = (minute, prem)
        self.best = max(self.best, prem)
        gain = prem / self.entry_premium - 1.0
        if not self.validated and (gain >= self.validate_min_gain
                                   if self.validate_min_gain > 0 else gain > 0):
            self.validated = True
        if gain <= plan.stop_pct:
            self._sell(minute, prem, self.left, "stop", out)
            return out
        for i, (g, frac) in enumerate(self.rungs):
            if not self.filled[i] and gain >= g:
                self.filled[i] = True
                self._sell(minute, self.entry_premium * (1 + g), frac, f"tp{i + 1}", out)
        if all(self.filled) and not self.done:
            if not keep_runner:
                self._sell(minute, prem, self.left, "no_runner", out)
                return out
            self.runner_peak = prem if self.runner_peak is None else max(self.runner_peak, prem)
            if prem <= self.runner_peak * (1 - plan.runner_trail_pct):
                self._sell(minute, prem, self.left, "trail", out)
                return out
        if fading and not self.done:                       # momentum-fade exit hook
            self._sell(minute, prem, self.left, "fade", out)
            return out
        if (not self.validated and self.validate_within_min is not None
                and minute >= self.validate_within_min):
            self._sell(minute, prem, self.left, "not_validated", out)
            return out
        if self.hard_exit_min is not None and minute >= self.hard_exit_min:
            self._sell(minute, prem, self.left, "hard_exit", out)
            return out
        if minute >= plan.max_hold_min:
            self._sell(minute, prem, self.left, "max_hold", out)
        return out

    def finish(self, minute: Optional[float] = None, prem: Optional[float] = None,
               reason: str = "end_of_path") -> list[Fill]:
        """Close whatever is left at (minute, prem), default the last point seen."""
        out: list[Fill] = []
        if self.done:
            return out
        if minute is None or prem is None:
            if self.last is None:
                return out
            minute, prem = self.last
        self._sell(minute, prem, self.left, reason, out)
        return out

    def result(self) -> ExitResult:
        res = ExitResult(fills=list(self.fills), exit_minute=self.exit_minute)
        if self.entry_premium <= 0:
            return res
        res.realised_pct = round(sum(f.fraction * (f.price / self.entry_premium - 1.0)
                                     for f in self.fills), 6)
        res.realised_usd = round(res.realised_pct * self.entry_premium * self.multiplier
                                 * self.contracts, 2)
        res.max_gain_pct = round(self.best / self.entry_premium - 1.0, 6)
        res.captured_ratio = (round(res.realised_pct / res.max_gain_pct, 4)
                              if res.max_gain_pct > 0 else None)
        return res

    # persistence
    def to_state(self) -> dict:
        return {"filled": list(self.filled), "left": self.left,
                "runner_peak": self.runner_peak, "validated": self.validated,
                "best": self.best, "exit_minute": self.exit_minute,
                "last": list(self.last) if self.last else None,
                "validate_within_min": self.validate_within_min,
                "validate_min_gain": self.validate_min_gain,
                "hard_exit_min": self.hard_exit_min,
                "fills": [asdict(f) for f in self.fills]}

    @classmethod
    def from_state(cls, state: Mapping, entry_premium: float, plan: ExitPlan,
                   contracts: int) -> "ExitEngine":
        eng = cls(entry_premium, plan,
                  validate_within_min=state.get("validate_within_min"),
                  validate_min_gain=float(state.get("validate_min_gain") or 0.0),
                  hard_exit_min=state.get("hard_exit_min"), contracts=contracts)
        eng.filled = list(state.get("filled") or eng.filled)
        eng.left = float(state.get("left", 1.0))
        eng.runner_peak = state.get("runner_peak")
        eng.validated = bool(state.get("validated", eng.validated))
        eng.best = float(state.get("best") or entry_premium)
        eng.exit_minute = state.get("exit_minute")
        last = state.get("last")
        eng.last = (float(last[0]), float(last[1])) if last else None
        eng.fills = [Fill(**f) for f in state.get("fills") or []]
        return eng


def run_path(path: Sequence[tuple[float, float]], entry_premium: float,
             plan: Optional[ExitPlan] = None, *,
             keep_runner=True, validate_within_min: Optional[float] = None,
             validate_min_gain: float = 0.0, hard_exit_min: Optional[float] = None,
             contracts: int = 1) -> ExitResult:
    """Drive an ExitEngine over a whole path — the incremental twin of
    `simulate_exits` (same signature), used by the parity tests."""
    eng = ExitEngine(entry_premium, plan or ExitPlan(), validate_within_min,
                     validate_min_gain, hard_exit_min, contracts)
    if entry_premium <= 0 or not path:
        return ExitResult()
    for m, p in path:
        if eng.done:
            break
        keep = keep_runner(m) if callable(keep_runner) else keep_runner
        eng.step(m, p, keep_runner=keep)
    eng.finish(*path[-1])
    return eng.result()


# ------------------------------------------------------------ paper trade ----

def _iso(x: Optional[datetime]) -> Optional[str]:
    return x.isoformat() if isinstance(x, datetime) else x


def _dt(x) -> Optional[datetime]:
    if x is None or isinstance(x, datetime):
        return x
    return datetime.fromisoformat(str(x).replace("Z", "+00:00"))


def trading_day(ts: datetime) -> date:
    return ts.astimezone(ET).date() if ts.tzinfo else ts.date()


@dataclass
class PaperTrade:
    """One Path A position. `trade_id` = the first user's shared trade id;
    `shared` = {user_id: shared trade id} for every user it was booked for."""
    trade_id: str
    account_key: str
    ticker: str
    play_type: Optional[str]
    direction: str
    legs: list[OptionLeg]
    contracts: int                        # 1: the shared account books 1 contract per user
    entry_premium: float                  # the fill (the ask, to the cent)
    entry_mid: Optional[float]
    entry_bid: Optional[float]
    opened_at: datetime
    session_close: Optional[datetime]
    plan: ExitPlan
    engine: ExitEngine
    event_type: str = EventType.OTHER.value
    decision: dict = field(default_factory=dict)
    tca: dict = field(default_factory=dict)
    shadow: bool = True
    status: str = "open"                  # open | closed
    closed_at: Optional[datetime] = None
    exit_reason: Optional[str] = None
    premium_path: list[tuple[datetime, float]] = field(default_factory=list)
    realised_pct: float = 0.0
    realised_usd: float = 0.0             # gross, same as simulate_exits
    fees_usd: float = 0.0
    net_usd: float = 0.0                  # realised_usd − fees
    max_gain_pct: float = 0.0             # best premium while held (simulator's number)
    captured_ratio: Optional[float] = None
    max_available_pct: float = 0.0        # best premium seen at all, also after the exit
    trading_day: Optional[date] = None
    structure: Optional[str] = None       # shared-account structure (buy_call …)
    shared: dict[str, str] = field(default_factory=dict)          # user_id → shared trade id
    shared_exit_price: Optional[float] = None                     # avg exit sent to close_trade
    shared_closed: dict[str, bool] = field(default_factory=dict)  # shared id → close_trade said True
    last_persist: Optional[datetime] = None

    @property
    def is_open(self) -> bool:
        return self.status == "open"

    def minute(self, ts: datetime) -> float:
        return (ts - self.opened_at).total_seconds() / 60.0

    def open_pnl_usd(self) -> float:
        """Gross P&L of an open trade: partial fills booked + the rest marked at
        the last premium seen (at entry when none yet)."""
        if not self.is_open:
            return self.realised_usd
        e = self.entry_premium
        booked = sum(f.fraction * (f.price - e) for f in self.engine.fills)
        last = self.engine.last[1] if self.engine.last else e
        return round((booked + self.engine.left * (last - e)) * MULTIPLIER * self.contracts, 2)

    def to_row(self) -> dict:
        return {
            "trade_id": self.trade_id, "account_key": self.account_key,
            "ticker": self.ticker, "status": self.status, "play_type": self.play_type,
            "direction": self.direction, "legs": [asdict(lg) for lg in self.legs],
            "contracts": self.contracts, "entry_premium": self.entry_premium,
            "entry_mid": self.entry_mid, "entry_bid": self.entry_bid,
            "opened_at": _iso(self.opened_at), "closed_at": _iso(self.closed_at),
            "session_close": _iso(self.session_close),
            "exit_reason": self.exit_reason,
            "fills": [asdict(f) for f in self.engine.fills],
            "realised_pct": self.realised_pct, "realised_usd": self.realised_usd,
            "fees_usd": self.fees_usd, "net_usd": self.net_usd,
            "max_gain_pct": self.max_gain_pct, "captured_ratio": self.captured_ratio,
            "max_available_pct": self.max_available_pct,
            "event_type": self.event_type, "decision": self.decision,
            "tca": {k: _iso(v) for k, v in self.tca.items()},
            "premium_path": [[_iso(t), p] for t, p in self.premium_path],
            "exit_state": {**self.engine.to_state(), "plan": asdict(self.plan)},
            "shadow": self.shadow,
            "trading_day": self.trading_day.isoformat() if self.trading_day else None,
            # not pa_paper_trades columns → the store files them under `detail`
            "structure": self.structure, "shared": dict(self.shared),
            "shared_exit_price": self.shared_exit_price,
            "shared_closed": dict(self.shared_closed),
        }

    @classmethod
    def from_row(cls, row: Mapping) -> "PaperTrade":
        st = dict(row.get("exit_state") or {})
        p = st.pop("plan", None) or {}
        plan = ExitPlan(tp_ladder=[tuple(x) for x in p.get("tp_ladder", ExitPlan().tp_ladder)],
                        runner_trail_pct=p.get("runner_trail_pct", 0.30),
                        stop_pct=p.get("stop_pct", -0.35),
                        max_hold_min=p.get("max_hold_min", 60))
        entry = float(row["entry_premium"])
        contracts = int(row.get("contracts") or 0)
        td = row.get("trading_day")
        detail = row.get("detail") if isinstance(row.get("detail"), Mapping) else {}

        def x(k):                         # a key the store may have put under detail
            return row[k] if k in row else detail.get(k)

        t = cls(
            trade_id=str(row["trade_id"]), account_key=str(row.get("account_key") or "path_a"),
            ticker=str(row["ticker"]), play_type=row.get("play_type"),
            direction=str(x("direction") or ""),
            legs=[OptionLeg.from_dict(lg) for lg in row.get("legs") or []],
            contracts=contracts, entry_premium=entry, entry_mid=row.get("entry_mid"),
            entry_bid=x("entry_bid"), opened_at=_dt(row["opened_at"]),
            session_close=_dt(row.get("session_close")), plan=plan,
            engine=ExitEngine.from_state(st, entry, plan, contracts),
            event_type=str(row.get("event_type") or EventType.OTHER.value),
            decision=dict(row.get("decision") or {}),
            tca={k: (_dt(v) if k.endswith("_at") else v)
                 for k, v in (row.get("tca") or {}).items()},
            shadow=bool(row.get("shadow", True)), status=str(row.get("status") or "open"),
            closed_at=_dt(row.get("closed_at")), exit_reason=row.get("exit_reason"),
            premium_path=[(_dt(a), float(b)) for a, b in row.get("premium_path") or []],
            realised_pct=float(row.get("realised_pct") or 0.0),
            realised_usd=float(row.get("realised_usd") or 0.0),
            fees_usd=float(x("fees_usd") or 0.0),
            net_usd=float(x("net_usd") or 0.0),
            max_gain_pct=float(row.get("max_gain_pct") or 0.0),
            captured_ratio=row.get("captured_ratio"),
            max_available_pct=float(row.get("max_available_pct") or 0.0),
            trading_day=date.fromisoformat(td) if isinstance(td, str) else td,
            structure=x("structure"),
            shared={str(k): str(v) for k, v in (x("shared") or {}).items()},
            shared_exit_price=x("shared_exit_price"),
            shared_closed={str(k): bool(v) for k, v in (x("shared_closed") or {}).items()},
        )
        return t


# ---------------------------------------------------------------- account ----

UsersFor = Callable[[str], Awaitable[Sequence[str]]]


class PaperAccount:
    """Path A's paper book over the shared per-user account. One instance per
    process; the loop drives it.

    `users_for(ticker)` → the user ids holding that ticker on their watchlist
    (injected by the wiring; [] / None / raising all mean "nobody"). `book` is
    the shared account (default `SharedBook` = app.simmer_paper; tests inject a
    fake)."""

    def __init__(self, store: Optional[PaperStore] = None, account_key: Optional[str] = None,
                 settings: Optional[dict] = None, *, users_for: Optional[UsersFor] = None,
                 book: Optional[PaperBook] = None, origin: str = ORIGIN):
        self.s = {**PAPER_DEFAULTS, **(settings or {})}
        # what the rows in the users' paper accounts are booked under: "watchlist" for
        # news trades; the confirmed-move book passes "move" (paper only, §18.35)
        self.origin = origin
        self.store = store
        self.account_key = account_key or self.s["account_key"]
        self.users_for = users_for
        self.book: PaperBook = book if book is not None else SharedBook()
        self.trades: dict[str, PaperTrade] = {}
        self.last_reject: Optional[str] = None
        self.store_errors = 0
        self.book_errors = 0
        self._unsaved: set[str] = set()           # trade ids whose last save failed

    # ---- persistence
    async def load(self, replace_open: bool = False) -> bool:
        """Restore open positions from pa_paper_trades (after a restart).

        ``replace_open``: the ledger's open set becomes the in-memory one (positions
        another lease holder closed meanwhile are dropped). Only on a read that is
        known to have succeeded (``store.open_paper_trades`` → a list, None on
        failure); a failed read keeps memory as it is. Returns False when the ledger
        read failed (the caller retries), True otherwise."""
        if self.store is None:
            return True
        if replace_open and hasattr(self.store, "open_paper_trades"):
            rows = await self.store.open_paper_trades(self.account_key)
            if rows is None:
                self.store_errors += 1
                return False
            # (a trade whose last save failed is not in the ledger as memory has it:
            # memory's version stays and ``retry_unsaved`` writes it)
            for tid in [k for k, t in self.trades.items()
                        if t.is_open and k not in self._unsaved]:
                del self.trades[tid]
        else:
            fn = getattr(self.store, "open_paper_trades", None)
            rows = (await fn(self.account_key) if fn is not None
                    else await self.store.load_open_paper_trades(self.account_key))
            if rows is None:
                self.store_errors += 1
                return False
        for row in rows:
            try:
                t = PaperTrade.from_row(row)
            except (KeyError, TypeError, ValueError):
                self.store_errors += 1
                continue
            if t.trade_id in self._unsaved:
                continue                          # the ledger's copy is the stale one
            self.trades[t.trade_id] = t
        return True

    async def _save_trade(self, t: PaperTrade, ts: datetime) -> None:
        t.last_persist = ts
        if self.store is None:
            return
        if not await self.store.upsert_paper_trade(t.to_row()):
            self.store_errors += 1
            self._unsaved.add(t.trade_id)         # retried by ``retry_unsaved``
        else:
            self._unsaved.discard(t.trade_id)

    async def retry_unsaved(self, ts: datetime) -> int:
        """Write again every trade whose last ledger save failed (open or closed) —
        the ledger is what a restart restores from and what the trade limits count.
        → how many are still unsaved."""
        for tid in list(self._unsaved):
            t = self.trades.get(tid)
            if t is None:
                self._unsaved.discard(tid)
            else:
                await self._save_trade(t, ts)
        return len(self._unsaved)

    @property
    def unsaved(self) -> int:
        """Trades whose last ledger save failed — in memory, not (or stale) in the ledger."""
        return len(self._unsaved)

    # ---- queries (for playbook.pretrade_checks)
    def open_trades(self) -> list[PaperTrade]:
        return [t for t in self.trades.values() if t.is_open]

    def open_count(self) -> int:
        return len(self.open_trades())

    def trades_today(self, ticker: str, day: date) -> int:
        return sum(1 for t in self.trades.values()
                   if t.ticker == ticker and t.trading_day == day)

    def pnl_today(self, day: date) -> float:
        """Net realised + open (marked at the last premium seen) for the day, per
        position (one contract — what each user's shared row books)."""
        tot = 0.0
        for t in self.trades.values():
            if t.trading_day != day:
                continue
            tot += t.net_usd if not t.is_open else t.open_pnl_usd() - t.fees_usd
        return round(tot, 2)

    def get(self, trade_id: str) -> Optional[PaperTrade]:
        return self.trades.get(trade_id)

    # ---- open
    def _reject(self, why: str) -> None:
        self.last_reject = why
        return None

    def _fees(self, legs: int, contracts: int) -> float:
        return round(float(self.s["fee_per_contract_usd"]) * legs * contracts, 2)

    async def _users(self, ticker: str) -> list[str]:
        if self.users_for is None:
            return []
        try:
            got = await self.users_for(ticker)
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a paper: watchlist users for %s unavailable: %s",
                        ticker, type(e).__name__)
            return []
        out: list[str] = []
        for u in got or []:
            if u and str(u) not in out:
                out.append(str(u))
        return out

    async def open(self, idea: PlayIdea, decision: Decision, *, bid: Optional[float],
                   ask: Optional[float], ts: datetime, plan: ExitPlan,
                   session_close: datetime, tca: Optional[Mapping[str, Any]] = None,
                   shadow: bool = True, event_type: Optional[EventType] = None,
                   users: Optional[Sequence[str]] = None,
                   group: Optional[str] = None) -> Optional[PaperTrade]:
        """Paper-fill `idea` at this (net) quote into the shared account of every
        user holding the ticker (`users`, else `users_for(ticker)`), or return
        None (reason in `last_reject`) — not tradable yet, or never (the loop
        decides whether to retry on the next quote).

        ``group`` (the listeners' per-user exits): users sharing one exit plan form a
        group; one position per ticker per group (default: one per ticker)."""
        s = self.s
        self.last_reject = None
        if idea is None or idea.contracts <= 0 or not idea.legs:
            return self._reject("no tradable idea")
        if idea.skip_reason:
            return self._reject(f"idea skipped: {idea.skip_reason}")
        if ts.tzinfo is None or session_close.tzinfo is None:
            return self._reject("timestamps must be tz-aware")
        local = ts.astimezone(ET)
        if local.time() < REGULAR_OPEN:
            return self._reject("options trade from 09:30 ET")
        cutoff = session_close - timedelta(minutes=float(s["flatten_before_close_min"]))
        if ts >= cutoff:
            return self._reject("past the end-of-day cutoff")
        start = decision.ts
        open_930 = datetime.combine(local.date(), REGULAR_OPEN, tzinfo=ET)
        if start < open_930:
            start = open_930                      # pre-market idea → window starts at 09:30
        if (ts - start).total_seconds() / 60.0 > float(s["open_window_min"]):
            return self._reject(f"no tradable quote within {s['open_window_min']:g} min — idea expired")
        if any(t.ticker == idea.ticker and t.tca.get("group") == group
               for t in self.open_trades()):
            return self._reject(f"already a paper trade open on {idea.ticker}")
        shape_ = structure_for(idea)
        if shape_ is None:
            return self._reject(f"no shared-account structure for {idea.play_type} "
                                f"({len(idea.legs)} legs)")
        structure, short_k, long_k = shape_
        sp = spread_pct(bid if bid is not None and bid >= 0 else None, ask)
        if sp is None:
            return self._reject(f"no two-sided quote (bid {bid}, ask {ask})")
        gate = float(idea.max_spread_pct if idea.max_spread_pct is not None
                     else s["max_entry_spread_pct"])
        if sp > gate:
            return self._reject(f"spread {sp:.1%} blown out (> {gate:.0%})")
        ref_mid = idea.mid if idea.mid and not idea.premarket else None
        if ref_mid and ask > ref_mid * (1 + float(s["max_slippage_pct"])):
            return self._reject(f"ask {ask:.2f} past the chase cap "
                                f"({ref_mid:.2f} + {s['max_slippage_pct']:.0%})")
        fill = round(float(ask), 2)               # buys fill at the ask — never better
        if fill <= 0:                             # (to the cent, as the shared row books it)
            return self._reject(f"ask {ask} rounds to nothing")
        who = [str(u) for u in users if u] if users is not None else await self._users(idea.ticker)
        if not who:
            return self._reject(f"no watchlist user holds {idea.ticker}")
        shared = await self._book_open(who, idea, decision, structure, short_k, long_k,
                                       fill, ts)
        if not shared:
            return self._reject(self.last_reject or
                                f"no shared paper row booked for {idea.ticker} "
                                f"(paper off, or slot already open, for all {len(who)} user(s))")
        self.last_reject = None
        contracts = 1                              # the shared account books 1 lot per user
        mid = (bid + ask) / 2
        hard = (cutoff - ts).total_seconds() / 60.0
        vw = s["validate_within_min"]             # None = no "not validated" cut
        engine = ExitEngine(fill, plan, float(vw) if vw is not None else None,
                            float(s["validate_min_gain"]), hard, contracts)
        t_info = {k: _dt(v) for k, v in dict(tca or {}).items()}
        t_info.setdefault("decided_at", decision.ts)
        t_info["filled_at"] = ts
        t_info["slippage_vs_mid"] = round((fill - mid) / mid, 6) if mid > 0 else None
        t_info["slippage_usd"] = round((fill - mid) * MULTIPLIER * contracts, 2)
        t_info["sized_contracts"] = idea.contracts         # what the risk budget would have bought
        t_info["users_booked"] = len(shared)
        if group is not None:
            t_info["group"] = group
        for k in ("news_at", "detected_at", "decided_at"):
            if isinstance(t_info.get(k), datetime):
                t_info[f"{k[:-3]}_to_fill_s"] = round((ts - t_info[k]).total_seconds(), 1)
        et = event_type.value if isinstance(event_type, EventType) else (event_type or "other")
        d = asdict(decision)
        d["ts"] = _iso(decision.ts)
        fees = self._fees(len(idea.legs), contracts)
        trade = PaperTrade(
            trade_id=next(iter(shared.values())), account_key=self.account_key,
            ticker=idea.ticker, play_type=idea.play_type, direction=idea.direction,
            legs=[OptionLeg(**asdict(lg)) for lg in idea.legs], contracts=contracts,
            entry_premium=fill, entry_mid=round(mid, 4), entry_bid=bid, opened_at=ts,
            session_close=session_close, plan=plan, engine=engine, event_type=et,
            decision=d, tca=t_info, shadow=shadow, premium_path=[],
            fees_usd=fees, net_usd=-fees, trading_day=trading_day(ts),
            structure=structure, shared=shared)
        self.trades[trade.trade_id] = trade
        await self._save_trade(trade, ts)
        return trade

    async def _book_open(self, users: Sequence[str], idea: PlayIdea, decision: Decision,
                         structure: str, short_k: Optional[float], long_k: float,
                         fill: float, ts: datetime) -> dict[str, str]:
        """One shared row per user; {user_id: shared trade id} of those booked."""
        out: dict[str, str] = {}
        for u in users:
            try:
                row = await self.book.open_trade(
                    u, idea.ticker, origin=self.origin, structure=structure,
                    expiration=str(idea.expiration or idea.legs[0].expiration),
                    entry_price=fill, short_strike=short_k, long_strike=long_k,
                    spot=idea.spot, confidence=decision.conviction,
                    session_date=trading_day(ts).isoformat())
            except ValueError as e:                # PaperRefused: same input for everyone
                self.last_reject = f"shared account refused: {e}"
                log.warning("path_a paper: %s %s refused: %s", idea.ticker, structure, e)
                break
            except Exception as e:                                # noqa: BLE001
                self.book_errors += 1
                log.warning("path_a paper: open %s for a user failed: %s",
                            idea.ticker, type(e).__name__)
                continue
            if row and row.get("id") is not None:
                out[u] = str(row["id"])
        return out

    async def _book_close(self, t: PaperTrade) -> None:
        """Close every shared row of `t` once, at the contract-weighted average
        exit. False from close_trade = already closed (Path B's 15:55 backstop)
        or a failed write — either way the backstop has it; not retried."""
        avg = average_exit(t.engine.fills)
        if avg is None or not t.shared:
            return
        t.shared_exit_price = round(avg, 4)
        reason = shared_reason(t.engine.fills[-1].reason if t.engine.fills else None)
        for sid in t.shared.values():
            if t.shared_closed.get(sid):
                continue
            try:
                ok = bool(await self.book.close_trade(sid, avg, reason=reason))
            except Exception as e:                                # noqa: BLE001
                self.book_errors += 1
                log.warning("path_a paper: close %s (%s) failed: %s", t.ticker, sid,
                            type(e).__name__)
                ok = False
            t.shared_closed[sid] = ok
        if not all(t.shared_closed.get(sid) for sid in t.shared.values()):
            log.info("path_a paper: %s — %d of %d shared row(s) not closed here "
                     "(already closed, or left to the 15:55 backstop)", t.ticker,
                     sum(1 for sid in t.shared.values() if not t.shared_closed.get(sid)),
                     len(t.shared))

    # ---- premium updates
    def _mark(self, bid: Optional[float], ask: Optional[float]) -> Optional[float]:
        if bid is None or bid < 0:
            return None
        if self.s["exit_mark"] == "mid":
            if ask is None or ask < bid:
                return None
            return (bid + ask) / 2
        return float(bid)

    async def _book(self, t: PaperTrade, fills: Sequence[Fill], ts: datetime) -> None:
        if t.engine.done and t.is_open:
            res = t.engine.result()
            t.status = "closed"
            t.closed_at = ts
            t.exit_reason = t.engine.fills[-1].reason if t.engine.fills else None
            t.realised_pct, t.realised_usd = res.realised_pct, res.realised_usd
            t.max_gain_pct, t.captured_ratio = res.max_gain_pct, res.captured_ratio
            t.fees_usd = round(t.fees_usd + self._fees(len(t.legs), t.contracts), 2)
            t.net_usd = round(t.realised_usd - t.fees_usd, 2)
            t.max_available_pct = max(t.max_available_pct, res.max_gain_pct)
            t.tca["exited_at"] = ts
            t.tca["hold_min"] = round(t.minute(ts), 2)
            await self._book_close(t)
            await self._save_trade(t, ts)
        elif fills:
            await self._save_trade(t, ts)         # a TP rung: exit state moved

    async def on_premium(self, trade_id: str, *, ts: datetime, bid: Optional[float],
                         ask: Optional[float], keep_runner: bool,
                         fading: bool = False) -> Optional[PaperTrade]:
        """Apply the ExitPlan to one (net) premium update. `keep_runner` = the
        projection is still trend_day AND the tape agrees; `fading` = the
        momentum-fade signal. A closed trade only records the premium (max gain
        available after the exit, for captured-vs-available grading)."""
        t = self.trades.get(trade_id)
        if t is None:
            return None
        prem = self._mark(bid, ask)
        minute = t.minute(ts)
        if prem is None or minute < 0:
            return t
        if not t.is_open:
            if t.entry_premium > 0:
                t.max_available_pct = max(t.max_available_pct, prem / t.entry_premium - 1.0)
            return t
        t.premium_path.append((ts, round(prem, 4)))
        fills = t.engine.step(minute, prem, keep_runner=keep_runner, fading=fading)
        t.max_available_pct = max(t.max_available_pct, t.engine.best / t.entry_premium - 1.0)
        await self._book(t, fills, ts)
        if t.is_open and not fills and (
                t.last_persist is None
                or (ts - t.last_persist).total_seconds() >= float(self.s["persist_every_s"])):
            await self._save_trade(t, ts)
        return t

    async def close(self, trade_id: str, ts: datetime, reason: str = "manual",
                    bid: Optional[float] = None, ask: Optional[float] = None
                    ) -> Optional[PaperTrade]:
        """Close one trade now, at this quote or else the last premium seen."""
        t = self.trades.get(trade_id)
        if t is None or not t.is_open:
            return t
        prem = self._mark(bid, ask)
        if prem is not None:
            t.premium_path.append((ts, round(prem, 4)))
            t.engine.best = max(t.engine.best, prem)
            fills = t.engine.finish(t.minute(ts), prem, reason)
        elif t.engine.last is not None:
            fills = t.engine.finish(t.minute(ts), t.engine.last[1], reason)
        else:
            # never got a premium update: mark at the entry bid (what a sell gets)
            fills = t.engine.finish(t.minute(ts), float(t.entry_bid or 0.0), reason)
        await self._book(t, fills, ts)
        return t

    async def close_all(self, ts: datetime, reason: str = "hard_exit",
                        marks: Optional[Mapping[str, tuple]] = None) -> list[PaperTrade]:
        """Everything out (15:55 / early close − 5 / kill switch). `marks` =
        {trade_id: (bid, ask)}; without one a trade exits at its last premium."""
        out = []
        for t in list(self.open_trades()):
            q = (marks or {}).get(t.trade_id)
            out.append(await self.close(t.trade_id, ts, reason,
                                        *(q if q else (None, None))))
        return out
