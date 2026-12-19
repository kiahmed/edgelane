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

Who: the same names the user gets Path B alerts on — their RQ list (watchlist rows with
the overnight overlay) — for every user with the paper account on. A position already
open is still managed and closed if the name leaves that list. Any failed read skips
the tick; a failed price retries on the next one."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from . import simmer_config
from . import simmer_overnight_combiner as combiner
from . import simmer_premium_tracker as pt
from . import supabase_admin

log = logging.getLogger("edgelane.simmer.paper")

STARTING_BALANCE = 10_000
CLOSE_BEFORE_MIN = 5                   # every open position is bought back 5 min before the close
_SIDE = {"sell_bull_put": "put", "sell_bear_call": "call"}
_closes: dict[str, tuple[int, int]] = {}


def _tradier(provider):
    return getattr(provider, "_tradier", None)


async def session_close(provider, day: str) -> tuple[int, int]:
    """Today's real closing time (ET) from Tradier's market calendar: 16:00 normally, 13:00
    on a half day, (0, 0) on a holiday. 16:00 when the calendar can't be read."""
    if day in _closes:
        return _closes[day]
    close = (16, 0)
    tc = _tradier(provider)
    try:
        if tc is not None:
            cal = await tc.market_calendar(int(day[5:7]), int(day[:4]))
            days = (((cal or {}).get("calendar") or {}).get("days") or {}).get("day") or []
            for d in days if isinstance(days, list) else [days]:
                if d.get("date") == day:
                    end = ((d.get("open") or {}).get("end") or "") if d.get("status") == "open" else "00:00"
                    if end:
                        close = (int(end[:2]), int(end[3:5]))
                    _closes[day] = close
    except Exception as e:                                 # noqa: BLE001
        log.warning("[paper] market calendar read failed: %s", e)
    return close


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


def legs(spot: float, chain: list[dict], call: str) -> tuple[float, float] | None:
    """(short, long) strikes: the nearest OTM strike on the sold side and the next one out."""
    otm = pt.pick_otm_side(float(spot), chain, _SIDE[call], n=2)
    return (otm[0], otm[1]) if len(otm) == 2 else None


def spread_mid(chain: list[dict], call: str, short: float, long: float) -> float | None:
    """The vertical's mid (short mid − long mid), or None when a leg has no quote."""
    mids = pt.premium_map(chain, [short, long], _SIDE[call])
    s, l_ = mids.get(pt.strike_key(short)), mids.get(pt.strike_key(long))
    if s is None or l_ is None:
        return None
    return round(s - l_, 2)


def pnl(credit: float, debit: float, qty: int = 1) -> float:
    return round((float(credit) - float(debit)) * 100 * int(qty), 2)


def intrinsic(trade: dict, spot: float) -> float:
    """What the spread is worth at expiry: how far the short strike is in the money, capped
    at the width. Settles a position whose options expired before it was bought back."""
    short, long_ = float(trade["short_strike"]), float(trade["long_strike"])
    itm = short - float(spot) if trade["structure"] == "sell_bull_put" else float(spot) - short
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


async def _close(trade: dict, debit: float, spot: Any, reason: str, call: str) -> bool:
    return await supabase_admin.update_rows(
        "simmer_paper_trades", {"id": f"eq.{trade['id']}", "status": "eq.open"},
        {"status": "closed", "exit_debit": debit, "exit_at": datetime.now(timezone.utc).isoformat(),
         "exit_spot": spot, "exit_reason": reason, "exit_call": call,
         "pnl": pnl(trade["entry_credit"], debit, trade.get("qty") or 1)})


async def run(provider, session: str, now_et: datetime, open_: bool) -> int:
    """One paper-trading pass, right after the alert fan-out. Returns trades opened + closed."""
    from .simmer_watcher import _overnight_alert_action     # the alert's own rule
    ch, cm = await session_close(provider, session)
    cut = ch * 60 + cm - CLOSE_BEFORE_MIN
    after_close = now_et.hour * 60 + now_et.minute >= ch * 60 + cm
    closing = now_et.hour * 60 + now_et.minute >= cut
    accounts = await select_all("simmer_paper_accounts", "user_id,paper_enabled", {}, "user_id.asc")
    trades = await select_all(
        "simmer_paper_trades", "*",
        {"or": f"(status.eq.open,session_date.eq.{session})", "source": "eq.live"},
        "entry_at.asc,id.asc")
    if accounts is None or trades is None:
        log.warning("[paper] account/trade read failed — skipping this tick")
        return 0
    users = sorted(str(a["user_id"]) for a in accounts)
    enabled = {str(a["user_id"]) for a in accounts if a.get("paper_enabled")}
    last: dict[tuple[str, str], dict] = {}
    for t in trades:
        last[(str(t["user_id"]), t["symbol"])] = t       # entry_at asc → the newest wins

    rows: dict[str, dict] = {}
    if open_ and not closing:
        max_gap = float(simmer_config.overnight_drift().get("max_gap_sec", 900))
        now = datetime.now(timezone.utc)
        for r in await supabase_admin.list_simmer_overnight(session) or []:
            live = (r.get("verdict") or {}).get("live") or {}
            if live.get("call") and combiner.seconds_since(live.get("read_at"), now) <= max_gap:
                rows[str(r["symbol"]).upper()] = r
    owners: set[tuple[str, str]] = set()
    if rows:
        watch = await select_all(
            "simmer_watchlist", "user_id,symbol,overrides",
            {"symbol": f"in.({','.join(sorted(rows))})", "active": "eq.true"}, "id.asc")
        if watch is None:
            log.warning("[paper] watchlist read failed — skipping this tick")
            return 0
        owners = {(str(w["user_id"]), str(w["symbol"]).upper())
                  for w in watch if supabase_admin.has_rq_overlay(w)}
        # Every Simmer user has an account (seeded, or made on first visit); one who
        # joined today gets theirs the moment they hold an RQ name — paper on.
        for uid in sorted({u for u, _ in owners} - set(users)):
            if await supabase_admin.insert_row_ignore_duplicates(
                    "simmer_paper_accounts", {"user_id": uid}, "user_id"):
                users.append(uid)
                enabled.add(uid)
    cfg = simmer_config.overnight_alert()

    # symbol → [(what, user, their position)], what = open | exit | flip | close
    todo: dict[str, list[tuple[str, str, dict | None]]] = {}
    for uid in users:
        for sym in sorted({s for (u, s) in set(last) | owners if u == uid}):
            t = last.get((uid, sym))
            is_open = bool(t and t["status"] == "open")
            if is_open and str(t["expiration"]) < session:        # expired: settle it now
                todo.setdefault(sym, []).append(("close", uid, t))
                continue
            if closing or sym not in rows or ((uid, sym) not in owners and not is_open):
                if is_open and closing:
                    todo.setdefault(sym, []).append(("close", uid, t))
                continue
            live = rows[sym]["verdict"]["live"]
            action = _overnight_alert_action(
                str(live["call"]), float(live.get("confidence") or 0), shown(t), cfg)
            if action == "enter" and uid not in enabled:      # paper off: only wind down
                if is_open:
                    todo.setdefault(sym, []).append(("exit", uid, t))
            elif action == "enter":
                todo.setdefault(sym, []).append(("flip" if is_open else "open", uid, t))
            elif action == "exit" and is_open:
                todo.setdefault(sym, []).append(("exit", uid, t))
    if not todo:
        return 0

    done = 0
    for sym, jobs in todo.items():
        row = rows.get(sym) or {}
        live = (row.get("verdict") or {}).get("live") or {}
        call = str(live.get("call") or "close")
        spot = None
        try:
            spot = (await provider.quote(sym)).get("last")
        except Exception:                                  # noqa: BLE001
            pass
        chains: dict[str, list[dict]] = {}

        async def chain_for(exp: str) -> list[dict]:
            if exp not in chains:
                try:
                    chains[exp] = await provider.chain(sym, exp)
                except Exception as e:                     # noqa: BLE001
                    log.warning("[paper] chain %s %s failed: %s", sym, exp, e)
                    chains[exp] = []
            return chains[exp]

        for kind, uid, t in jobs:
            if kind in ("close", "exit", "flip") and t:
                exp_day = str(t["expiration"])
                if exp_day < session:                  # expired: settle at that day's close
                    px = await close_on(provider, sym, exp_day)
                    debit = intrinsic(t, px) if px else None
                else:
                    debit = spread_mid(await chain_for(exp_day), t["structure"],
                                       float(t["short_strike"]), float(t["long_strike"]))
                    if debit is None and exp_day == session and after_close and spot:
                        debit = intrinsic(t, spot)     # expiring now: the closing price settles it
                if debit is None:
                    log.warning("[paper] no quote to close %s %s — retrying", sym, t["structure"])
                    continue
                reason = {"close": "close", "exit": "exit", "flip": "flip"}[kind]
                if not await _close(t, debit, spot, reason, call):
                    continue
                done += 1
            if kind in ("open", "flip"):
                exp = str(row.get("expiration") or session)
                chain = await chain_for(exp)
                pick = legs(spot, chain, call) if spot and call in _SIDE else None
                credit = spread_mid(chain, call, *pick) if pick else None
                if not pick or credit is None or credit <= 0:
                    log.warning("[paper] no tradeable %s on %s — retrying", call, sym)
                    continue
                if await supabase_admin.insert_row("simmer_paper_trades", {
                        "user_id": uid, "symbol": sym, "session_date": session,
                        "structure": call, "expiration": exp,
                        "short_strike": pick[0], "long_strike": pick[1], "qty": 1,
                        "entry_credit": credit, "entry_at": datetime.now(timezone.utc).isoformat(),
                        "entry_conf": round(float(live.get("confidence") or 0), 2),
                        "entry_spot": spot}):
                    done += 1
    if done:
        log.info("[paper] %d paper trade(s) placed or closed", done)
    return done
