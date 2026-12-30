"""Paper account: every Path B signal is traded on each user's $10,000 paper account.

One position = one row in `simmer_paper_trades` (migration 0048): a 1-lot credit
vertical — the nearest OTM strike on the sold side, bought back one strike further
out — filled at the live mid.

When to trade is the in-app alert's own rule (`simmer_watcher._overnight_alert_action`),
with the paper position standing in for the alert the user was shown: a new sell call
opens a position, a call that turns off closes it, a flip closes it and opens the other
side. Every open position is bought back 5 minutes before the real close (Tradier's
calendar: 15:55, 12:55 on a half day, no trading on a holiday). A position whose
options expired first is settled at what it was worth at that day's close.

Each position is kept in two variants — `base` (the engine's call) and `bias` (the user's
market bias for today applied, `combiner.biased_call`; identical when none is set; the bias
at entry and exit is stamped on every row) — and
each credit spread has a debit shadow (TWIN), open exactly while its credit is open.
Shadows and the bias variant never touch the credit/base balance; the page picks the view.

Who: the same names the user gets Path B alerts on — their RQ list (watchlist rows with
the overnight overlay) — for every user with the paper account on. A position already
open is still managed and closed if the name leaves that list. Any failed read skips
the tick; a failed price retries on the next one."""
from __future__ import annotations

import logging
from zoneinfo import ZoneInfo
from datetime import date, datetime, timezone
from typing import Any

from . import market_session
from . import simmer_config
from . import simmer_hours
from . import simmer_overnight_combiner as combiner
from . import simmer_premium_tracker as pt
from . import supabase_admin

log = logging.getLogger("edgelane.simmer.paper")

STARTING_BALANCE = 10_000
CLOSE_BEFORE_MIN = 5                   # every open position is bought back 5 min before the close
NO_NEW_SAME_DAY_MIN = 30               # …and none expiring today is opened this close to it
# credit spread → its debit shadow (same direction, spec §9.3); option side per structure
TWIN = {"sell_bull_put": "buy_bull_call", "sell_bear_call": "buy_bear_put"}
CREDIT_OF = {debit: credit for credit, debit in TWIN.items()}
_SIDE = {"sell_bull_put": "put", "sell_bear_call": "call",
         "buy_bull_call": "call", "buy_bear_put": "put",
         "buy_call": "call", "buy_put": "put"}         # single-leg long options: long_strike only
SINGLE = ("buy_call", "buy_put")
# rq: Path B's overnight movers · watchlist: a news signal · move: a confirmed move with
# no strong news (docs/simmer_path_a_spec.md §18.35) — PAPER ONLY: `simmer_live._copies`
# copies `rq` and `watchlist` and nothing else. The same list is the table's check in
# migrations 0056 and 0069 (a test holds the three together).
ORIGINS = ("rq", "watchlist", "move")
EXIT_REASONS = ("exit", "flip", "close", "stop", "target", "expired")
VARIANTS = ("base", "bias")
OPTIONS_FROM_MIN = 9 * 60 + 33         # option prices count from 09:33 ET (spec §C3b)
SHADOW_WINDOW_SEC = 900                # a debit shadow not priced within 15 min of its credit is skipped


def _tradier(provider):
    return getattr(provider, "_tradier", None)


async def session_close(provider, day: str) -> tuple[int, int]:
    """`day`'s real closing time (ET) from Tradier's market calendar: 16:00 normally, 13:00
    on a half day, (0, 0) on a holiday. 16:00 when the calendar can't be read."""
    d = date.fromisoformat(day)
    if not simmer_hours._known(d):
        await market_session.matrix_session(_tradier(provider), d)
    s = simmer_hours.session(d)
    return (s[1].hour, s[1].minute) if s else (0, 0)


async def close_on(provider, sym: str, day: str) -> float | None:
    """The underlying's closing price on `day` (Tradier daily history), or None."""
    tc = _tradier(provider)
    try:
        if tc is not None:
            h = await tc._get("markets/history", {"symbol": sym, "interval": "daily",
                                                  "start": day, "end": day})
            d = ((h or {}).get("history") or {}).get("day")
            d = d[0] if isinstance(d, list) and d else d
            if isinstance(d, dict) and d.get("close") is not None:
                return float(d["close"])
    except Exception as e:                                 # noqa: BLE001
        log.warning("[paper] %s close on %s unavailable: %s", sym, day, e)
    return None


def too_late_to_open(expiration: Any, session: str, minute: int, close_min: int) -> bool:
    """No new trade in the last 30 min of the session when it expires that same day (owner,
    2026-12-22). It isn't moved to the next expiry: there is just no trade."""
    return str(expiration)[:10] <= session and minute >= close_min - NO_NEW_SAME_DAY_MIN


def kind_of(structure: str) -> str:
    return "debit" if structure.startswith("buy_") else "credit"


def legs(spot: float, chain: list[dict], structure: str) -> tuple[float, float] | None:
    """(sold, bought) strikes. Credit: sell the nearest OTM strike, buy one further out.
    Debit: buy the nearest OTM strike (nearest the money), sell one further out."""
    otm = pt.pick_otm_side(float(spot), chain, _SIDE[structure], n=2)
    if len(otm) < 2:
        return None
    return (otm[0], otm[1]) if kind_of(structure) == "credit" else (otm[1], otm[0])


def mark(chain: list[dict], structure: str, short: float | None, long: float) -> float | None:
    """What the spread is worth now, per share (> 0 when priced): the credit to open /
    debit to close a credit spread, the debit to open / value of a debit spread or of a
    single long option (short None)."""
    if structure in SINGLE:
        m = pt.premium_map(chain, [long], _SIDE[structure]).get(pt.strike_key(long))
        return round(m, 2) if m is not None else None
    mids = pt.premium_map(chain, [short, long], _SIDE[structure])
    s_, l_ = mids.get(pt.strike_key(short)), mids.get(pt.strike_key(long))
    if s_ is None or l_ is None:
        return None
    return round((s_ - l_) if kind_of(structure) == "credit" else (l_ - s_), 2)


def quote(chain: list[dict], structure: str, short: float | None, long: float) -> dict | None:
    """The bid and ask of the whole position, per share (same sign as `mark`): what it could be
    sold / bought for at once, leg by leg. A spread's bid can be negative on wide quotes."""
    q = {float(c["strike"]): (float(c["bid"]), float(c["ask"])) for c in chain
         if c.get("side") == _SIDE[structure] and c.get("strike") is not None
         and c.get("bid") is not None and c.get("ask") is not None}
    legs_ = [long] if structure in SINGLE else \
            [short, long] if kind_of(structure) == "credit" else [long, short]
    if any(k is None or float(k) not in q for k in legs_):
        return None
    got = [q[float(k)] for k in legs_]
    bid, ask = got[0] if len(got) == 1 else (got[0][0] - got[1][1], got[0][1] - got[1][0])
    return {"bid": round(bid, 2), "ask": round(ask, 2)}


def spread_mid(chain: list[dict], call: str, short: float, long: float) -> float | None:
    return mark(chain, call, short, long)


def pnl(entry: float, exit_: float, qty: int = 1, kind: str = "credit") -> float:
    """Dollars: credit keeps what it sold for less what it cost to close; debit the reverse."""
    per = float(entry) - float(exit_) if kind == "credit" else float(exit_) - float(entry)
    return round(per * 100 * int(qty), 2)


def intrinsic(trade: dict, spot: float) -> float:
    """What the spread is worth at expiry, capped at the width. Settles a position whose
    options expired before it was closed."""
    st = trade["structure"]
    if st in SINGLE:                                   # a long option: no cap
        k = float(trade["long_strike"])
        return round(max((float(spot) - k) if st == "buy_call" else (k - float(spot)), 0.0), 2)
    short, long_ = float(trade["short_strike"]), float(trade["long_strike"])
    spot = float(spot)
    itm = {"sell_bull_put": short - spot, "sell_bear_call": spot - short,
           "buy_bull_call": spot - long_, "buy_bear_put": long_ - spot}[st]
    return round(min(max(itm, 0.0), abs(short - long_)), 2)


def shown(trade: dict | None) -> dict | None:
    """The user's last paper position today, as the alert rule sees an alert."""
    if not trade:
        return None
    if trade.get("status") == "open":
        return {"call": trade["structure"], "state": "overnight", "acknowledged": True,
                "score": trade.get("entry_conf")}
    if trade.get("exit_reason") == "flip":
        # Closed for a flip whose new side is not open (it could not be priced): it is
        # still owed, so any sell call other than the side just closed re-enters.
        return {"call": trade["structure"], "state": "exit"}
    return {"call": trade.get("exit_call") or "wait", "state": "exit"}


PAGE = 1000                            # PostgREST's default max-rows


async def select_all(table: str, select: str, filters: dict, order: str) -> list | None:
    """Every matching row, page by page (a single read stops at max-rows). None on failure."""
    out: list = []
    while True:
        page = await supabase_admin.select_many(table, select, filters, order=order,
                                                limit=PAGE, offset=len(out))
        if page is None:
            return None
        out += page
        if len(page) < PAGE:
            return out


async def ensure_account(user_id: str) -> dict | None:
    """The user's account row, created with $10,000 on first use. None on a failed read."""
    rows = await supabase_admin.select_many(
        "simmer_paper_accounts", "*", {"user_id": f"eq.{user_id}"})
    if rows is None:
        return None
    if rows:
        return rows[0]
    await supabase_admin.insert_row_ignore_duplicates(
        "simmer_paper_accounts", {"user_id": user_id}, "user_id")
    rows = await supabase_admin.select_many(
        "simmer_paper_accounts", "*", {"user_id": f"eq.{user_id}"})
    return rows[0] if rows else None


KEEP_DAYS = 90


async def roll_off() -> int | None:
    """Delete closed paper trades older than 90 days, folding their P&L, count and wins
    into the account in the same transaction (migration 0049). Runs in the 07:00
    new-day reset. Returns rows deleted, None on failure."""
    res = await supabase_admin._rpc("simmer_paper_roll_off", {"keep_days": KEEP_DAYS})
    if res is None:
        return None
    n = int(res) if isinstance(res, (int, float)) else int((res or [0])[0] or 0)
    if n:
        log.info("[paper] rolled off %d trade(s) older than %d days", n, KEEP_DAYS)
    return n


async def _close(trade: dict, price: float, spot: Any, reason: str, call: str,
                 grade: str | None, bias: str | None = None, q: dict | None = None) -> bool:
    """`q` = the position's bid / ask at this price (`quote`); None = not recorded."""
    return await supabase_admin.update_rows(
        "simmer_paper_trades", {"id": f"eq.{trade['id']}", "status": "eq.open"},
        {"status": "closed", "exit_debit": price, "exit_at": datetime.now(timezone.utc).isoformat(),
         "exit_spot": spot, "exit_reason": reason, "exit_call": call, "exit_grade": grade,
         "exit_bias": bias,
         "exit_bid": (q or {}).get("bid"), "exit_ask": (q or {}).get("ask"),
         "pnl": pnl(trade["entry_credit"], price, trade.get("qty") or 1,
                    trade.get("kind") or kind_of(trade["structure"]))})


# short vs long strike for each vertical: the bought leg is the one further out for a credit
# spread, the one nearer the money for a debit spread
_ORDER = {"sell_bull_put": lambda s, l: s > l, "sell_bear_call": lambda s, l: s < l,
          "buy_bull_call": lambda s, l: l < s, "buy_bear_put": lambda s, l: l > s}


class PaperRefused(ValueError):
    """open_trade was given something it can't book (bad origin/structure/strikes/price)."""


async def open_trade(user_id: str, symbol: str, *, origin: str, structure: str, expiration: str,
                     entry_price: float, short_strike: float | None = None,
                     long_strike: float | None = None, spot: float | None = None,
                     confidence: float | None = None, session_date: str | None = None,
                     variant: str = "base") -> dict | None:
    """Book a paper trade in the user's one paper account, for any origin (spec §10.6).

    origin       'watchlist' (a news signal) or 'move' (a confirmed move, paper only —
                 never copied to a broker). 'rq' is Path B's own pass and isn't booked here.
    structure    credit: sell_bull_put | sell_bear_call (short + long strike);
                 debit:  buy_bull_call | buy_bear_put (short + long strike)
                         buy_call | buy_put (single long option: long_strike only).
    entry_price  per share: the credit received or the debit paid (> 0), 1 contract.
    Returns the new row, or None when it wasn't written (the user's paper account is
    off, the same position is already open for this origin, or a failed write).
    Raises PaperRefused for input it can't book. The live copy (if the user has one)
    follows from the row; close it with close_trade."""
    if origin not in ORIGINS or origin == "rq":
        raise PaperRefused("origin must be 'watchlist' or 'move' (RQ trades are booked by Path B's pass)")
    if structure not in _SIDE:
        raise PaperRefused(f"unknown structure {structure!r}")
    if structure in SINGLE:
        if long_strike is None or short_strike is not None:
            raise PaperRefused(f"{structure} takes long_strike only")
    elif short_strike is None or long_strike is None:
        raise PaperRefused(f"{structure} needs a short and a long strike")
    elif not _ORDER[structure](float(short_strike), float(long_strike)):
        raise PaperRefused(f"{structure}: strikes in the wrong order (short {short_strike}, long {long_strike})")
    if variant not in VARIANTS:
        raise PaperRefused(f"variant must be one of {VARIANTS}")
    try:
        price = round(float(entry_price), 2)
    except (TypeError, ValueError):
        raise PaperRefused("entry_price must be a number") from None
    if not price > 0:
        raise PaperRefused("entry_price must be > 0")
    acct = await ensure_account(str(user_id))
    if not acct or not acct.get("paper_enabled"):
        return None
    sym = str(symbol).upper()
    row = {"user_id": str(user_id), "symbol": sym,
           "session_date": session_date or datetime.now(ZoneInfo("America/New_York")).date().isoformat(),
           "structure": structure, "kind": kind_of(structure), "variant": variant, "origin": origin,
           "expiration": str(expiration)[:10],
           "short_strike": None if short_strike is None else float(short_strike),
           "long_strike": float(long_strike), "qty": 1, "entry_credit": price,
           "entry_at": datetime.now(timezone.utc).isoformat(),
           "entry_conf": None if confidence is None else round(float(confidence), 2),
           "entry_spot": spot, "status": "open", "source": "live"}
    try:
        if not await supabase_admin.insert_unique("simmer_paper_trades", row):
            return None                                    # already open for this origin
    except supabase_admin.RowRefused as e:
        log.warning("[paper] %s %s refused: %s", origin, sym, e)
        return None
    for _ in range(3):                                     # the booked row, with its id
        got = await supabase_admin.select_many(
            "simmer_paper_trades", "*",
            {"user_id": f"eq.{user_id}", "symbol": f"eq.{sym}", "origin": f"eq.{origin}",
             "kind": f"eq.{row['kind']}", "variant": f"eq.{variant}", "status": "eq.open"})
        if got:
            return got[0]
    # booked but not read back: the 15:55 sweep still closes it
    log.warning("[paper] %s %s booked but not read back", origin, sym)
    return None


async def close_trade(trade_id: str, exit_price: float, *, reason: str = "exit",
                      spot: float | None = None) -> bool:
    """Close one open paper trade at `exit_price` per share (the debit paid to close a
    credit spread, or what a debit position sold for). P&L is computed here. True when
    it closed; False if it was already closed or the write failed. Path B's own RQ
    trades are closed by its pass — this is for the other origins."""
    if reason not in EXIT_REASONS:
        raise PaperRefused(f"reason must be one of {EXIT_REASONS}")
    try:
        price = round(float(exit_price), 2)
    except (TypeError, ValueError):
        raise PaperRefused("exit_price must be a number") from None
    if price < 0:
        raise PaperRefused("exit_price must be >= 0")
    got = await supabase_admin.select_many("simmer_paper_trades", "*",
                                           {"id": f"eq.{trade_id}", "status": "eq.open"})
    if not got:
        return False
    t = got[0]
    if t.get("origin") == "rq":
        raise PaperRefused("RQ trades are closed by Path B's pass")
    return bool(await _close(t, price, spot, reason, t["structure"], None))


_biases_seen: dict[str, Any] = {"session": None, "biases": {}}


def _remember_biases(session: str, got: dict) -> dict:
    _biases_seen.update(session=session, biases=got)
    return got


_bias_rows: dict[str, set] = {}


async def _record_default_bias(session: str, users: set[str]) -> None:
    """Write today's default (on, Auto) for users who chose nothing, so the day's record says
    what was applied. A row the user saved is never touched."""
    from .simmer_watcher import BIAS_DEFAULT
    seen = _bias_rows.get(session) or set()
    for uid in sorted(users - seen):
        if await supabase_admin.insert_row_ignore_duplicates(
                "simmer_market_bias", {"user_id": uid, "session_date": session, **BIAS_DEFAULT},
                "user_id,session_date"):
            seen.add(uid)
    _bias_rows.clear()
    _bias_rows[session] = seen


def _last_biases(session: str) -> dict:
    """The last good bias read today — what a failed read stamps instead of "none"."""
    return _biases_seen["biases"] if _biases_seen["session"] == session else {}


async def wind_down_others(provider, session: str, closing: bool, after_close: bool,
                           early: bool = False) -> int:
    """Path A2's watchlist paper trades open and close through
    open_trade/close_trade; this is their backstop, same rule as RQ: an expired one settles
    at its expiry day's close, and every one still open is closed at 15:55 (live closes its
    copy then too). `early`: the options haven't settled after the open yet. Returns trades
    closed."""
    expired_only = not closing
    trades = await select_all(
        "simmer_paper_trades", "*",
        {"status": "eq.open", "source": "eq.live", "origin": "neq.rq"}, "entry_at.asc,id.asc")
    if not trades:
        return 0
    chains: dict[tuple[str, str], list] = {}
    spots: dict[str, Any] = {}
    done = 0
    for t in trades:
        sym, exp_day = t["symbol"], str(t["expiration"])[:10]
        try:
            if exp_day < session:
                px = await close_on(provider, sym, exp_day)
                v = intrinsic(t, px) if px else None
                if v is not None and await _close(t, v, px, "expired", t["structure"], None,
                                                  q={"bid": v, "ask": v}):      # settled: no gap
                    done += 1
                continue
            if expired_only and (early or str(t.get("session_date") or session)[:10] >= session):
                continue                       # (one left from an earlier session closes now)
            if (sym, exp_day) not in chains:
                chains[(sym, exp_day)] = await provider.live_chain(sym, exp_day) or []
            if sym not in spots:
                spots[sym] = (await provider.live_quote(sym) or {}).get("last")
            at = (chains[(sym, exp_day)], t["structure"],
                  None if t.get("short_strike") is None else float(t["short_strike"]),
                  float(t["long_strike"]))
            v, q = mark(*at), quote(*at)
            if v is None and exp_day == session and after_close and spots[sym]:
                v = intrinsic(t, float(spots[sym]))
                q = {"bid": v, "ask": v}
            if v is None:
                log.warning("[paper] no quote to close %s %s (%s) — retrying", sym, t["structure"], t.get("origin"))
                continue
            if await _close(t, v, spots[sym], "close", t["structure"], None, q=q):
                done += 1
        except Exception as e:                             # noqa: BLE001 — one name never stops the rest
            log.warning("[paper] closing %s %s failed: %s", sym, t.get("origin"), e)
    return done


async def run(provider, session: str, now_et: datetime, open_: bool) -> int:
    """One paper-trading pass, right after the alert fan-out. Returns trades opened + closed."""
    from .simmer_watcher import _overnight_alert_action, market_biases   # the alert's own rule
    ch, cm = await session_close(provider, session)
    minute = now_et.hour * 60 + now_et.minute
    after_close = minute >= ch * 60 + cm
    closing = minute >= ch * 60 + cm - CLOSE_BEFORE_MIN
    early = minute < OPTIONS_FROM_MIN
    others = await wind_down_others(provider, session, closing, after_close, early)
    accounts = await select_all("simmer_paper_accounts", "user_id,paper_enabled", {}, "user_id.asc")
    trades = await select_all(
        "simmer_paper_trades", "*",
        {"or": f"(status.eq.open,session_date.eq.{session})", "source": "eq.live", "origin": "eq.rq"},
        "entry_at.asc,id.asc")
    if accounts is None or trades is None:
        log.warning("[paper] account/trade read failed — skipping this tick")
        return others
    users = sorted(str(a["user_id"]) for a in accounts)
    enabled = {str(a["user_id"]) for a in accounts if a.get("paper_enabled")}
    Key = tuple[str, str, str]
    credit: dict[Key, dict] = {}            # the newest credit position today (or still open)
    debit: dict[Key, dict] = {}             # the open debit shadow
    for t in trades:
        k = (str(t["user_id"]), t["symbol"], t.get("variant") or "base")
        if (t.get("kind") or "credit") == "credit":
            credit[k] = t                                  # entry_at asc → the newest wins
        elif t["status"] == "open":
            debit[k] = t

    rows: dict[str, dict] = {}
    lives: dict[str, dict] = {}              # every name's state, for the grade a trade closes with
    if (open_ and not closing) or any(t["status"] == "open" for t in trades):
        day_rows = await supabase_admin.list_simmer_overnight(session) or []
        lives = {str(r["symbol"]).upper(): (r.get("verdict") or {}).get("live") or {}
                 for r in day_rows}
    if open_ and not closing:
        max_gap = float(simmer_config.overnight_drift().get("max_gap_sec", 900))
        now = datetime.now(timezone.utc)
        for r in day_rows:
            live = (r.get("verdict") or {}).get("live") or {}
            if live.get("call") and combiner.seconds_since(live.get("read_at"), now) <= max_gap:
                rows[str(r["symbol"]).upper()] = r
    owners: set[tuple[str, str]] = set()
    biases: dict[str, dict] = {}
    bias_ok = True
    if rows:
        watch = await select_all(
            "simmer_watchlist", "user_id,symbol,overrides",
            {"symbol": f"in.({','.join(sorted(rows))})", "active": "eq.true"}, "id.asc")
        if watch is None:
            log.warning("[paper] watchlist read failed — skipping this tick")
            return others
        owners = {(str(w["user_id"]), str(w["symbol"]).upper())
                  for w in watch if supabase_admin.has_rq_overlay(w)}
        # Every Simmer user has an account (seeded, or made on first visit); one who
        # joined today gets theirs the moment they hold an RQ name — paper on.
        for uid in sorted({u for u, _ in owners} - set(users)):
            if await supabase_admin.insert_row_ignore_duplicates(
                    "simmer_paper_accounts", {"user_id": uid}, "user_id"):
                users.append(uid)
                enabled.add(uid)
        got = await market_biases(session, set(users))
        if got is None:       # base trades go on; the bias view waits for the next tick
            log.warning("[paper] market-bias read failed — bias view skipped this tick")
            bias_ok = False
            biases = _last_biases(session)          # stamps: the last good read
        else:
            biases = _remember_biases(session, got)
            await _record_default_bias(session, set(users))
    cfg = simmer_config.overnight_alert()

    # credit decisions: symbol → [(what, key, position, call, why)], what = open|exit|flip|close
    todo: dict[str, list[tuple[str, Key, dict | None, str]]] = {}
    keys: set[Key] = set(debit)
    for uid in users:
        syms = {s for (u, s, _) in set(credit) | set(debit) if u == uid} | \
               {s for (u, s) in owners if u == uid}
        for sym in sorted(syms):
            for variant in VARIANTS:
                k = (uid, sym, variant)
                keys.add(k)
                if variant == "bias" and not bias_ok:
                    continue
                t = credit.get(k)
                is_open = bool(t and t["status"] == "open")
                # expired: settle it now. Left from an earlier session (its close had no quote):
                # close it at the first live quote, not at this session's end
                if is_open and (str(t["expiration"]) < session
                                or str(t.get("session_date") or session)[:10] < session):
                    todo.setdefault(sym, []).append(("close", k, t, "close"))
                    continue
                if closing or sym not in rows or ((uid, sym) not in owners and not is_open):
                    if is_open and closing:
                        todo.setdefault(sym, []).append(("close", k, t, "close"))
                    continue
                live = rows[sym]["verdict"]["live"]
                if variant == "bias":
                    b = biases.get(uid) or {}
                    call, conf, _ = combiner.biased_call(
                        live, b.get("label"), now_et, t["structure"] if is_open else None,
                        b.get("early_close", False))
                else:
                    call, conf = str(live["call"]), float(live.get("confidence") or 0)
                action = _overnight_alert_action(call, conf, shown(t), cfg)
                if action == "enter" and uid not in enabled:      # paper off: only wind down
                    if is_open:
                        todo.setdefault(sym, []).append(("exit", k, t, call))
                elif action == "enter":
                    todo.setdefault(sym, []).append(("flip" if is_open else "open", k, t, call))
                elif action == "exit" and is_open:
                    todo.setdefault(sym, []).append(("exit", k, t, call))
    def shadow_due(k: Key) -> bool:
        """A credit open with no shadow, that may still get one (spec §9.3)."""
        c = credit.get(k)
        return bool(c and c["status"] == "open" and not debit.get(k) and not closing
                    and k[0] in enabled and combiner.seconds_since(
                        c.get("entry_at"), datetime.now(timezone.utc)) <= SHADOW_WINDOW_SEC
                    and (k[2] != "bias" or bias_ok))

    def stray(d: dict, c: dict | None, c_open: str | None) -> bool:
        """A debit that isn't the twin of the credit open now (a leftover from an earlier
        session never becomes today's twin)."""
        return (d["structure"] != TWIN.get(c_open)
                or str(d.get("session_date") or session)[:10] != str(c.get("session_date") or session)[:10]
                or str(d["expiration"])[:10] != str(c["expiration"])[:10])

    for k in keys:                       # a debit shadow out of step with its credit → fix it
        c, d = credit.get(k), debit.get(k)
        c_open = c["structure"] if c and c["status"] == "open" else None
        if (d and stray(d, c, c_open)) or shadow_due(k):
            todo.setdefault(k[1], [])
    if not todo:
        return others
    if not rows:            # closing / settling only: still stamp the bias at exit
        got = await market_biases(session, set(users))
        biases = _remember_biases(session, got) if got is not None else _last_biases(session)

    done = others
    for sym, jobs in todo.items():
        row = rows.get(sym) or {}
        live = (row.get("verdict") or {}).get("live") or {}
        grade_now = live.get("grade")

        def bias_of(uid: str) -> dict:
            """The market bias stamped on a row (recorded all day; it acts from 10:00)."""
            return biases.get(uid) or {}

        def grade_of(t: dict) -> str | None:
            """The last grade of the call this trade is on (a debit follows its credit's)."""
            return combiner.held_grade(lives.get(sym), CREDIT_OF.get(t["structure"], t["structure"]))
        spot = None
        try:
            spot = (await provider.live_quote(sym)).get("last")
        except Exception:                                  # noqa: BLE001
            pass
        chains: dict[str, list[dict]] = {}

        async def chain_for(exp: str) -> list[dict]:
            if exp not in chains:
                try:
                    chains[exp] = await provider.live_chain(sym, exp)
                except Exception as e:                     # noqa: BLE001
                    log.warning("[paper] chain %s %s failed: %s", sym, exp, e)
                    chains[exp] = []
            return chains[exp]

        async def value(t: dict) -> tuple[float | None, dict | None]:
            """What it is worth now, and its bid / ask (the same price twice once settled)."""
            exp_day = str(t["expiration"])
            if exp_day < session:                          # expired: that day's close settles it
                px = await close_on(provider, sym, exp_day)
                v = intrinsic(t, px) if px else None
                return v, {"bid": v, "ask": v}
            if early:                                      # opening quotes price nothing
                return None, None
            at = (await chain_for(exp_day), t["structure"],
                  float(t["short_strike"]), float(t["long_strike"]))
            v, q = mark(*at), quote(*at)
            if v is None and exp_day == session and after_close and spot:
                v = intrinsic(t, spot)                     # expiring now: the close settles it
                q = {"bid": v, "ask": v}
            return v, q

        async def open_new(k: Key, structure: str, exp: str | None = None) -> dict | None:
            exp = exp or str(row.get("expiration") or session)
            if too_late_to_open(exp, session, minute, ch * 60 + cm):
                return None                                # the call stands; there is just no new trade
            chain = await chain_for(exp)
            pick = legs(spot, chain, structure) if spot and structure in _SIDE else None
            price = mark(chain, structure, *pick) if pick else None
            if not pick or price is None or price <= 0:
                log.warning("[paper] no tradeable %s on %s — retrying", structure, sym)
                return None
            q = quote(chain, structure, *pick) or {}
            new = {"user_id": k[0], "symbol": sym, "session_date": session,
                   "structure": structure, "kind": kind_of(structure), "variant": k[2],
                   "expiration": exp, "short_strike": pick[0], "long_strike": pick[1], "qty": 1,
                   "entry_credit": price, "entry_at": datetime.now(timezone.utc).isoformat(),
                   "entry_bid": q.get("bid"), "entry_ask": q.get("ask"),
                   "entry_conf": round(float(live.get("confidence") or 0), 2),
                   "entry_spot": spot, "entry_grade": grade_now, "status": "open",
                   # the user's market bias at entry, stamped on both views (spec §9.5)
                   "entry_bias": bias_of(k[0]).get("label"), "bias_mode": bias_of(k[0]).get("mode"),
                   "bias_source": bias_of(k[0]).get("source"),
                   "bias_changes": bias_of(k[0]).get("changes")}
            return new if await supabase_admin.insert_row("simmer_paper_trades", new) else None

        why_closed: dict[Key, tuple[str, str]] = {}
        for what, k, t, call in jobs:
            if what in ("close", "exit", "flip") and t:
                px, q = await value(t)
                if px is None:
                    log.warning("[paper] no quote to close %s %s — retrying", sym, t["structure"])
                    continue
                if not await _close(t, px, spot, what, call, grade_of(t), bias_of(k[0]).get("label"), q):
                    continue
                credit[k] = {**t, "status": "closed", "exit_reason": what, "exit_call": call}
                why_closed[k] = (what, call)
                done += 1
            if what in ("open", "flip"):
                new = await open_new(k, call)
                if new:
                    credit[k] = new
                    done += 1

        # Debit shadows follow their credit: open while it is open, closed when it closes.
        for k in [k for k in keys if k[1] == sym]:
            c, d = credit.get(k), debit.get(k)
            c_open = c["structure"] if c and c["status"] == "open" else None
            want = TWIN.get(c_open) if c_open else None
            if d and stray(d, c, c_open):
                px, q = await value(d)
                if px is None:
                    continue
                what, call = why_closed.get(k, ("close" if closing else "exit", "close"))
                if await _close(d, px, spot, what, call, grade_of(d), bias_of(k[0]).get("label"), q):
                    debit.pop(k, None)
                    d = None
                    done += 1
            # A shadow opens with its credit (or on a retry soon after), for a user with paper on
            # — never for a credit that was already open before, at an unrelated price.
            if want and not d and shadow_due(k):
                if await open_new(k, want, str(c["expiration"])):     # same expiry as its credit
                    done += 1
    if done:
        log.info("[paper] %d paper trade(s) placed or closed", done)
    return done
