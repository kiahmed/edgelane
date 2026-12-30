"""Stage 2 — the listeners' paper trades (owner, 2026-12-22: "the quantitative value
of listening comes from paper trading numbers"). Spec §18.16.

A listener item that ends ``would_trade`` books ONE debit paper trade per watching
user, through Path A's existing paper machinery (``app.path_a.paper.PaperAccount`` →
``app.simmer_paper.open_trade`` / ``close_trade``, origin ``watchlist``). This module
books simulated fills only and never calls a broker itself. BUT these are ordinary
rows in the user's one paper account (``simmer_paper_trades``, source "live"), so a
user whose live account is set up and tested AND who turned "RQ tickers only" off
(``simmer_live_accounts.rq_only`` false; it defaults to true) gets them copied to
their live broker by ``simmer_live._enter`` / ``_copies`` while live orders are on
(``SIMMER_LIVE_ORDERS``). With the default (rq_only true) nothing is copied.

- **When:** from ``options_open`` (09:33) until 20 min before the day's close on a
  trading day, ``paper`` on, the ticker not excluded. The close comes from the market
  calendar (``hours.MarketHours``), never a fixed clock time: ``paper_until`` (15:40)
  is read as "this long before a normal 16:00 close" and taken off today's close
  (``booking_cutoff``; 12:40 on a 13:00 half day). While today's session has not been
  read from the calendar nothing is booked.
- **The last 20 minutes** (owner, 2026-12-22): between ``booking_cutoff`` and
  ``booking_stop`` (``paper_late_until`` 15:50 → 10 min before the close) only tier
  ``strong`` — the stock and the options both back the call — still opens a trade;
  after ``booking_stop`` nothing does. The contract is never same-day (below), so a
  late trade is on the next expiry, and it is closed with everything else 5 minutes
  before the close.
- **Limits** (``_limit``): per user at most ``paper_max_per_ticker_day`` (2) news
  trades on one ticker a day and ``paper_max_open`` (3) open at once — one market-wide
  post can not open a trade on every name. Counted from the ledger plus memory; a
  failed ledger read books nothing.
- **Who:** every user with the ticker active on their Simmer watchlist and their paper
  account on. Users sharing one exit plan (stop %, take-profit %) share one position.
- **What:** ``buy_call`` for up, ``buy_put`` for down; the nearest expiration with at
  least one day to go (never 0DTE), from option quotes stamped at/after 09:33 only.
  Strike: among the 3 strikes nearest the spot, mid ≥ ``paper_min_mid``, volume or
  open interest > 0, the tightest relative spread (ties → nearer the spot). Entry =
  the ask (never better), 1 contract. Spread > ``paper_max_spread_pct`` → no trade.
- **Exits** (owner's rules only): the user's stop (default −25 %) and take-profit
  (default +40 %) of the entry premium, else the hard close at 15:55 (session close
  − 5 min; a half day's early close − 5). Marked on the bid every ``paper_mark_s``.
  No overnight holds. Path B's 15:55 backstop closes anything still open.
- **Exits outlive listening:** the service runs ``run()`` whenever it holds the lease —
  NOT inside the listening window. Switching the listeners off, a window that ends
  early (``listen_end`` 14:00) or a closed analyst stops only NEW entries; open
  positions keep their SL / TP and the 15:55 flatten. Losing the lease stops the loop;
  the new holder's loop starts by re-reading the open positions from the ledger
  (``pa_paper_trades``, account "listen"), so its exits resume where they were.

``book()`` never raises: it returns ``{"booked": n, ...}`` or ``{"booked": 0,
"reason": ...}`` for the item's ``paper`` step.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.listen.budget import (TRADE_MAX_AGE_S, BudgetSkipped, fresh as data_age,
                                      priority)
from app.path_a.listen.hours import REG_CLOSE, options_open_time, parse_hhmm
from app.path_a.listen.ports import OptionLeg as SnapLeg, OptionSnap
from app.path_a.listen.settings import ListenSettings

log = logging.getLogger("edgelane.path_a.listen.trader")

ET = ZoneInfo("America/New_York")
ACCOUNT_KEY = "listen"                 # pa_paper_trades partition (the old loop's is "path_a")
NEAREST = 3                            # strikes considered for the entry
#: The test ledger (owner, 2026-12-24): a volume move that the stock AND the options
#: confirmed, with no public reason found, is not a signal — it is booked here to
#: measure whether the "needs a reason" rule earns its keep. Its own partition of
#: pa_paper_trades, one holder that is no user, and a book that writes nowhere else:
#: nothing reaches a user's paper account (so nothing can be copied to a live order).
TEST_ACCOUNT_KEY = "listen_test"
TEST_HOLDER = "test"
TEST_TIER = "unexplained"
# Trial rules (§18.29): each label has its own ledger partition, so its own limits and
# its own totals — a trial trade never takes a slot from the "unexplained" test trades.
TRIAL_LABELS: tuple[str, ...] = ("own_story", "window", "options", "weak_reason")
TRIAL_HOLDER = "trial"


#: The confirmed-move signal's book (§18.35): once the test rule has passed its bar, a
#: move it would have test-traded is also booked as a paper trade for every user who
#: watches the ticker. Its own partition — it takes no slot from the news trades'
#: limits, and it is NOT one of the ledgers the bar is counted on. In the users' paper
#: accounts the rows carry origin "move": paper only, never copied to a broker.
MOVE_ACCOUNT_KEY = "listen_move"
MOVE_ORIGIN = "move"
MOVE_TIER = "confirmed_move"


def trial_account_key(label: str) -> str:
    return f"listen_trial_{label}"


def trial_tier(label: str) -> str:
    return f"trial:{label}"
MAX_HOLD_MIN = 480                     # never binds inside one session (15:55 does)
QUOTE_CHUNK = 50

SL_RANGE = (5.0, 90.0)
TP_RANGE = (5.0, 500.0)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------ pure helpers ----

def pick_contract(snap: Optional[OptionSnap], direction: str, today: date, *,
                  min_mid: float, nearest: int = NEAREST
                  ) -> tuple[Optional[SnapLeg], str]:
    """(leg, "") or (None, why not). Pure."""
    if snap is None:
        return None, "no option quotes (none since the options open)"
    if direction not in ("up", "down"):
        return None, "no direction"
    try:
        exp = date.fromisoformat(str(snap.expiration)[:10])
    except ValueError:
        return None, f"bad expiration {snap.expiration!r}"
    if exp <= today:
        return None, "only a same-day expiration is quoted (no 0DTE)"
    side = snap.calls if direction == "up" else snap.puts
    if not side:
        return None, f"no {'calls' if direction == 'up' else 'puts'} quoted"
    near = sorted(side, key=lambda x: (abs(x.strike - snap.spot), x.strike))[:nearest]
    ok = [x for x in near if x.ask > 0 and x.bid >= 0 and x.ask >= x.bid
          and x.mid >= min_mid and (x.volume > 0 or x.open_interest > 0)]
    if not ok:
        return None, (f"none of the {len(near)} nearest strikes is tradable "
                      f"(mid ≥ ${min_mid:.2f} and volume or open interest)")
    best = min(ok, key=lambda x: ((x.ask - x.bid) / x.mid, abs(x.strike - snap.spot)))
    return best, ""


def clamp_pct(v: Any, rng: tuple[float, float], default: float) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x:
        return default
    return min(max(x, rng[0]), rng[1])


def exits_for(row: Optional[dict], s: ListenSettings) -> tuple[float, float]:
    """A user's (stop %, take-profit %) for news trades; null → the defaults."""
    row = row or {}
    sl = row.get("watchlist_sl_pct")
    tp = row.get("watchlist_tp_pct")
    return (clamp_pct(sl, SL_RANGE, s.paper_sl_default_pct) if sl is not None
            else s.paper_sl_default_pct,
            clamp_pct(tp, TP_RANGE, s.paper_tp_default_pct) if tp is not None
            else s.paper_tp_default_pct)


def group_key(sl: float, tp: float) -> str:
    return f"sl{sl:g}-tp{tp:g}"


def _before_close(close: datetime, hhmm: Any) -> datetime:
    """``hhmm`` read as "this long before a normal 16:00 close", taken off ``close``."""
    until = parse_hhmm(hhmm)
    if until is None:
        return close
    d = close.date()
    gap = datetime.combine(d, REG_CLOSE) - datetime.combine(d, until)
    return close - max(gap, timedelta(0))


def booking_cutoff(now: datetime, s: ListenSettings,
                   session_close: Callable[[datetime], datetime]) -> datetime:
    """From this moment (aware ET) only the strongest calls open a paper trade. The
    market calendar's close for the day is the one source: ``paper_until`` only says
    how long before a normal 16:00 close that starts (15:40 → 20 min), and that gap is
    taken off whatever today's close is (13:00 on a half day → 12:40). Nothing is
    hardcoded per date (owner, 2026-12-22)."""
    return _before_close(session_close(now).astimezone(ET), s.paper_until)


def booking_stop(now: datetime, s: ListenSettings,
                 session_close: Callable[[datetime], datetime]) -> datetime:
    """The last moment any paper trade can open today (aware ET): ``paper_late_until``
    (15:50 → 10 min before the close), never before ``booking_cutoff``. Everything is
    closed 5 minutes before the close, so a trade opened here still has 5 minutes."""
    close = session_close(now).astimezone(ET)
    return max(_before_close(close, s.paper_late_until), booking_cutoff(now, s, session_close))


#: The tier that may still open a trade between ``booking_cutoff`` and ``booking_stop``
#: (owner, 2026-12-22: late breaking news with a violent move is still taken, but only
#: a really qualifying signal): the stock AND the options both back the call.
LATE_TIERS = frozenset({"strong"})


def in_booking_window(now: datetime, s: ListenSettings, is_regular: Callable[[datetime], bool],
                      session_close: Callable[[datetime], datetime],
                      day_known: Callable[[datetime], bool] = lambda now: True,
                      tier: Optional[str] = None) -> tuple[bool, str]:
    et = now.astimezone(ET)
    if not day_known(now):
        # the calendar has not been read for today: an early close would be missed
        return False, "market calendar not read yet"
    if not is_regular(now):
        return False, "market closed"
    start = options_open_time(s.options_open)
    if et.time() < start:
        return False, f"options count from {s.options_open} ET"
    stop = booking_stop(now, s, session_close)
    if et >= stop:
        return False, f"no new paper trades after {stop:%H:%M} ET"
    cut = booking_cutoff(now, s, session_close)
    if et >= cut and tier not in LATE_TIERS:
        return False, (f"late in the day ({cut:%H:%M}–{stop:%H:%M} ET) only a call the "
                       "stock and the options both back is traded")
    return True, ""


def _users_of(row: Any) -> set[str]:
    """The users a ledger row (or a PaperTrade) was booked for."""
    sh = getattr(row, "shared", None)
    if sh is None and isinstance(row, dict):
        sh = row.get("shared") or (row.get("detail") or {}).get("shared")
    return {str(u) for u in (sh or {})}


def day_counts(rows: Sequence[dict], memory: Sequence[Any], ticker: str
               ) -> tuple[dict[str, int], dict[str, int]]:
    """({user: news trades on ``ticker`` today}, {user: news trades open now}) from
    today's ledger rows plus the trades in memory (memory wins for a trade in both —
    it is the fresher of the two)."""
    seen: dict[str, tuple[str, bool, set[str]]] = {}
    for r in rows or []:
        if isinstance(r, dict) and r.get("trade_id"):
            seen[str(r["trade_id"])] = (str(r.get("ticker") or "").upper(),
                                        str(r.get("status") or "") == "open", _users_of(r))
    for t in memory or []:
        seen[str(t.trade_id)] = (str(t.ticker).upper(), bool(t.is_open), _users_of(t))
    per_ticker: dict[str, int] = {}
    open_n: dict[str, int] = {}
    for tk, is_open, users in seen.values():
        for u in users:
            if tk == ticker.upper():
                per_ticker[u] = per_ticker.get(u, 0) + 1
            if is_open:
                open_n[u] = open_n.get(u, 0) + 1
    return per_ticker, open_n


class LocalBook:
    """A PaperBook for the test ledger: gives the trade an id and nothing else — no
    row in any user's paper account. The trade lives in pa_paper_trades only."""

    async def open_trade(self, user_id: str, symbol: str, **kw: Any) -> Optional[dict]:
        import uuid
        return {"id": f"test-{uuid.uuid4().hex}"}

    async def close_trade(self, trade_id: str, exit_price: float, **kw: Any) -> bool:
        return True


def net_result(r: dict) -> Optional[tuple[float, Optional[float]]]:
    """A closed trade's result AFTER the spread and the fees: (net $, net as a fraction
    of the premium paid). The ledger saves ``net_usd`` (realised − fees) under
    ``detail``; ``realised_usd`` / ``realised_pct`` leave the fees out ($1.30 a round
    trip — points on a cheap option, and enough to turn a small winner into a loser).
    None = no saved net result; the gross figure is never used in its place."""
    d = r.get("detail")
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError:
            d = None
    net = (d or {}).get("net_usd") if isinstance(d, dict) else None
    if isinstance(net, bool) or not isinstance(net, (int, float)) or net != net:
        return None
    try:
        paid = float(r.get("entry_premium")) * 100.0 * int(r.get("contracts"))
    except (TypeError, ValueError):
        paid = 0.0
    return float(net), (float(net) / paid if paid > 0 else None)


def summarize_trades(rows: Optional[Sequence[dict]]) -> Optional[dict]:
    """A ledger partition's rows → {trades, open, closed, wins, net_usd, avg_pct,
    unsaved} (None when the read failed). ``net_usd`` / ``wins`` / ``avg_pct`` are after
    the spread AND the fees (review 2026-12-29: they were the gross figures and the
    page called them "net"). ``unsaved``: closed trades with no saved net result — in
    ``closed``, in none of the three."""
    if rows is None:
        return None
    closed = [r for r in rows if isinstance(r, dict) and str(r.get("status") or "") != "open"]
    got = [x for x in (net_result(r) for r in closed) if x is not None]
    usd = [u for u, _ in got]
    pct = [p for _, p in got if p is not None]
    return {"trades": len(rows), "open": len(rows) - len(closed), "closed": len(closed),
            "wins": sum(1 for v in usd if v > 0), "net_usd": round(sum(usd), 2),
            "avg_pct": round(sum(pct) / len(pct) * 100.0, 1) if pct else None,
            "unsaved": len(closed) - len(got)}


# ----------------------------------------------------------------- trader ----

@dataclass
class TraderDeps:
    settings: Callable[[], ListenSettings]
    paper: Any                                         # app.path_a.paper.PaperAccount
    options: Any                                       # market.OptionsWatch (snapshot_shared)
    client: Any                                        # Tradier (budgeted): quotes()
    users_for: Callable[[str], Awaitable[Sequence[str]]]
    accounts: Callable[[Sequence[str]], Awaitable[Optional[list]]]   # paper rows of users
    is_regular: Callable[[datetime], bool]
    session_close: Callable[[datetime], datetime]
    excluded: Callable[[str], bool] = lambda t: False
    day_known: Callable[[datetime], bool] = lambda now: True      # hours.day_known
    # today's ledger rows of this account (None = the read failed → no booking)
    day_trades: Optional[Callable[[date], Awaitable[Optional[list]]]] = None
    clock: Callable[[], datetime] = utcnow
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    # How urgent this trader's market reads are (budget.priority). The news paper
    # trader's are "trade" (never held back); the test ledger's are "confirm" — held
    # at once during a Tradier back-off, so a test never spends calls real exits need.
    read_priority: str = "trade"
    # What this book's trades are called in a refusal ("limit reached: 3 news trades
    # open") — the confirmed-move book's are not news trades.
    noun: str = "news trades"


class ListenTrader:
    def __init__(self, deps: TraderDeps):
        self.d = deps
        self.booked = 0
        self.refused = 0
        self.closed = 0
        self.errors = 0
        self.held = 0                      # exit passes with the quotes held back
        self.last_reason: Optional[str] = None
        self.last_error: Optional[str] = None
        self._loaded = False
        self._load_failed = False                 # the last ledger read was tried and failed
        self._lock = asyncio.Lock()

    # ---- health
    def health(self) -> dict:
        s = self.d.settings()
        try:
            open_n = len(self.d.paper.open_trades())
        except Exception:                                         # noqa: BLE001
            open_n = None
        try:
            now = self.d.clock()
            until = (f"{booking_cutoff(now, s, self.d.session_close):%H:%M} ET, strongest "
                     f"calls to {booking_stop(now, s, self.d.session_close):%H:%M}")
            flat = f"{self._flatten_at(now, ()).astimezone(ET):%H:%M}"
        except Exception:                                         # noqa: BLE001
            until, flat = s.paper_until, "15:55"
        try:
            unsaved = int(getattr(self.d.paper, "unsaved", 0) or 0)
        except Exception:                                         # noqa: BLE001
            unsaved = 0
        return {"state": "on" if s.enabled and s.paper else "off", "open": open_n, "booked": self.booked,
                # the ledger behind it: "ok" (read), "unread" (not tried yet — it is read at
                # the first booking or exit pass), "failed" (tried, could not be read)
                "ledger": "ok" if self._loaded else "failed" if self._load_failed else "unread",
                "unsaved": unsaved,               # trades whose last ledger save failed
                "refused": self.refused, "closed": self.closed, "errors": self.errors,
                "held": self.held,
                "last_reason": self.last_reason, "last_error": self.last_error,
                "window": f"{s.options_open}–{until} ET",
                "limits": f"{int(s.paper_max_per_ticker_day)} per ticker a day · "
                          f"{int(s.paper_max_open)} open per user",
                "exits": f"SL {s.paper_sl_default_pct:g}% / TP {s.paper_tp_default_pct:g}% "
                         f"(defaults) · {flat} close"}

    def _no(self, why: str, **extra: Any) -> dict:
        self.refused += 1
        self.last_reason = why
        return {"booked": 0, "reason": why, **extra}

    # ---- users and their exits
    async def _who(self, ticker: str) -> tuple[dict[str, tuple[float, float]], Optional[str]]:
        """{user_id: (sl, tp)} of the watching users with paper on."""
        try:
            users = [str(u) for u in (await self.d.users_for(ticker) or []) if u]
        except Exception as e:                                    # noqa: BLE001
            return {}, f"watchlist read failed ({type(e).__name__})"
        if not users:
            return {}, f"no watchlist user holds {ticker}"
        try:
            rows = await self.d.accounts(users)
        except Exception as e:                                    # noqa: BLE001
            return {}, f"paper accounts read failed ({type(e).__name__})"
        if rows is None:
            return {}, "paper accounts read failed"
        s = self.d.settings()
        by = {str(r.get("user_id")): r for r in rows if isinstance(r, dict)}
        out: dict[str, tuple[float, float]] = {}
        for u in users:
            r = by.get(u)
            if r is None:
                # no account row yet: open_trade creates it (paper on by default) —
                # the defaults apply
                out[u] = (s.paper_sl_default_pct, s.paper_tp_default_pct)
            elif r.get("paper_enabled") is False:
                continue
            else:
                out[u] = exits_for(r, s)
        if not out:
            return {}, f"paper is off for every user holding {ticker}"
        return out, None

    # ---- limits
    async def _limit(self, sym: str, who: dict[str, tuple[float, float]], today: date,
                     s: ListenSettings) -> tuple[dict[str, tuple[float, float]], Optional[str]]:
        """Drop the users who are at a limit: ``paper_max_per_ticker_day`` news trades
        on this ticker today, or ``paper_max_open`` news trades open at once. Counted
        from the ledger (so a restart never resets it) plus what is in memory; a
        failed ledger read books nothing."""
        rows: Optional[list] = []
        if self.d.day_trades is not None:
            try:
                rows = await self.d.day_trades(today)
            except Exception:                                     # noqa: BLE001
                rows = None
            if rows is None:
                return {}, "trade limits not checked (ledger read failed)"
        memory = [t for t in self.d.paper.trades.values() if t.trading_day == today]
        per_ticker, open_n = day_counts(rows, memory, sym)
        cap_t, cap_o = int(s.paper_max_per_ticker_day), int(s.paper_max_open)
        out = {u: ex for u, ex in who.items()
               if per_ticker.get(u, 0) < cap_t and open_n.get(u, 0) < cap_o}
        if out:
            return out, None
        if all(per_ticker.get(u, 0) >= cap_t for u in who):
            return {}, f"limit reached: {cap_t} {self.d.noun} on {sym} today"
        return {}, f"limit reached: {cap_o} {self.d.noun} open"

    def _flatten_at(self, now: datetime, open_trades: Sequence[Any]) -> datetime:
        """When open positions are closed for the day: 5 min before the close — the
        calendar's close for today, or the earlier close a position was booked with
        (so a calendar that cannot be read later never moves it past a half day's
        early close)."""
        close = self.d.session_close(now)
        today = now.astimezone(ET).date()
        for t in open_trades:
            sc = getattr(t, "session_close", None)
            if sc is not None and sc.astimezone(ET).date() == today:
                close = min(close, sc)
        mins = float(self.d.paper.s.get("flatten_before_close_min", 5.0))
        return close - timedelta(minutes=mins)

    # ---- booking
    async def book(self, ticker: str, direction: Optional[str], *, gist: str = "",
                   confidence: Optional[float] = None, tier: Optional[str] = None,
                   heard_at: Optional[datetime] = None, item_id: Optional[str] = None) -> dict:
        """Book the would_trade. Never raises."""
        try:
            # prices to trade on: urgent, and read now (never another reader's copy)
            with priority(self.d.read_priority), data_age(TRADE_MAX_AGE_S):
                async with self._lock:
                    return await self._book(ticker, direction, gist, confidence, tier,
                                            heard_at, item_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self.errors += 1
            self.last_error = f"{type(e).__name__}"
            log.warning("listen paper: %s booking failed: %s", ticker, type(e).__name__)
            return {"booked": 0, "reason": f"booking failed ({type(e).__name__})"}

    async def room(self, ticker: str, direction: Optional[str], *,
                   tier: Optional[str] = None) -> Optional[str]:
        """Why a booking for ``ticker`` would be refused BEFORE any price is read — the
        same checks ``_book`` makes first (settings, excluded, the booking window, who,
        the limits) — or None when it could go ahead. Nothing is read from the market
        and nothing is booked or counted. (A trial rule asks before it pays for a
        search, §18.29.)"""
        try:
            s = self.d.settings()
            sym = ticker.upper()
            now = self.d.clock()
            if not (s.enabled and s.paper):
                return "paper trades are off (settings)"
            if direction not in ("up", "down"):
                return "no direction"
            if self.d.excluded(sym):
                return f"{sym} is not listened to (excluded)"
            ok, why = in_booking_window(now, s, self.d.is_regular, self.d.session_close,
                                        self.d.day_known, tier)
            if not ok:
                return why
            async with self._lock:
                if not self._loaded:
                    await self._load()
                who, why = await self._who(sym)
                if not who:
                    return why or "nobody to book for"
                who, why = await self._limit(sym, who, now.astimezone(ET).date(), s)
            return None if who else (why or "trade limit reached")
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            return f"not checked ({type(e).__name__})"

    async def _book(self, ticker: str, direction: Optional[str], gist: str,
                    confidence: Optional[float], tier: Optional[str],
                    heard_at: Optional[datetime], item_id: Optional[str]) -> dict:
        from app.path_a.contracts import Decision, ExitPlan
        from app.path_a.plays import OptionLeg, PlayIdea

        s = self.d.settings()
        sym = ticker.upper()
        now = self.d.clock()
        if not (s.enabled and s.paper):
            return self._no("paper trades are off (settings)")
        if direction not in ("up", "down"):
            return self._no("no direction")
        if self.d.excluded(sym):
            return self._no(f"{sym} is not listened to (excluded)")
        ok, why = in_booking_window(now, s, self.d.is_regular, self.d.session_close,
                                    self.d.day_known, tier)
        if not ok:
            return self._no(why)
        if not self._loaded:
            await self._load()
        who, why = await self._who(sym)
        if not who:
            return self._no(why or "nobody to book for")
        today = now.astimezone(ET).date()
        who, why = await self._limit(sym, who, today, s)
        if not who:
            return self._no(why or "trade limit reached")
        # read for this booking — never a snapshot another reader took earlier
        snap = await self.d.options.snapshot(sym)
        # the read took time: the window must still be open when the price is used
        now = self.d.clock()
        ok, why = in_booking_window(now, s, self.d.is_regular, self.d.session_close,
                                    self.d.day_known, tier)
        if not ok:
            return self._no(why)
        leg, why = pick_contract(snap, direction, today, min_mid=s.paper_min_mid)
        if leg is None:
            return self._no(why)
        side = "call" if direction == "up" else "put"
        spread = (leg.ask - leg.bid) / leg.mid * 100.0
        contract = {"symbol": leg.symbol, "expiration": snap.expiration, "strike": leg.strike,
                    "side": side, "bid": leg.bid, "ask": leg.ask,
                    "spread_pct": round(spread, 1), "volume": leg.volume,
                    "open_interest": leg.open_interest, "spot": snap.spot}
        if spread > s.paper_max_spread_pct:
            return self._no(f"spread {spread:.1f}% > {s.paper_max_spread_pct:g}%",
                            contract=contract)
        idea = PlayIdea(
            ticker=sym, play_type="long_call" if direction == "up" else "long_put",
            direction=direction,
            legs=[OptionLeg(symbol=leg.symbol, strike=leg.strike, side=side,
                            expiration=snap.expiration, action="buy", bid=leg.bid,
                            ask=leg.ask, open_interest=leg.open_interest,
                            volume=leg.volume)],
            expiration=snap.expiration,
            dte=(date.fromisoformat(snap.expiration[:10]) - today).days,
            bid=leg.bid, ask=leg.ask, mid=round(leg.mid, 4), spread_pct=spread / 100.0,
            max_spread_pct=s.paper_max_spread_pct / 100.0, contracts=1, spot=snap.spot,
            reasons=[f"listener {tier or 'would_trade'}: {gist[:120]}"])
        decision = Decision(
            ticker=sym, ts=now, state="go", direction=direction,
            conviction=int(round(max(0.0, min(1.0, float(confidence or 0.0))) * 100)),
            character="impulse", expected_move_pct=0.0, horizon_min=20,
            reasons=[gist[:200]] if gist else [], rule_version="listen-stage2")
        close = self.d.session_close(now)
        groups: dict[tuple[float, float], list[str]] = {}
        for u, ex in who.items():
            groups.setdefault(ex, []).append(u)
        users_booked = 0
        reasons: list[str] = []
        trade_ids: list[str] = []
        for (sl, tp), users in sorted(groups.items()):
            plan = ExitPlan(tp_ladder=[(tp / 100.0, 1.0)], runner_trail_pct=0.30,
                            stop_pct=-(sl / 100.0), max_hold_min=MAX_HOLD_MIN)
            tca = {"news_at": heard_at, "decided_at": now} if heard_at else {"decided_at": now}
            t = await self.d.paper.open(idea, decision, bid=leg.bid, ask=leg.ask, ts=now,
                                        plan=plan, session_close=close, tca=tca,
                                        shadow=False, users=users, group=group_key(sl, tp))
            if t is None:
                reasons.append(str(self.d.paper.last_reject or "not booked"))
                continue
            # (open's tca takes times only; the rest is added here and saved with the trade)
            t.tca.update({"item_id": item_id, "tier": tier, "sl_pct": sl, "tp_pct": tp})
            n = int(t.tca.get("users_booked") or len(t.shared))
            users_booked += n
            trade_ids.append(t.trade_id)
        if not users_booked:
            return self._no("; ".join(dict.fromkeys(reasons)) or "not booked",
                            contract=contract)
        self.booked += 1
        self.last_reason = None
        out = {"booked": users_booked, "entry": round(float(leg.ask), 2),
               "contract": contract, "trades": trade_ids,
               "exits": sorted({f"SL {sl:g}% / TP {tp:g}%" for sl, tp in groups})}
        if reasons:
            out["note"] = "; ".join(dict.fromkeys(reasons))[:200]
        return out

    # ---- exits
    async def _load(self, fresh: bool = False) -> None:
        """Restore the open positions from the ledger. ``fresh`` (the exits loop's
        start, e.g. after the lease came back): the ledger's open set replaces the
        in-memory one, so a position another holder closed meanwhile is never closed
        twice. A failed read keeps what is in memory and leaves ``_loaded`` False, so
        the next exit pass retries the read until one succeeds."""
        try:
            ok = await self.d.paper.load(replace_open=fresh)
        except Exception as e:                                    # noqa: BLE001
            self.errors += 1
            self.last_error = f"restore: {type(e).__name__}"
            self._load_failed = True
            return
        if ok is False:
            self.errors += 1
            self.last_error = "restore: ledger read failed (retrying)"
            self._load_failed = True
            return
        self._loaded, self._load_failed = True, False

    async def _quotes(self, symbols: Sequence[str]) -> dict[str, tuple[float, float]]:
        out: dict[str, tuple[float, float]] = {}
        syms = sorted({s for s in symbols if s})
        for i in range(0, len(syms), QUOTE_CHUNK):
            for q in await self.d.client.quotes(syms[i:i + QUOTE_CHUNK]) or []:
                if not isinstance(q, dict) or not q.get("symbol"):
                    continue
                try:
                    bid, ask = float(q.get("bid")), float(q.get("ask"))
                except (TypeError, ValueError):
                    continue
                if bid >= 0 and ask > 0 and ask >= bid:
                    out[str(q["symbol"])] = (bid, ask)
        return out

    async def mark(self) -> dict:
        """One exit pass: mark every open position, close what its plan says; at the
        session close − 5 min everything goes. Never raises."""
        with priority(self.d.read_priority), data_age(TRADE_MAX_AGE_S):
            return await self._mark()

    async def _mark(self) -> dict:
        from app.path_a.plays import net_quote
        if not self._loaded:
            await self._load()
        acct = self.d.paper
        now = self.d.clock()
        try:
            # a trade whose ledger save failed (open or closed) is written again: the
            # ledger is what a restart restores from and what the limits count
            await acct.retry_unsaved(now)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self.errors += 1
            self.last_error = f"ledger retry: {type(e).__name__}"
        open_trades = list(acct.open_trades())
        if not open_trades:
            return {"open": 0}
        try:
            quotes = await self._quotes([lg.symbol for t in open_trades for lg in t.legs])
        except asyncio.CancelledError:
            raise
        except BudgetSkipped:
            # held back during a Tradier back-off (only a trader whose reads are not
            # "trade" priority — the test ledger): no marks this pass, not an error
            self.held += 1
            quotes = {}
        except Exception as e:                                    # noqa: BLE001
            self.errors += 1
            self.last_error = f"quotes: {type(e).__name__}"
            quotes = {}
        flat = self._flatten_at(now, open_trades)
        closed = 0
        if now >= flat:
            marks = {}
            for t in open_trades:
                nq = net_quote(t.legs, quotes)
                if nq is not None:
                    marks[t.trade_id] = nq
            closed = len(await acct.close_all(now, reason="hard_exit", marks=marks) or [])
        else:
            for t in open_trades:
                stale = t.trading_day is not None and t.trading_day < now.astimezone(ET).date()
                nq = net_quote(t.legs, quotes)
                if stale:                         # a held-over position: never overnight
                    after = await acct.close(t.trade_id, now, "hard_exit",
                                             *(nq if nq else (None, None)))
                elif nq is None:
                    continue
                else:
                    after = await acct.on_premium(t.trade_id, ts=now, bid=nq[0], ask=nq[1],
                                                  keep_runner=False)
                if after is not None and not after.is_open:
                    closed += 1
        self.closed += closed
        return {"open": len(open_trades) - closed, "closed": closed}

    async def run(self, emit: Any = None) -> None:
        """The exits loop. The service runs it whenever it holds the lease — through
        a switch-off and after the listening window — so SL / TP and the 15:55 flatten
        never depend on listening (only new entries do). Each start re-reads the
        open positions from the ledger (a lease change)."""
        async with self._lock:
            await self._load(fresh=True)
        while True:
            try:
                s = self.d.settings()
                if self.d.is_regular(self.d.clock()):
                    await self.mark()
                wait = float(s.paper_mark_s)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self.errors += 1
                self.last_error = f"mark: {type(e).__name__}"
                wait = 60.0
            await self.d.sleep(wait)


# ----------------------------------------------------------------- wiring ----

def paper_flags_reader(select_many: Optional[Callable[..., Awaitable[Optional[list]]]]
                       ) -> Callable[[Sequence[str]], Awaitable[Optional[list]]]:
    """users → their paper on/off flag ONLY, for the confirmed-move book: every user
    gets the default stop and take-profit there — the exits the bar was measured with —
    not their own news-trade exits (so ``exits_for`` finds none and uses the defaults)."""
    async def read(users: Sequence[str]) -> Optional[list]:
        if select_many is None or not users:
            return [] if select_many is not None else None
        ids = ",".join(sorted({str(u) for u in users}))
        return await select_many("simmer_paper_accounts", "user_id,paper_enabled",
                                 {"user_id": f"in.({ids})"})
    return read


def accounts_reader(select_many: Optional[Callable[..., Awaitable[Optional[list]]]]
                    ) -> Callable[[Sequence[str]], Awaitable[Optional[list]]]:
    """users → their simmer_paper_accounts rows (paper flag + news-trade exits). Before
    migration 0059 the exit columns don't exist: fall back to the flag alone."""
    async def read(users: Sequence[str]) -> Optional[list]:
        if select_many is None or not users:
            return [] if select_many is not None else None
        ids = ",".join(sorted({str(u) for u in users}))
        flt = {"user_id": f"in.({ids})"}
        rows = await select_many("simmer_paper_accounts",
                                 "user_id,paper_enabled,watchlist_sl_pct,watchlist_tp_pct", flt)
        if rows is None:
            rows = await select_many("simmer_paper_accounts", "user_id,paper_enabled", flt)
        return rows
    return read
