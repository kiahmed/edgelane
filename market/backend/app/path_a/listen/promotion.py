"""The bar a test rule is judged by — counted, recorded and shown (spec §18.35, part a).

One rule is judged: *a move the stock and the options both confirmed, with no strong
news behind it* — the trades of the two test ledgers ``listen_test`` (no reason found)
and ``listen_trial_weak_reason`` (a reason found but rated too minor).

This module **records and shows. It can book nothing and alert nobody**: there is no
trader and no alert sender in it, only a database client and the admin's inbox. What a
rule that passed does with its state is part (c): the analyst's ``move_signal`` step
asks the service (``move_live``) at each item whether the state shown here is live, and
only then books a paper trade for every watching user (origin "move" — paper only).

How it is counted (the weekly replay, ``tools/path_a_relate.py``, uses these same
functions):

- a *move* is the test-ledger trades of one ticker and direction opened within
  ``same_move_min`` of each other (the volume watch looks again after its pause, and a
  move can book in both ledgers). It is counted once: its first closed trade with a
  saved net result — after the spread and the fees, in percent of the premium paid;
- a *block* is counted moves in the order they closed. It is *complete* as soon as it
  has at least 30 moves from at least 10 trading days and 8 tickers — until then it goes
  on filling, so a block may hold more than 30 when moves come fast (30 moves in a few
  days are "not complete yet", never "failed"). A complete block passes when its average
  is above zero and at least half of its moves were profitable;
- the rule is *promoted* when ``required`` blocks in a row pass — two to begin with.
  Every failed block and every pull-back raises ``required`` by one (once per event), up
  to four, and it never comes down;
- a promoted rule is *pulled back* at a day's end when the moves opened since promotion
  number ``stop_min_moves`` or more and average ``stop_avg_pct`` or worse. That ends the
  block being filled where it stands: one row, recorded as failed with the moves it has.

Every verdict is one row of ``pa_promotions``, unique on (rule, block number): a count
that runs twice cannot judge twice. The rows are the record; the state is read from the
last one. A read that fails records nothing.
"""
from __future__ import annotations

import asyncio
import json
import logging
import statistics
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

log = logging.getLogger("edgelane.path_a.listen")
ET = ZoneInfo("America/New_York")

TABLE = "pa_promotions"
TRADES = "pa_paper_trades"
RULE = "confirmed_move"
LEDGERS = ("listen_test", "listen_trial_weak_reason")
BLOCK = 30                         # a block is complete with at least this many moves …
MIN_DAYS = 10                      # … from at least this many trading days
MIN_TICKERS = 8                    # … and this many tickers
MAX_ROWS = 20000                   # more stored rows than this is a fault, not a cut
START_REQUIRED = 2                 # blocks in a row to be promoted, to begin with
MAX_REQUIRED = 4                   # … and at most, after failures
RUN_EVERY_S = 1800.0               # the count is made again this often (database only)
SETTLE_MIN = 10                    # a day is judged this long after its close
LAST_SHOWN = 5

EVENTS = ("passed", "failed", "promoted", "pulled_back")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _dt(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _js(v: Any) -> dict:
    if isinstance(v, dict):
        return v
    if isinstance(v, str):
        try:
            got = json.loads(v)
            return got if isinstance(got, dict) else {}
        except ValueError:
            return {}
    return {}


# ------------------------------------------------------------- one trade, one move --

def net_pct(t: Mapping) -> Optional[float]:
    """A closed test trade's result AFTER the spread and the fees, in percent of the
    premium paid: the ledger's saved ``net_usd`` (realised − fees; it fills at the ask
    and marks at the bid) over entry premium × 100 × contracts. ``realised_pct`` is not
    used — it leaves the fees out, and $1.30 a round trip is points on a cheap option.
    None = no saved net result (never a fall-back to the gross figure)."""
    net = _js(t.get("detail")).get("net_usd")
    try:
        paid = float(t.get("entry_premium")) * 100.0 * int(t.get("contracts"))
        if net is None or isinstance(net, bool) or paid <= 0:
            return None
        return float(net) / paid * 100.0
    except (TypeError, ValueError):
        return None


def is_closed(t: Mapping) -> bool:
    return str(t.get("status") or "") != "open"


def first_closed(trades: Sequence[Mapping]) -> Optional[Mapping]:
    """Of a move's test-ledger trades, the closed one that opened first and has a saved
    net result — a move can book in both ledgers, and then counts once (§18.31)."""
    done = [t for t in trades if is_closed(t) and net_pct(t) is not None]
    return min(done, key=lambda t: (str(t.get("opened_at") or ""), str(t.get("trade_id") or ""))) \
        if done else None


def trade_day(t: Mapping) -> Optional[date]:
    """The trading day a trade belongs to: its ``trading_day``, else the New York date
    it opened."""
    v = str(t.get("trading_day") or "")[:10]
    try:
        return date.fromisoformat(v)
    except ValueError:
        at = _dt(t.get("opened_at"))
        return at.astimezone(ET).date() if at else None


@dataclass
class Move:
    """One move: its trades, and the one that counts (None while none has closed with a
    saved result)."""
    ticker: str
    direction: str
    trades: list = field(default_factory=list)
    counted: Optional[Mapping] = None

    @property
    def pct(self) -> Optional[float]:
        return net_pct(self.counted) if self.counted is not None else None

    @property
    def key(self) -> str:
        """Where it stands in closing order — a move is consumed by a block once."""
        c = self.counted or {}
        at = _dt(c.get("closed_at")) or _dt(c.get("opened_at"))
        # one spelling whatever the database prints (it drops trailing zeros)
        stamp = at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") if at else ""
        return f"{stamp}|{str(c.get('trade_id') or '')}"

    @property
    def day(self) -> Optional[date]:
        return trade_day(self.counted) if self.counted is not None else None

    @property
    def state(self) -> str:
        if self.counted is not None:
            return "counted"
        return "unsaved" if any(is_closed(t) for t in self.trades) else "open"


def moves_of(trades: Sequence[Mapping], same_move_min: float = 25.0) -> list[Move]:
    """The test ledgers' trades as moves, in the order they opened. A trade joins the
    move of its ticker and direction when it opened within ``same_move_min`` of that
    move's latest trade — the window runs from the latest booked one, as live's does."""
    win = timedelta(minutes=max(0.0, float(same_move_min)))
    last: dict[tuple[str, str], tuple[datetime, Move]] = {}
    out: list[Move] = []
    rows = [t for t in trades if t.get("account_key") in LEDGERS and _dt(t.get("opened_at"))]
    rows.sort(key=lambda t: (_dt(t["opened_at"]), str(t.get("trade_id") or "")))
    for t in rows:
        at = _dt(t["opened_at"])
        k = (str(t.get("ticker") or "").upper(),
             str(_js(t.get("detail")).get("direction") or ""))
        got = last.get(k)
        if got is not None and at - got[0] <= win:
            mv = got[1]
        else:
            mv = Move(k[0], k[1])
            out.append(mv)
        mv.trades.append(t)
        last[k] = (at, mv)
    for mv in out:
        mv.counted = first_closed(mv.trades)
    return out


def counted_moves(moves: Sequence[Move]) -> list[Move]:
    """The moves that count, in the order they closed."""
    return sorted((m for m in moves if m.counted is not None), key=lambda m: m.key)


# ---------------------------------------------------------------------- one block --

@dataclass(frozen=True)
class Verdict:
    n: int
    avg_pct: Optional[float]
    win_share: Optional[float]
    days: int
    tickers: int
    passed: bool
    reason: str


def spread(moves: Sequence[Move]) -> tuple[int, int, int]:
    """(moves, trading days, tickers) of a run of counted moves."""
    return (len(moves), len({m.day for m in moves if m.day}), len({m.ticker for m in moves}))


def complete_len(avail: Sequence[Move]) -> Optional[int]:
    """How many moves from the start of ``avail`` make a complete block: the shortest
    run with at least ``BLOCK`` moves, ``MIN_DAYS`` trading days and ``MIN_TICKERS``
    tickers. None = not complete yet — it goes on filling. (A fixed 30 would fail every
    block of a rule that books more than three moves a day, however good: 30 moves
    then never span 10 days. Review, 2026-12-29.)"""
    days: set = set()
    tickers: set = set()
    for i, m in enumerate(avail, 1):
        if m.day:
            days.add(m.day)
        tickers.add(m.ticker)
        if i >= BLOCK and len(days) >= MIN_DAYS and len(tickers) >= MIN_TICKERS:
            return i
    return None


def judge(block: Sequence[Move]) -> Verdict:
    """Does a complete block pass? On the average and the winners only — its spread
    over days and tickers is what made it complete. (A run that is not complete never
    passes; a block cut short by a pull-back is recorded by ``step_day`` as failed.)"""
    res = [m.pct for m in block if m.pct is not None]
    n, days, tickers = spread(block)
    avg = statistics.fmean(res) if res else None
    share = (sum(1 for x in res if x > 0) / len(res)) if res else None
    why = []
    if complete_len(block) is None:
        why.append(f"not complete: {n} moves, {days} trading days, {tickers} tickers "
                   f"({BLOCK}, {MIN_DAYS} and {MIN_TICKERS} needed)")
    if avg is None or avg <= 0:
        why.append("the average result is not above zero")
    if share is None or share < 0.5:
        why.append("fewer than half were profitable")
    return Verdict(n, avg, share, days, tickers, not why, "; ".join(why))


def stop_due(since: Sequence[Move], min_moves: Optional[int],
             avg_pct: Optional[float]) -> Optional[float]:
    """The early stop: the average of the moves opened since promotion when there are
    ``min_moves`` or more and it is ``avg_pct`` or worse — else None. With no level
    (the settings could not be read) there is no early stop at all."""
    if min_moves is None or avg_pct is None:
        return None
    res = [m.pct for m in since if m.pct is not None]
    if len(res) < max(1, int(min_moves)):
        return None
    avg = statistics.fmean(res)
    return avg if avg <= float(avg_pct) else None


# ---------------------------------------------------------------------- the state --

@dataclass(frozen=True)
class State:
    """Where the rule stands: read from the last recorded row (none = the start)."""
    block_no: int = 0                      # the last block judged
    required: int = START_REQUIRED         # blocks in a row needed to be promoted
    streak: int = 0                        # passing blocks in a row so far
    state: str = "test"                    # test | live (= has passed its bar)
    promoted_day: Optional[date] = None    # the day it turned live
    last_key: str = ""                     # the last move a block consumed


def state_of(rows: Sequence[Mapping]) -> State:
    mine = [r for r in rows if r.get("rule") == RULE]
    if not mine:
        return State()
    r = max(mine, key=lambda r: int(r.get("block_no") or 0))
    pd = str(r.get("promoted_day") or "")[:10]
    try:
        promoted = date.fromisoformat(pd) if pd else None
    except ValueError:
        promoted = None
    live = r.get("state") == "live" and promoted is not None
    return State(block_no=int(r.get("block_no") or 0),
                 required=min(MAX_REQUIRED, max(START_REQUIRED, int(r.get("required") or START_REQUIRED))),
                 streak=max(0, int(r.get("streak") or 0)),
                 state="live" if live else "test",
                 promoted_day=promoted if live else None,
                 last_key=str(r.get("last_key") or ""))


def _row(st: State, day: date, block: Sequence[Move], v: Verdict, event: str,
         new: State, cut: bool, at: datetime) -> dict:
    return {"rule": RULE, "block_no": new.block_no, "day": day.isoformat(),
            "event": event, "cut": cut, "passed": v.passed, "n": v.n,
            "avg_pct": None if v.avg_pct is None else round(v.avg_pct, 2),
            "win_share": None if v.win_share is None else round(v.win_share, 4),
            "days": v.days, "tickers": v.tickers, "reason": v.reason[:300],
            "required": new.required, "streak": new.streak, "state": new.state,
            "promoted_day": new.promoted_day.isoformat() if new.promoted_day else None,
            "last_key": new.last_key, "mailed_at": None, "created_at": at.isoformat()}


def step_day(st: State, day: date, counted: Sequence[Move], *, stop_min_moves: Optional[int],
             stop_avg_pct: Optional[float], at: datetime) -> tuple[State, list[dict]]:
    """Judge what day ``day`` completes: every complete block among the moves closed up
    to that day and not yet consumed, then the early stop (none when its level is
    None). → (the new state, rows to record, in order). ``counted``: all counted moves
    in closing order."""
    rows: list[dict] = []
    avail = [m for m in counted if m.key > st.last_key and m.day is not None and m.day <= day]
    while (k := complete_len(avail)) is not None:
        block, avail = avail[:k], avail[k:]
        v = judge(block)
        no = st.block_no + 1
        if v.passed:
            streak = st.streak + 1
            if st.state == "live":
                new, event = State(no, st.required, streak, "live", st.promoted_day, block[-1].key), "passed"
            elif streak >= st.required:
                new, event = State(no, st.required, streak, "live", day, block[-1].key), "promoted"
            else:
                new, event = State(no, st.required, streak, "test", None, block[-1].key), "passed"
        else:                                    # one more block in a row is asked for
            new = State(no, min(MAX_REQUIRED, st.required + 1), 0, "test", None, block[-1].key)
            event = "failed"
        rows.append(_row(st, day, block, v, event, new, False, at))
        st = new
    if st.state == "live" and st.promoted_day is not None:
        since = [m for m in counted if m.day is not None and st.promoted_day < m.day <= day]
        avg = stop_due(since, stop_min_moves, stop_avg_pct)
        if avg is not None:
            # ONE event: the block being filled ends here, failed, and ``required``
            # goes up once — not once for the pull-back and again for the block
            res = [m.pct for m in avail if m.pct is not None]
            n, days, tickers = spread(avail)
            v = Verdict(n, statistics.fmean(res) if res else None,
                        (sum(1 for x in res if x > 0) / len(res)) if res else None,
                        days, tickers, False,
                        f"pulled back: the {len(since)} moves since promotion average "
                        f"{avg:+.1f}% (stop at {float(stop_avg_pct):+.1f}% from "
                        f"{int(stop_min_moves)} moves)")
            last = avail[-1].key if avail else st.last_key
            new = State(st.block_no + 1, min(MAX_REQUIRED, st.required + 1), 0, "test", None, last)
            rows.append(_row(st, day, avail, v, "pulled_back", new, True, at))
            st = new
    return st, rows


def replay(counted: Sequence[Move], through: date, st: State = State(), *,
           stop_min_moves: Optional[int] = 10, stop_avg_pct: Optional[float] = -10.0,
           at: Optional[datetime] = None) -> tuple[State, list[dict]]:
    """Every day from the first unconsumed move to ``through``, in order — so a count
    missed on one evening is one late verdict, not a different one."""
    at = at or _utcnow()
    # only a day with a move no block has consumed can bring a verdict: a full block,
    # or — for a promoted rule — a worse average since promotion
    days = sorted({m.day for m in counted if m.day is not None and m.day <= through
                   and m.key > st.last_key})
    out: list[dict] = []
    for d in days:
        st, rows = step_day(st, d, counted, stop_min_moves=stop_min_moves,
                            stop_avg_pct=stop_avg_pct, at=at)
        out.extend(rows)
    return st, out


def mail_of(row: Mapping) -> tuple[str, str]:
    """(subject, body) of the admin's email for one recorded verdict."""
    ev = str(row.get("event") or "")
    no, n = row.get("block_no"), int(row.get("n") or 0)
    head = {"promoted": "has passed its bar", "passed": f"block {no} passed",
            "failed": f"block {no} failed", "pulled_back": "is pulled back to test-only"}.get(ev, ev)
    avg, share = row.get("avg_pct"), row.get("win_share")
    lines = [
        f"The confirmed-move test rule {head} (judged for {row.get('day')}).",
        "",
        f"Block {no}: {n} move(s)" + (" — cut short by the pull-back" if row.get("cut") else ""),
        f"Average result after the spread and fees: {avg:+.1f}% of the premium paid"
        if isinstance(avg, (int, float)) else "Average result: none",
        f"Profitable: {round(float(share) * 100)}%" if isinstance(share, (int, float))
        else "Profitable: none",
        f"From {row.get('days')} trading day(s) and {row.get('tickers')} ticker(s) "
        f"(a block is complete with at least {BLOCK} moves, {MIN_DAYS} trading days and "
        f"{MIN_TICKERS} tickers; it holds more than {BLOCK} when moves come fast)",
    ]
    if row.get("reason"):
        lines.append(f"Why: {row.get('reason')}")
    try:
        one_left = ev == "passed" and int(row.get("required")) - int(row.get("streak")) == 1
    except (TypeError, ValueError):
        one_left = False
    if one_left:
        # the rule has no switch of its own: what must be done before it can first
        # book is said here, where it cannot be forgotten (review of part c)
        lines += [
            "",
            "TO DO BEFORE THE NEXT BLOCK CAN PASS — one more passing block and paper "
            "trades are booked for every watching user: (1) every backend container, "
            "the Matrix one included, must run a current image; (2) the engine image "
            "tags older than 2026-12-29 must be removed. See docs/open_items.md.",
        ]
    lines += [
        "",
        f"Now: {'passed its bar' if row.get('state') == 'live' else 'test-only'}; "
        f"{row.get('streak')} passing block(s) in a row, {row.get('required')} needed "
        "(each failed block or pull-back asks for one more, up to "
        f"{MAX_REQUIRED}, and it never comes down).",
        "",
        "While the rule has passed its bar (and is not held, and nothing is in a fault "
        "state), each new confirmed move is also booked as a paper trade for every user "
        "who watches the ticker — paper only, never sent to a broker. While it is "
        "test-only, nothing is booked for anyone. Open paper trades run to their exits "
        "either way. To stop it by hand: promotion.hold in the listeners' settings.",
    ]
    return f"Simmer news: the confirmed-move rule {head}", "\n".join(lines)


# ----------------------------------------------------------------------- the part --

class PromotionWatch:
    """Counts the bar from the stored test trades, records each verdict once, mails the
    admin, and says where the rule stands. Database and inbox only."""

    def __init__(self, *, client: Any, settings: Callable[[], Any],
                 notify: Optional[Callable[[str, str], Awaitable[bool]]] = None,
                 hours: Any = None, settings_state: Optional[Callable[[], str]] = None,
                 unsaved_trades: Optional[Callable[[], int]] = None,
                 clock: Callable[[], datetime] = _utcnow,
                 monotonic: Callable[[], float] = _time.monotonic):
        self._c, self._s, self._notify, self._hours = client, settings, notify, hours
        # "ok" | "promotion" (that section could not be read: no early stop is judged)
        # | "error" (the settings could not be read at all: nothing is judged — the
        # window that makes a move comes from them)
        self._settings_state = settings_state or (lambda: "ok")
        # test trades the ledgers hold in memory and could not save (review, LOW):
        # such a trade is saved later with its real closing time — behind the last
        # move a block consumed, it would never count. Nothing is judged meanwhile.
        self._unsaved_trades = unsaved_trades or (lambda: 0)
        self.settings_fault: Optional[str] = None
        self.mail_fault: Optional[str] = None
        self.unsaved = 0                         # moves closed with no saved result
        self._clock, self._mono = clock, monotonic
        self._lock = asyncio.Lock()
        self._ran_at: Optional[float] = None
        self._target: Optional[date] = None      # the day the last run set out to judge
        self._mailed: set[int] = set()           # blocks mailed by this process
        self.rows: list[dict] = []               # the recorded verdicts, as last read
        self.read_ok = False                     # was the record read at the last run?
        self.counted_through: Optional[date] = None
        self.block_fill = 0                      # counted moves waiting for a block,
        self.block_days = 0                      # … their trading days
        self.block_tickers = 0                   # … and tickers
        self.since: Optional[dict] = None        # since promotion: n and average
        self.waiting: Optional[str] = None       # why a closed day is not judged yet
        self.errors = 0
        self.last_error: Optional[str] = None

    # ------------------------------------------------------------------ small --
    def _err(self, what: str, e: Any) -> None:
        self.errors += 1
        self.last_error = f"{what}: {type(e).__name__ if isinstance(e, BaseException) else e}"
        log.warning("path_a.listen promotion: %s", self.last_error)

    def judged_day(self, now: Optional[datetime] = None) -> date:
        """The last day whose session is over and settled: today once ``SETTLE_MIN``
        past its close, else the day before (a non-trading day closes no trade, so it
        adds nothing and needs no special case)."""
        now = now or self._clock()
        today = now.astimezone(ET).date()
        fn = getattr(self._hours, "session_of", None)
        got = fn(today) if fn is not None else None
        if got is not None and not got[0]:
            return today                         # no session today: nothing to wait for
        close = got[1] if got is not None and got[1] is not None else \
            datetime.combine(today, datetime.min.time(), ET).replace(hour=16)   # calendar not read
        return today if now >= close + timedelta(minutes=SETTLE_MIN) else today - timedelta(days=1)

    async def _read_all(self, table: str, select: str, filters: dict, order: str) -> Optional[list]:
        out: list = []
        while True:
            got = await self._c.select_many(table, select, filters, order, 1000, offset=len(out))
            if got is None:
                return None
            out.extend(got)
            if len(got) < 1000:
                return out
            if len(out) >= MAX_ROWS:
                # never the oldest rows only: the newest moves would stop counting
                log.warning("path_a.listen promotion: %s holds more than %d rows", table, MAX_ROWS)
                return None

    # -------------------------------------------------------------------- run --
    async def tick(self) -> Optional[int]:
        """Count again when it is due (every ``RUN_EVERY_S``; database only, any hour).
        → rows recorded, or None when it did not run."""
        if self._ran_at is not None and self._mono() - self._ran_at < RUN_EVERY_S \
                and self._target == self.judged_day():
            return None                          # not due, and no day has settled since
        return await self.run()

    async def run(self, through: Optional[date] = None) -> Optional[int]:
        """Read the record and the test trades, judge every settled day not yet judged,
        record each verdict once, mail what is not mailed. → rows recorded; None when a
        read failed — then NOTHING is recorded."""
        async with self._lock:
            self._ran_at = self._mono()
            self._target = through or self.judged_day()
            try:
                return await self._run(through)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self.read_ok = False
                self._err("run", e)
                return None

    async def _run(self, through: Optional[date]) -> Optional[int]:
        s = self._s()
        how = str(self._settings_state() or "ok")
        self.settings_fault = None
        if how == "error":
            # the window that makes a move, and the stop level, come from the settings:
            # with none read, a verdict would be judged on defaults and kept for good
            self.settings_fault = "the listeners' settings could not be read: nothing is judged"
            self._err("settings", "not read")
            return None                          # (``read_ok`` keeps its last value)
        if how != "ok":
            self.settings_fault = ("the promotion settings could not be read — held, and "
                                   "no early stop is judged")
        # read before the trades AND after: a trade saved while the trades are being
        # read is in neither the rows nor the unsaved number of a single later look
        held = int(self._unsaved_trades() or 0)
        rows = await self._read_all(TABLE, "*", {"rule": f"eq.{RULE}"}, "block_no.asc")
        if rows is None:
            self.read_ok = False
            self._err("read", "the promotion record could not be read")
            return None
        trades = await self._read_all(
            TRADES, "trade_id,account_key,ticker,status,opened_at,closed_at,entry_premium,"
                    "contracts,detail,trading_day",
            {"account_key": f"in.({','.join(LEDGERS)})"}, "opened_at.asc,trade_id.asc")
        if trades is None:
            self.read_ok = False
            self._err("read", "the test trades could not be read")
            return None
        self.rows, self.read_ok = [dict(r) for r in rows], True
        day = self._target
        # a day with a test trade still open is not settled: judge only up to the day before
        open_days = sorted(d for t in trades if not is_closed(t) and (d := trade_day(t)) and d <= day)
        self.waiting = None
        held = max(held, int(self._unsaved_trades() or 0))
        if open_days:
            self.waiting = (f"a test trade of {open_days[0].isoformat()} is still open: "
                            "that day is not judged yet")
            day = open_days[0] - timedelta(days=1)
        moves = moves_of(trades, float(getattr(s, "same_move_min", 25.0)))
        counted = counted_moves(moves)
        st = state_of(rows)
        p = getattr(s, "promotion", None)
        stop = how == "ok"                       # never an early stop on a default level
        if held > 0:
            # which day the unsaved trade belongs to is not in the database: no day at
            # all is judged until it is saved — a late verdict, not a different one
            self.waiting = ("a test trade could not be saved yet: nothing is judged until "
                            "it is saved")
            new_rows: list[dict] = []
        else:
            _, new_rows = replay(
                counted, day, st, at=self._clock(),
                stop_min_moves=int(getattr(p, "stop_min_moves", 10)) if stop else None,
                stop_avg_pct=float(getattr(p, "stop_avg_pct", -10.0)) if stop else None)
        done = 0
        for r in new_rows:
            if not await self._c.insert_row(TABLE, r):
                # already judged by another run (unique on rule + block number), or the
                # write failed: stop here — the next run reads the record again
                self._err("record", f"block {r['block_no']} was not recorded")
                break
            self.rows.append(dict(r))
            done += 1
        else:
            if held <= 0:                        # only when the days really were judged
                self.counted_through = day
        st = state_of(self.rows)
        self.block_fill, self.block_days, self.block_tickers = spread(
            [m for m in counted if m.key > st.last_key])
        self.unsaved = sum(1 for m in moves if m.state == "unsaved")
        self.since = None
        if st.state == "live" and st.promoted_day is not None:
            res = [m.pct for m in counted if m.day and m.day > st.promoted_day and m.pct is not None]
            self.since = {"n": len(res), "avg_pct": round(statistics.fmean(res), 2) if res else None}
        await self._mail()
        return done

    async def _mail(self) -> None:
        """One email per recorded verdict; a mail that fails is tried again next run."""
        self.mail_fault = None
        for r in self.rows:
            no = int(r.get("block_no") or 0)
            if r.get("mailed_at") or no in self._mailed:
                continue
            if self._notify is None:
                self.mail_fault = f"the verdict email for block {no} could not be sent (no mailer)"
                return
            try:
                subject, body = mail_of(r)
                if not await self._notify(subject, body):
                    self.mail_fault = f"the verdict email for block {no} could not be sent"
                    return
                self._mailed.add(no)             # sent: never again from this process
                at = self._clock().isoformat()
                if await self._c.update_rows(TABLE, {"rule": f"eq.{RULE}", "block_no": f"eq.{no}"},
                                             {"mailed_at": at}):
                    r["mailed_at"] = at
                else:
                    self._err("mail", "the sent mark was not saved")
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self.mail_fault = f"the verdict email for block {no} could not be sent"
                self._err("mail", e)
                return

    # ------------------------------------------------------------------- shown --
    def faults(self, *, series: Sequence[str] = (), warnings: Sequence[str] = ()) -> list[str]:
        """Why the rule may not act on its verdict (§18.35: it fails to test-only) —
        each in plain words. ``series``: what is wrong with the two ledgers the bar
        counts (switched off, not running, unreadable), from the service. Empty =
        nothing wrong."""
        out: list[str] = []
        if self._ran_at is None:
            return out                            # not started yet: not a fault
        if self.settings_fault:
            bad = [str(w) for w in warnings if str(w).startswith("promotion")]
            out.append(self.settings_fault + (": " + "; ".join(bad)[:160] if bad else ""))
        elif not self.read_ok:
            out.append("the promotion record or the test trades could not be read")
        if self.mail_fault:
            out.append(self.mail_fault)
        out.extend(str(x) for x in series if x)
        late = self._mono() - self._ran_at
        if late > 2 * RUN_EVERY_S:
            out.append(f"the count has not run for {int(late // 60)} minutes")
        if self.waiting:
            out.append(self.waiting)
        elif not self.settings_fault and self.read_ok and self._target is not None and \
                (self.counted_through is None or self.counted_through < self._target):
            # the last run read everything and still did not finish its day (a verdict
            # was not recorded)
            since = self.counted_through.isoformat() if self.counted_through else "the start"
            out.append(f"not counted since {since}")
        return out

    def status(self, *, series: Sequence[str] = (), warnings: Sequence[str] = ()) -> dict:
        """The admin view. ``effective`` is what the rule may act on: live only when
        the recorded state is live, ``promotion.auto`` is on, ``promotion.hold`` is off
        and there is no fault. ``signals`` says what follows from it: "paper" — each
        new confirmed move is also booked as a paper trade for every watching user
        (part c; paper only, never a broker) — or "off"."""
        s = self._s()
        p = getattr(s, "promotion", None)
        auto, hold = bool(getattr(p, "auto", True)), bool(getattr(p, "hold", False))
        st = state_of(self.rows)
        faults = self.faults(series=series, warnings=warnings)
        live = st.state == "live" and auto and not hold and not faults
        last = sorted(self.rows, key=lambda r: int(r.get("block_no") or 0))[-LAST_SHOWN:]
        return {
            "rule": RULE, "state": st.state, "effective": "live" if live else "test",
            "signals": "paper" if live else "off",
            "required": st.required, "streak": st.streak,
            "block_no": st.block_no + 1, "block_fill": self.block_fill,
            "block_days": self.block_days, "block_tickers": self.block_tickers,
            "block_size": BLOCK, "min_days": MIN_DAYS, "min_tickers": MIN_TICKERS,
            "unsaved": self.unsaved,
            "promoted_day": st.promoted_day.isoformat() if st.promoted_day else None,
            "since": self.since, "auto": auto, "hold": hold,
            "stop_min_moves": int(getattr(p, "stop_min_moves", 10)),
            "stop_avg_pct": float(getattr(p, "stop_avg_pct", -10.0)),
            "counted_through": self.counted_through.isoformat() if self.counted_through else None,
            "started": self._ran_at is not None, "faults": faults,
            "last": [{k: r.get(k) for k in ("block_no", "day", "event", "cut", "n", "avg_pct",
                                            "win_share", "days", "tickers", "reason",
                                            "required", "streak", "state")}
                     for r in reversed(last)],
            "errors": self.errors, "last_error": self.last_error}
