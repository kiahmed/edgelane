"""Simmer live trading (docs/simmer_path_b_spec.md §10).

A user picks ONE live account (or none) in the Broker tab and tests it. While the test is
green, every credit spread their paper account opens — in the view their settings choose:
"with market bias" when today's bias is on, the base view when it is off — is also placed
for real, 1 contract, and bought back when that paper trade closes (engine exit, flip, or
3:55). Paper trading itself is unchanged.

Accounts:
  house      the house Tradier (the backend's own token) — admins only
  tradier    one of the user's own broker_configs rows (Tradier)
  snaptrade  an account in the user's SnapTrade connections (E*TRADE linked in Reflex, or
             one connected here)
  webull     selectable, but its test fails: no live orders on Webull yet

Orders: entry = one 2-leg LIMIT order at the paper credit less a cent, cancelled if not
filled in ENTRY_WAIT_SEC (the paper trade goes on either way). Exit = one 2-leg LIMIT at
the spread's live mid, moved to the new mid every CLOSE_STEP_SEC while it is unfilled. It
goes to MARKET only in the last MARKET_EXIT_BEFORE_MIN minutes of the session, for what the
5-minutes-before-close exit didn't fill. Only one order per position is ever working: a
re-price cancels first and re-sends once the broker confirms the cancel.

Manual control: if the user edits or cancels one of these orders at the broker, Simmer
leaves that position alone (`manual_at`) and only closes it, if the account still holds it,
5 minutes before the session close. A position the user closed on their own is booked at the
price their order filled at: the broker lists every order, so it is found by its contracts.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from . import simmer_hours
from . import simmer_quotes
from . import simmer_snaptrade as snap
from . import supabase_admin
from .broker_resolver import EXECUTION_HTTP_TIMEOUT_SEC, _clean_account_id
from .config import get_settings
from .order_builder import Leg, build_tradier_order_payload, occ_symbol
from .tradier_client import TradierClient

log = logging.getLogger("edgelane.market.simmer_live")

QTY = 1
ENTRY_WAIT_SEC = 180            # an unfilled entry is cancelled after this
MIRROR_WINDOW_SEC = 300         # only paper opens this fresh go live (no late entries)
CLOSE_STEP_SEC = 60             # an unfilled exit is re-priced this often
CLOSE_TRIES_ALERT = 6           # failed exit sends before the admin is emailed
MARKET_EXIT_BEFORE_MIN = 3      # exits go at market this long before the session close
STUCK_SEC = 600                 # an entry/exit still unsettled this long → email the operator (once)
SEND_CLOCK_SLACK_SEC = 5        # broker vs our clock, when matching a send by time placed
RETEST_EVERY_SEC = 300          # a "waiting" test re-runs at most this often (market open only)
TEST_SYMBOL = "SPY"
TARGETS = ("house", "tradier", "webull", "snaptrade")
_SIDE = {"sell_bull_put": "put", "sell_bear_call": "call",           # credit verticals
         "buy_bull_call": "call", "buy_bear_put": "put",           # debit verticals
         "buy_call": "call", "buy_put": "put"}                     # single long options
_SINGLE = ("buy_call", "buy_put")


def kind_of(structure: str) -> str:
    return "debit" if structure.startswith("buy_") else "credit"
_DONE = ("filled", "cancelled", "rejected", "expired")


class LiveError(Exception):
    """uncertain=True: no clear answer from the broker — the order may have gone through."""
    def __init__(self, msg: str, uncertain: bool = False):
        super().__init__(msg)
        self.uncertain = uncertain


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(ts: Any) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _age(ts: Any, now: datetime) -> float:
    t = _parse(ts)
    return math.inf if t is None else (now - t).total_seconds()


def _earlier_session(ts: Any, now_et: datetime) -> bool:
    """Sent before today's session (ET)? A DAY order from then can't still be working."""
    t = _parse(ts)
    return t is not None and t.astimezone(now_et.tzinfo or timezone.utc).date() < now_et.date()


def admin_ids() -> set[str]:
    return {x.strip() for x in (get_settings().simmer_admin_user_ids or "").split(",") if x.strip()}


def is_admin(uid: str) -> bool:
    return str(uid) in admin_ids()


def cents_down(x: float) -> float:
    return max(0.01, math.floor(round(x * 100, 6)) / 100)


def cents_up(x: float) -> float:
    return math.ceil(round(x * 100, 6)) / 100


def _is_debit(o: dict) -> bool:
    return (o.get("kind") or kind_of(o["structure"])) == "debit"


def entry_limit(t: dict) -> float:
    """1¢ better than paper: a credit asks 1¢ less, a debit bids 1¢ more."""
    px = float(t["entry_credit"])
    return cents_up(px + 0.01) if _is_debit(t) else cents_down(px - 0.01)


def exit_limit(o: dict, mid: float) -> float:
    """The exit LIMIT: the spread's live mid, to the cent (never under 1¢)."""
    return cents_down(mid) if _is_debit(o) else max(0.01, cents_up(mid))


def live_pnl(o: dict, open_fill, close_fill) -> Optional[float]:
    if open_fill is None or close_fill is None:
        return None
    per = float(open_fill) - float(close_fill)
    return round((-per if _is_debit(o) else per) * 100 * int(o.get("qty") or QTY), 2)


# ---- a broker handle ---------------------------------------------------------------------
@dataclass
class Handle:
    target: str
    label: str
    tradier: Optional[TradierClient] = None
    account: str = ""
    pu: str = ""
    secret: str = field(default="", repr=False)

    async def close(self) -> None:
        if self.tradier is not None:
            try:
                await self.tradier.close()
            except Exception:                              # noqa: BLE001
                pass


async def handle_for(uid: str, sel: dict, existing: bool = False) -> Handle:
    """A broker handle for a live-account row (or a live order row: same columns).
    existing=True: for an order already at the broker — the admin check is skipped, so a
    position is always closed through the account it was opened on."""
    target = sel.get("target")
    label = sel.get("label") or ""
    if target == "house":
        if not existing and not is_admin(uid):
            raise LiveError("The house account is for admins only.")
        s = get_settings()
        if not s.active_tradier_token:
            raise LiveError("The house Tradier token isn't configured.")
        client = TradierClient(base_url=s.tradier_base_url, token=s.active_tradier_token,
                               timeout=EXECUTION_HTTP_TIMEOUT_SEC)
        account = s.active_account_id
    elif target == "tradier":
        cfg = await supabase_admin.get_broker_config(uid, sel.get("broker_config_id")) \
            if sel.get("broker_config_id") else None
        if not cfg or (cfg.get("broker") or "tradier") != "tradier" or not cfg.get("tradier_token"):
            raise LiveError("That Tradier connection is gone. Pick the account again.")
        base = ("https://sandbox.tradier.com" if (cfg.get("tradier_env") or "").lower() == "sandbox"
                else "https://api.tradier.com")
        client = TradierClient(base_url=base, token=cfg["tradier_token"], timeout=EXECUTION_HTTP_TIMEOUT_SEC)
        account = _clean_account_id(cfg.get("tradier_account_id")) or ""
    elif target == "snaptrade":
        if not snap.configured():
            raise LiveError("SnapTrade isn't set up on this server yet.")
        try:
            got = await snap.user(uid)
        except snap.SnapTradeError as e:
            raise LiveError(e.public) from None
        if not got or not sel.get("snaptrade_account_id"):
            raise LiveError("That broker link is gone. Connect it again.")
        return Handle("snaptrade", label, pu=got[0], secret=got[1], account=str(sel["snaptrade_account_id"]))
    elif target == "webull":
        raise LiveError("Live orders on Webull aren't supported in Simmer yet.")
    else:
        raise LiveError("No live account is selected.")
    if not account:
        try:
            account = await client.resolve_account_id()
        except Exception as e:                             # noqa: BLE001
            await client.close()
            raise LiveError(f"Couldn't read the Tradier account: {str(e)[:120]}") from None
    if not account:
        await client.close()
        raise LiveError("Couldn't find a Tradier account for that login.")
    return Handle(target, label, tradier=client, account=str(account))


def spread_legs(t: dict, closing: bool) -> list[tuple[str, str]]:
    """[(occ, action)] to open or to close. The first leg is the one that makes the
    position (the short leg of a credit spread, the long leg of a debit position)."""
    side = _SIDE[t["structure"]]
    exp = str(t["expiration"])[:10]
    long_ = occ_symbol(t["symbol"], exp, side, float(t["long_strike"]))
    if t["structure"] in _SINGLE:
        return [(long_, "SELL_TO_CLOSE" if closing else "BUY_TO_OPEN")]
    short = occ_symbol(t["symbol"], exp, side, float(t["short_strike"]))
    if kind_of(t["structure"]) == "debit":
        if closing:
            return [(long_, "SELL_TO_CLOSE"), (short, "BUY_TO_CLOSE")]
        return [(long_, "BUY_TO_OPEN"), (short, "SELL_TO_OPEN")]
    if closing:
        return [(short, "BUY_TO_CLOSE"), (long_, "SELL_TO_CLOSE")]
    return [(short, "SELL_TO_OPEN"), (long_, "BUY_TO_OPEN")]


def pays(kind: str, closing: bool) -> bool:
    """Is this order a debit (we pay)? Opening a debit position, or closing a credit one."""
    return (kind == "debit") != closing


def _tradier_payload(h: Handle, symbol: str, legs, limit, debit: bool, preview: bool, tag: str) -> dict:
    if len(legs) == 1:                                 # a single option: Tradier's "option" class
        occ, act = legs[0]
        p = {"class": "option", "symbol": symbol.upper(), "option_symbol": occ, "side": act.lower(),
             "quantity": str(QTY), "type": "market" if limit is None else "limit", "duration": "day"}
        if limit is not None:
            p["price"] = f"{float(limit):.2f}"
        if preview:
            p["preview"] = "true"
        if tag:
            p["tag"] = tag
        return p
    tl = [Leg(side="call", strike=0.0, action=act.lower(), quantity=QTY, occ_symbol=occ) for occ, act in legs]
    kind = "market" if limit is None else ("debit" if debit else "credit")
    return build_tradier_order_payload(account_id=h.account, symbol=symbol, legs=tl, order_type=kind,
                                       limit_price=limit, preview=preview, tag=tag)


def _tradier_errors(resp: dict) -> Optional[str]:
    errs = (resp or {}).get("errors")
    if errs:
        e = errs.get("error") if isinstance(errs, dict) else errs
        return "; ".join(map(str, e)) if isinstance(e, list) else str(e)
    return None


async def submit(h: Handle, symbol: str, legs, limit: Optional[float], closing: bool,
                 send_id: str = "", preview: bool = False, kind: str = "credit") -> str:
    """Send (or, preview=True, only check) an order: a 2-leg spread or a single option.
    Returns the broker's order id ("" for a preview). LiveError with the broker's reason
    when it says no."""
    debit = pays(kind, closing)
    if h.target == "snaptrade":
        effect = "DEBIT" if debit else "CREDIT"
        try:
            if len(legs) == 1:
                if preview:
                    raise LiveError("A single-option preview isn't available here.")
                return await snap.place_option(h.pu, h.secret, h.account, legs[0][0], legs[0][1], QTY,
                                               limit, send_id)
            if preview:
                await snap.impact(h.pu, h.secret, h.account, legs, QTY, limit, effect)
                return ""
            return await snap.place(h.pu, h.secret, h.account, legs, QTY, limit, effect, send_id)
        except snap.SnapTradeError as e:
            # no HTTP answer, or a 5xx: SnapTrade may have passed it on (never for a local refusal)
            raise LiveError(e.public, uncertain=not e.local and (not e.status or e.status >= 500)) from None
    try:                                   # built before sending: a bad payload is a definite refusal
        payload = _tradier_payload(h, symbol, legs, limit, debit, preview,
                                   tradier_tag(send_id) if send_id else "")
    except ValueError as e:
        raise LiveError(f"Order not built: {e}") from None
    try:
        resp = await h.tradier.place_order(h.account, payload)
    except Exception as e:                                 # noqa: BLE001
        m = re.search(r"HTTP (\d{3})", str(e))
        definite = bool(m and 400 <= int(m.group(1)) < 500)   # a 4xx: Tradier said no
        raise LiveError(f"Tradier: {str(e)[:200]}", uncertain=not definite) from None
    err = _tradier_errors(resp)
    order = (resp or {}).get("order") or {}
    if err or (preview and str(order.get("status", "ok")).lower() not in ("ok", "")):
        raise LiveError(f"Tradier: {err or order.get('status')}")
    if preview:
        return ""
    oid = str(order.get("id") or "")
    if not oid:
        raise LiveError("Tradier didn't return an order id.")
    return oid


async def order_state(h: Handle, order_id: str) -> Optional[dict]:
    """{status: filled|partial|working|cancelled|rejected|expired, fill: net price or None}."""
    if h.target == "snaptrade":
        try:
            return await snap.order(h.pu, h.secret, h.account, order_id)
        except snap.SnapTradeError:
            return None
    try:
        o = await h.tradier.get_order(h.account, order_id)
    except Exception:                                      # noqa: BLE001
        return None
    raw = str(o.get("status") or "").lower()
    status = {"filled": "filled", "partially_filled": "partial", "canceled": "cancelled",
              "cancelled": "cancelled", "rejected": "rejected", "error": "rejected",
              "expired": "expired"}.get(raw, "working")
    try:
        fill = abs(float(o["avg_fill_price"])) if o.get("avg_fill_price") not in (None, "") else None
    except (TypeError, ValueError):
        fill = None
    return {"status": status, "raw": raw, "fill": fill, "limit": _order_limit(o)}


def _order_limit(o: dict) -> Optional[float]:
    """The LIMIT price a Tradier order has now (an edit at the broker keeps the order id)."""
    try:
        return abs(float(o["price"])) if o.get("price") not in (None, "") else None
    except (TypeError, ValueError):
        return None


def tradier_tag(send_id: str) -> str:
    """Tradier keeps an order tag (alphanumeric, ≤30): one per send, from its send id."""
    return "sim" + send_id.replace("-", "")[:24]


async def find_sent(h: Handle, o: dict) -> tuple[str, Optional[str]]:
    """Was this row's unresolved send placed? ("found", order id) | ("absent", None) |
    ("unknown", None). Tradier: by its tag. SnapTrade (its records carry no client id): by
    the exact legs, placed at/after the send. Only a list that was read and lacks it is absent."""
    try:
        if h.target == "snaptrade":
            since = (_parse(o.get("send_at")) or _now()) - timedelta(seconds=SEND_CLOCK_SLACK_SEC)
            oid = await snap.find_by_legs(h.pu, h.secret, h.account,
                                          spread_legs(o, o.get("send_kind") == "close"), since)
            return ("found", oid) if oid else ("absent", None)
        tag = tradier_tag(o["send_id"])
        for x in await h.tradier.get_orders(h.account):
            if str(x.get("tag") or "") == tag:
                return "found", str(x.get("id"))
        return "absent", None
    except Exception:                                      # noqa: BLE001
        return "unknown", None


def _tradier_fills(orders: list[dict]) -> list[dict]:
    """Tradier's orders of the day in the shape of snap.fills."""
    def num(v) -> Optional[float]:
        try:
            return None if v in (None, "") else float(v)
        except (TypeError, ValueError):
            return None
    out = []
    for x in orders:
        legs = x.get("leg") or [x]
        got = []
        for lg in legs if isinstance(legs, list) else [legs]:
            q = num(lg.get("exec_quantity"))
            if q is None:
                q = num(lg.get("quantity")) or 0.0 if str(x.get("status") or "").lower() == "filled" else 0.0
            if lg.get("option_symbol") and q > 0:
                got.append((str(lg["option_symbol"]).replace(" ", "").upper(), str(lg.get("side") or "").upper(),
                            q, num(lg.get("avg_fill_price")) or None))
        if got:
            out.append({"id": str(x.get("id") or ""), "placed": _parse(x.get("create_date")), "net": num(x.get("avg_fill_price")), "legs": got})
    return out


def close_price(o: dict, orders: list[dict]) -> tuple[bool, Optional[float]]:
    """(was this position closed, at what price per share) from the account's own filled orders:
    both legs in one order, or each on its own. Each leg is followed from our entry on: more of
    it bought or sold by the user adds to what must be closed, and it is closed once nothing is
    left. The price is that of the first fills covering our quantity; None when not listed."""
    want = {occ: act.split("_")[0] for occ, act in spread_legs(o, True)}        # occ → BUY | SELL
    first = next(iter(want))                                # its price carries the net's sign
    since = _parse(o.get("open_sent_at") or o.get("created_at"))
    if since is None:
        return False, None
    since -= timedelta(seconds=SEND_CLOCK_SLACK_SEC)
    size, entry = float(o.get("qty") or QTY), str(o.get("open_order_id") or "")
    held, left = dict.fromkeys(want, size), dict.fromkeys(want, size)
    paid = dict.fromkeys(want, 0.0)
    known = True
    for x in sorted((x for x in orders if x["placed"] and x["placed"] >= since), key=lambda x: x["placed"]):
        if entry and x["id"] == entry:
            continue                                        # our own entry is the starting point
        whole = len(x["legs"]) == len(want) and {lg[0] for lg in x["legs"]} == set(want)
        # an order's own price stands in for missing leg prices only when it closes all of ours
        use_net = (x["net"] is not None and any(px is None for *_, px in x["legs"])
                   and (len(x["legs"]) == 1 or (whole and all(v >= size for v in left.values()))))
        for occ, act, q, px in x["legs"]:
            if occ not in want or held[occ] <= 0:           # not ours, or closed already
                continue
            if not act.startswith(want[occ]) or "OPEN" in act:
                held[occ] += q if entry else 0.0            # the user added to it
                continue
            held[occ] -= q
            q = min(q, left[occ])
            if q <= 0:
                continue
            left[occ] -= q
            if use_net:
                px = x["net"] if occ == first or not whole else 0.0
            if px is None:
                known = False
            else:
                paid[occ] += q * abs(px)
    if any(v > 0 for v in held.values()):
        return False, None
    if not known:
        return True, None
    return True, round((paid[first] - sum(v for occ, v in paid.items() if occ != first)) / size, 4)


async def user_close(h: Handle, o: dict) -> tuple[bool, Optional[float]]:
    """close_price from the broker's order list; (False, None) when that can't be read."""
    try:
        orders = (await snap.fills(h.pu, h.secret, h.account) if h.target == "snaptrade"
                  else _tradier_fills(await h.tradier.get_orders(h.account)))
        return close_price(o, orders)
    except Exception as e:                                 # noqa: BLE001
        log.warning("[live] orders for %s unreadable: %s", o.get("symbol"), type(e).__name__)
        return False, None


CLOSED_BY_USER = "closed by you at the broker"
PRICE_PENDING = CLOSED_BY_USER + "; its price isn't in the broker's order list"


def _booked(o: dict, fill: Optional[float]) -> dict:
    """The row values for a position the user closed: at their fill, once it is known."""
    return {"close_fill": fill, "pnl": live_pnl(o, o.get("open_fill"), fill),
            "error": PRICE_PENDING if fill is None else CLOSED_BY_USER}


def _short_leg(o: dict) -> str:
    """The leg whose presence in the account means the position is still on."""
    return spread_legs(o, False)[0][0]


async def held_contracts(h: Handle) -> set[str]:
    """Option contracts the account already holds (OCC, no spaces). Raises LiveError if the
    positions can't be read — the caller then doesn't trade."""
    try:
        if h.target == "snaptrade":
            return await snap.option_positions(h.pu, h.secret, h.account)
        return {str(p.get("symbol") or "").replace(" ", "").upper()
                for p in await h.tradier.get_positions(h.account)}
    except snap.SnapTradeError as e:
        raise LiveError(e.public) from None
    except Exception as e:                                 # noqa: BLE001
        raise LiveError(f"Couldn't read the account's positions: {str(e)[:120]}") from None


async def cancel(h: Handle, order_id: str) -> None:
    try:
        if h.target == "snaptrade":
            await snap.cancel(h.pu, h.secret, h.account, order_id)
        else:
            await h.tradier.cancel_order(h.account, order_id)
    except Exception as e:                                 # noqa: BLE001
        log.warning("[live] cancel %s refused: %s", order_id, getattr(e, "public", str(e))[:160])


# ---- accounts a user can pick --------------------------------------------------------------
_acct_cache: dict[str, tuple[float, str]] = {}      # broker config id → (when, account number)
ACCT_CACHE_SEC = 600


async def _tradier_account(uid: str, cfg_id: str) -> str:
    """The Tradier account number a saved connection trades (its stored id if it is one,
    else the login's account). Cached ten minutes; "" if it can't be read."""
    import time
    hit = _acct_cache.get(cfg_id)
    if hit and time.time() - hit[0] < ACCT_CACHE_SEC:
        return hit[1]
    num = ""
    try:
        h = await handle_for(uid, {"target": "tradier", "broker_config_id": cfg_id})
        num = str(h.account)
        await h.close()
    except Exception:                                      # noqa: BLE001
        log.info("[live] couldn't read the account for broker config %s", cfg_id)
    _acct_cache[cfg_id] = (time.time(), num)
    return num


def _ending(num: str) -> str:
    return f"····{num[-4:]}" if num else ""


async def options(uid: str) -> list[dict]:
    """The accounts this user may trade live through (keys: bc:<id> | st:<account id>).
    A user's saved broker connections (the same ones Matrix and Torque use) are listed as
    they are — nothing is copied."""
    out: list[dict] = []
    rows = await supabase_admin.select_many(
        "broker_configs", "id,broker,tradier_env,token_last4,webull_app_key_last4,webull_env",
        {"user_id": f"eq.{uid}"}, order="created_at.asc")
    if rows is None:
        raise LiveError("Couldn't read your brokers. Try again shortly.")
    for r in rows:
        broker = (r.get("broker") or "tradier").lower()
        if broker == "webull":
            out.append({"key": f"bc:{r['id']}", "target": "webull", "label": "Webull",
                        "detail": f"key …{r.get('webull_app_key_last4') or ''} · live orders not supported yet",
                        "group": "mine", "can_trade": False, "broker_config_id": r["id"]})
            continue
        env = r.get("tradier_env") or "production"
        num = await _tradier_account(uid, r["id"])
        out.append({"key": f"bc:{r['id']}", "target": "tradier",
                    "label": " ".join(x for x in ("Tradier", _ending(num)) if x),
                    "detail": env if num else f"{env} · account not readable",
                    "group": "mine", "can_trade": True, "broker_config_id": r["id"]})
    if snap.configured():
        try:
            got = await snap.user(uid)
        except snap.SnapTradeError as e:
            got = None
            out.append({"key": "st:error", "target": "snaptrade", "label": "Linked brokers",
                        "detail": e.public, "group": "linked", "can_trade": False})
        if got:
            try:
                for a in await snap.accounts(*got):
                    out.append({"key": f"st:{a['id']}", "target": "snaptrade",
                                "label": " ".join(x for x in (a["broker"], a["mask"].replace("…", "····")) if x),
                                "detail": " · ".join(x for x in (a["name"],
                                                                 "" if a["trade"] else "view only",
                                                                 "needs reconnecting" if a["disabled"] else "") if x),
                                "group": "linked", "can_trade": a["trade"] and not a["disabled"],
                                "snaptrade_account_id": a["id"],
                                "reconnect": a["connection"] if a["disabled"] else None})
            except snap.SnapTradeError as e:
                out.append({"key": "st:error", "target": "snaptrade", "label": "Linked brokers",
                            "detail": e.public, "group": "linked", "can_trade": False})
    return out


async def get_selection(uid: str) -> Optional[dict]:
    rows = await supabase_admin.select_many("simmer_live_accounts", "*", {"user_id": f"eq.{uid}"})
    if rows is None:
        raise LiveError("Couldn't read your live account. Try again.")
    return rows[0] if rows else None


async def select(uid: str, key: Optional[str]) -> dict:
    """Pick the one live account (key None = none). A new pick starts untested."""
    row: dict = {"user_id": uid, "target": None, "broker_config_id": None, "snaptrade_account_id": None,
                 "label": "", "test_status": "untested", "test_detail": "", "tested_at": None,
                 "updated_at": _now().isoformat()}
    if key:
        opt = next((o for o in await options(uid) if o["key"] == key and key != "st:error"), None)
        if not opt:
            raise LiveError("That account isn't available to you.")
        row.update(target=opt["target"], broker_config_id=opt.get("broker_config_id"),
                   snaptrade_account_id=opt.get("snaptrade_account_id"),
                   label=f"{opt['label']} · {opt['detail']}".strip(" ·"))
    if not await supabase_admin.upsert_row("simmer_live_accounts", row, "user_id"):
        raise LiveError("Couldn't save your live account. Try again.")
    return row


async def set_rq_only(uid: str, on: bool) -> bool:
    """"RQ tickers only": live copies only RQ trades (on, the default) or every origin."""
    if not await supabase_admin.upsert_row(
            "simmer_live_accounts", {"user_id": uid, "rq_only": bool(on), "updated_at": _now().isoformat()},
            "user_id"):
        raise LiveError("Couldn't save the setting. Try again.")
    return bool(on)


# ---- the connection test ---------------------------------------------------------------------
async def _test_spread(provider) -> dict:
    """A far out-of-the-money SPY put credit spread (~7% below), next expiry 2+ days out."""
    day = datetime.now(simmer_hours.ET).date()
    today = day.isoformat()
    exps = sorted(str(e)[:10] for e in (await provider.expirations(TEST_SYMBOL) or []) if str(e)[:10] > today)
    exp = next((e for e in exps if (date.fromisoformat(e) - day).days >= 2), exps[0] if exps else None)
    spot = float((await provider.quote(TEST_SYMBOL)).get("last") or 0)
    if not exp or spot <= 0:
        raise LiveError("Couldn't price the test order (no SPY quote).")
    strikes = sorted({float(c["strike"]) for c in await provider.chain(TEST_SYMBOL, exp)
                      if str(c.get("side") or c.get("option_type") or "").lower() == "put" and c.get("strike")})
    below = [k for k in strikes if k <= spot * 0.93]
    if len(below) < 2:
        raise LiveError("Couldn't price the test order (no SPY strikes).")
    return {"symbol": TEST_SYMBOL, "structure": "sell_bull_put", "expiration": exp,
            "short_strike": below[-1], "long_strike": below[-2]}


TEST_COOLDOWN_SEC = 15        # a user's manual tests: at most one per 15 s (broker rate limits)
_last_test: dict[str, float] = {}


def test_cooldown(uid: str) -> int:
    """Seconds until this user may test again (0 = now); a test now starts the clock."""
    import time
    left = TEST_COOLDOWN_SEC - (time.time() - _last_test.get(uid, 0.0))
    if left > 0:
        return math.ceil(left)
    _last_test[uid] = time.time()
    return 0


async def _test_spread_for(h: Handle, provider) -> dict:
    """The test spread, priced from Tradier: the account's own connection for a Tradier
    account (as Matrix does), else the backend's Tradier feed. Simmer's sweep provider
    (which may be Yahoo) is only the fallback — a broker test must not hinge on it."""
    from .simmer_data_provider import as_provider
    own = None
    try:
        if h.tradier is not None:
            data = as_provider(h.tradier)
        else:
            s = get_settings()
            if not s.active_tradier_token:
                return await _test_spread(provider)
            own = TradierClient(base_url=s.tradier_base_url, token=s.active_tradier_token,
                                timeout=EXECUTION_HTTP_TIMEOUT_SEC)
            data = as_provider(own)
        try:
            return await _test_spread(data)
        except Exception as e:                             # noqa: BLE001
            log.info("[live] test spread from Tradier failed (%s) — trying the sweep provider", e)
            return await _test_spread(provider)
    finally:
        if own is not None:
            await own.close()


async def test(uid: str, provider, now_et: Optional[datetime] = None) -> dict:
    """Check the selected account can take a spread order (broker preview — nothing is
    placed). ok = live orders may go; waiting = connection fine, market closed (re-run at
    the open); failed = not usable."""
    sel = await get_selection(uid)
    if not sel or not sel.get("target"):
        raise LiveError("Pick a live account first.")
    status, detail = "failed", ""
    h = None
    try:
        h = await handle_for(uid, sel)
        if h.target == "snaptrade":
            acct = next((a for a in await snap.accounts(h.pu, h.secret, fresh=True) if a["id"] == h.account), None)
            if not acct:
                raise LiveError("That account isn't in your broker links any more.")
            if not acct["trade"] or acct["disabled"]:
                raise LiveError("That connection can't trade: " + (
                    "it needs reconnecting — press Reconnect next to it." if acct["disabled"]
                    else "it's view only."))
        t = await _test_spread_for(h, provider)
        try:
            await submit(h, t["symbol"], spread_legs(t, False), 0.05, closing=False, preview=True)
            status, detail = "ok", f"Ready: the broker accepted a test spread check ({h.label or h.target})."
        except LiveError as e:
            if "market is closed" in str(e).lower():
                status, detail = "waiting", "Connection OK. The spread check needs the market open — it re-runs at 9:31."
            else:
                raise
    except LiveError as e:
        detail = str(e)
    except snap.SnapTradeError as e:
        detail = e.public
    except Exception as e:                                 # noqa: BLE001
        log.exception("[live] test failed for %s", uid[:8])
        detail = f"Test failed: {type(e).__name__}"
    finally:
        if h:
            await h.close()
    row = {"test_status": status, "test_detail": detail[:300], "tested_at": _now().isoformat()}
    same = {"user_id": f"eq.{uid}", "target": f"eq.{sel['target']}"}
    for col in ("broker_config_id", "snaptrade_account_id"):    # the account tested, not a new pick
        same[col] = f"eq.{sel[col]}" if sel.get(col) else "is.null"
    await supabase_admin.update_rows("simmer_live_accounts", same, row)
    return {**sel, **row}


# ---- the loop -------------------------------------------------------------------------------
async def _notify(subject: str, detail: str) -> None:
    try:
        from .emailer import notify_admin
        s = get_settings()
        await notify_admin(subject, detail, from_email=getattr(s, "simmer_alert_from_email", "") or "")
    except Exception:                                      # noqa: BLE001
        log.warning("[live] admin email failed: %s", subject)


async def _update(o: dict, values: dict) -> bool:
    values = {**values, "updated_at": _now().isoformat()}
    ok = await supabase_admin.update_rows("simmer_live_orders", {"id": f"eq.{o['id']}"}, values)
    if ok:
        o.update(values)
    else:
        log.error("[live] could not save live order %s: %s", o.get("id"), sorted(values))
    return ok


async def _alert_once(o: dict, why: str) -> None:
    """Email the operator once per live order that needs a human (stuck, unreadable, refused)."""
    if o.get("alerted"):
        return
    log.error("[live] %s %s (%s): %s", o.get("symbol"), o.get("id"), o.get("status"), why)
    await _notify(f"Simmer live: check {o.get('symbol')} at the broker",
                  f"Live order {o.get('id')} ({o.get('label')}, {o.get('status')}): {why}. "
                  "Check the position at the broker; Simmer keeps trying.")
    await _update(o, {"alerted": True})


async def _send(o: dict, h: Handle, kind: str, limit: Optional[float], reason: str = "") -> str:
    """Send one order for this position — at most one unresolved send at a time.
    The send id is saved BEFORE the order goes out (no save → no send). Returns
    "sent" | "refused" | "uncertain" | "unsaved"."""
    import uuid
    from . import simmer_runner
    if not simmer_runner.may_act():    # a process that lost the single-runner lease never sends
        log.warning("[live] %s %s not sent: this process doesn't hold the Simmer lease", o["symbol"], kind)
        return "unsaved"
    send_id = str(uuid.uuid4())
    now = _now().isoformat()
    pre = {"send_id": send_id, "send_kind": kind, "send_at": now}
    if kind == "close":
        pre.update(close_reason=reason, exit_started_at=o.get("exit_started_at") or now,
                   close_limit=limit)      # what WE asked: a different price later is the user's edit
    if not await _update(o, pre):
        return "unsaved"
    if not simmer_runner.may_act():    # lost the lease during the save: send nothing. The saved
        log.warning("[live] %s %s not sent: lost the Simmer lease", o["symbol"], kind)
        return "unsaved"               # send_id → the next holder finds it absent and resolves it
    legs = spread_legs(o, kind == "close")
    try:
        oid = await submit(h, o["symbol"], legs, limit, closing=kind == "close", send_id=send_id,
                           kind=o.get("kind") or kind_of(o["structure"]))
    except LiveError as e:
        if e.uncertain:            # may be at the broker: keep the send id; it's looked up next
            await _update(o, {"error": f"no clear answer: {str(e)[:250]}"})
            log.error("[live] %s %s send with no clear answer: %s", o["symbol"], kind, e)
            return "uncertain"
        if kind == "open":
            await _update(o, {"status": "failed", "error": str(e)[:300], "send_id": None})
        else:
            fails = int(o.get("send_failures") or 0) + 1
            await _update(o, {"status": "closing", "send_id": None, "send_failures": fails,
                              "error": f"exit not sent: {str(e)[:250]}"})
            if fails >= CLOSE_TRIES_ALERT:
                await _alert_once(o, f"the exit could not be sent after {fails} tries ({e})")
        log.warning("[live] %s %s refused: %s", o["symbol"], kind, e)
        return "refused"
    if kind == "open":
        done = {"open_order_id": oid, "open_sent_at": now, "send_id": None, "error": None}
    else:
        done = {"status": "closing", "close_order_id": oid, "close_limit": limit, "close_sent_at": now,
                "send_id": None, "error": None}
    await _update(o, done)         # if this save fails, the send id stays and the lookup recovers it
    log.info("[live] %s %s %s/%s %s sent at %s (%s)", str(o["user_id"])[:8], o["symbol"], o["short_strike"],
             o["long_strike"], kind, "market" if limit is None else f"{limit:.2f}", o["target"])
    return "sent"


async def _open(t: dict, sel: dict) -> bool:
    """Place a paper credit spread for real. The row is claimed first (unique per paper
    trade), so a retry never makes a second row."""
    uid = str(t["user_id"])
    limit = entry_limit(t)
    row = {"user_id": uid, "paper_trade_id": t["id"], "session_date": t["session_date"],
           "symbol": t["symbol"], "structure": t["structure"], "expiration": str(t["expiration"])[:10],
           "kind": t.get("kind") or kind_of(t["structure"]), "origin": t.get("origin") or "rq",
           "short_strike": t["short_strike"], "long_strike": t["long_strike"], "qty": QTY,
           "target": sel["target"], "broker_config_id": sel.get("broker_config_id"),
           "snaptrade_account_id": sel.get("snaptrade_account_id"), "label": sel.get("label") or "",
           "status": "opening", "open_limit": limit}
    try:
        claimed = await supabase_admin.insert_unique("simmer_live_orders", row)
    except supabase_admin.RowRefused as e:
        log.error("[live] live order row refused for %s: %s", t["symbol"], e)
        return False
    if not claimed:
        return False
    got = await supabase_admin.select_many("simmer_live_orders", "*", {"paper_trade_id": f"eq.{t['id']}"})
    o = (got or [None])[0]
    if not o:
        return False
    h = None
    try:
        h = await handle_for(uid, o)
    except LiveError as e:
        await _update(o, {"status": "failed", "error": str(e)[:300]})
        return False
    try:
        # Never trade a contract the account already holds (e.g. a Reflex position on the
        # same E*TRADE account): Simmer's spread would net against it at the broker.
        try:
            held = await held_contracts(h)
        except LiveError as e:
            await _update(o, {"status": "failed", "error": f"skipped: {e}"})
            return False
        clash = sorted({occ for occ, _ in spread_legs(t, False)} & held)
        if clash:
            await _update(o, {"status": "failed",
                              "error": f"skipped: the account already holds {', '.join(clash)}"})
            log.info("[live] %s skipped: account holds %s", t["symbol"], clash)
            return False
        result = await _send(o, h, "open", limit)
        if result == "uncertain":
            await _alert_once(o, "the entry got no clear answer from the broker")
        return result == "sent"
    finally:
        await h.close()


async def _exit_price(o: dict, provider) -> Optional[float]:
    """The spread's mid from live quotes right now, or None. Never the paper price: that was
    the mid when the paper trade closed, not when this order goes out."""
    try:
        from .simmer_paper import mark
        chain = await provider.live_chain(o["symbol"], str(o["expiration"])[:10])
        short = o.get("short_strike")
        return mark(chain, o["structure"], None if short is None else float(short), float(o["long_strike"]))
    except Exception as e:                                 # noqa: BLE001
        log.warning("[live] no live quote for %s: %s", o.get("symbol"), type(e).__name__)
        return None


MANUAL_NOTE = ("you changed or cancelled this order at the broker, so Simmer is leaving it to you; "
               "if it is still open 5 minutes before the close, Simmer closes it")


def _cancelled_by_user(o: dict, sent_at: Any) -> bool:
    """A cancelled order Simmer didn't ask to cancel (our own cancel is stamped after the send)."""
    asked, sent = _parse(o.get("cancel_at")), _parse(sent_at)
    return asked is None or (sent is not None and asked < sent)


def _edited(st: Optional[dict], ours: Any) -> bool:
    """A working LIMIT order whose price is no longer the one Simmer sent."""
    return bool(st and st.get("status") in ("working", "partial") and st.get("limit") is not None
                and ours is not None and abs(float(st["limit"]) - float(ours)) >= 0.005)


async def _take_manual(o: dict, now: datetime, extra: Optional[dict] = None) -> None:
    log.info("[live] %s %s: changed at the broker by the user — hands off until the close",
             o.get("symbol"), o.get("id"))
    await _update(o, {"manual_at": now.isoformat(), "error": MANUAL_NOTE, **(extra or {})})


def _too_late(t: dict, now_et: datetime, market_from: tuple[int, int]) -> bool:
    """The paper engine's own rule: nothing expiring today is entered in the last 30 min."""
    from .simmer_paper import too_late_to_open
    return too_late_to_open(t["expiration"], now_et.date().isoformat(), now_et.hour * 60 + now_et.minute,
                            market_from[0] * 60 + market_from[1] + MARKET_EXIT_BEFORE_MIN)


def _stuck(o: dict, now: datetime) -> Optional[str]:
    """Why this order needs a human, if it has been unsettled too long."""
    if o.get("manual_at"):
        return None                        # a human has it
    if o["status"] == "opening" and _age(o.get("open_sent_at") or o.get("created_at"), now) > STUCK_SEC:
        return "the entry is still not settled (filled or cancelled)"
    if o["status"] in ("open", "closing") and o.get("exit_started_at") and \
            _age(o.get("exit_started_at"), now) > STUCK_SEC:
        return "the exit is still not filled"
    return None


async def _cancel(o: dict, h: Handle, order_id: str, now: datetime) -> None:
    """Cancel, at most once a minute per order (the broker is never flooded)."""
    if _age(o.get("cancel_at"), now) < CLOSE_STEP_SEC:
        return
    await cancel(h, order_id)
    await _update(o, {"cancel_at": now.isoformat()})


async def _advance(o: dict, paper: Optional[dict], provider, now_et: datetime, closing: bool,
                   market_from: tuple[int, int]) -> int:
    """One step for a working live position. Returns 1 when something changed."""
    uid = str(o["user_id"])
    now = _now()
    paper_closed = not paper or paper.get("status") != "open"
    at_market = (now_et.hour, now_et.minute) >= market_from
    past_close = (now_et.hour, now_et.minute) >= divmod(
        market_from[0] * 60 + market_from[1] + MARKET_EXIT_BEFORE_MIN, 60)   # reads only: nothing sent
    why = _stuck(o, now)
    if why:
        await _alert_once(o, why)
    try:
        h = await handle_for(uid, o, existing=True)
    except LiveError as e:
        await _update(o, {"error": str(e)[:300]})
        if o["status"] == "opening" and not o.get("open_order_id") and not o.get("send_id"):
            if _age(o.get("created_at"), now) > ENTRY_WAIT_SEC:
                await _update(o, {"status": "failed"})    # never sent
                return 1
            return 0
        await _alert_once(o, f"no way to reach the broker for it: {e}")
        return 0
    try:
        # 1. a send without a settled answer: find it before anything else is sent
        if o.get("send_id"):
            found, oid = await find_sent(h, o)
            kind = o.get("send_kind") or "open"
            if found == "found":
                at = o.get("send_at") or now.isoformat()
                if kind == "open":
                    await _update(o, {"open_order_id": oid, "open_sent_at": at, "send_id": None, "error": None})
                else:
                    await _update(o, {"status": "closing", "close_order_id": oid, "close_sent_at": at,
                                      "send_id": None, "error": None})
                return 1
            wait = ENTRY_WAIT_SEC if kind == "open" else CLOSE_STEP_SEC
            if found == "absent" and _age(o.get("send_at"), now) > wait:
                if kind == "open":
                    await _update(o, {"status": "failed", "send_id": None,
                                      "error": "the entry isn't at the broker"})
                else:              # not placed: the exit is sent again (fresh send id)
                    await _update(o, {"status": "closing", "send_id": None, "close_order_id": None})
                return 1
            if found == "unknown" or _age(o.get("send_at"), now) > STUCK_SEC:
                await _alert_once(o, f"can't tell whether the {kind} order reached the broker")
            return 0

        if o["status"] == "opening":
            if not o.get("open_order_id"):                 # claimed but never sent (crash/restart)
                if _age(o.get("created_at"), now) > ENTRY_WAIT_SEC:
                    await _update(o, {"status": "failed", "error": "entry never sent"})
                    return 1
                return 0
            st = await order_state(h, o["open_order_id"])
            if st is None and _earlier_session(o.get("open_sent_at"), now_et):
                # gone from the broker's list (SnapTrade keeps 24 h): the account decides
                held = await held_contracts(h)
                if _short_leg(o) in held:
                    await _update(o, {"status": "open", "open_fill": o["open_limit"], "opened_at": now.isoformat(),
                                      "error": "entry fill read from the account (fill price assumed)"})
                    await _alert_once(o, "an entry from an earlier session turned out filled")
                else:
                    await _update(o, {"status": "not_filled", "error": "expired (earlier session)"})
                return 1
            if st and st["status"] == "filled":
                await _update(o, {"status": "open", "open_fill": st["fill"] or o["open_limit"],
                                  "opened_at": now.isoformat()})
                return 1
            if st and st["status"] in ("cancelled", "rejected", "expired"):
                await _update(o, {"status": "not_filled", "error": st.get("raw") or st["status"]})
                return 1
            if not o.get("manual_at") and _edited(st, o.get("open_limit")):
                await _take_manual(o, now)                 # their price, their order
                return 1
            if closing or (not o.get("manual_at") and
                           (paper_closed or _age(o.get("open_sent_at"), now) > ENTRY_WAIT_SEC
                            or _too_late(o, now_et, market_from))):
                await _cancel(o, h, o["open_order_id"], now)   # next step reads cancelled (or filled → exit)
            return 0

        manual = bool(o.get("manual_at"))

        async def send_exit(reason: str) -> int:
            """Send the exit at the live mid (market in the last minutes)."""
            if past_close or (manual and not closing):
                return 0                                   # next session / the user has it
            shut, fill = await user_close(h, o)            # they may have closed it themselves
            if shut:
                await _update(o, {"status": "closed", "closed_at": now.isoformat(), **_booked(o, fill)})
                return 1
            if manual:
                held = await held_contracts(h)
                on = [occ in held for occ, _ in spread_legs(o, True)]
                if not any(on):
                    await _update(o, {"status": "closed", "closed_at": now.isoformat(),
                                      **_booked(o, None)})
                    return 1
                if not all(on):
                    await _alert_once(o, "only part of the spread is still held; Simmer won't touch it")
                    return 0
                if not await _update(o, {"manual_at": None, "error": None}):   # Simmer's again: to close it
                    return 0
            px = None if at_market else await _exit_price(o, provider)
            if px is None and not at_market:
                return 0                                   # no live quote: next tick, never blind
            await _send(o, h, "close", None if at_market else exit_limit(o, px), reason)
            return 1

        if o["status"] == "open":
            if paper_closed or closing:
                return await send_exit((paper or {}).get("exit_reason") or ("close" if closing else "exit"))
            return 0

        if o["status"] == "closing":
            if not o.get("close_order_id"):                # no exit working: send one
                if int(o.get("send_failures") or 0) and _age(o.get("send_at"), now) < CLOSE_STEP_SEC:
                    return 0                               # the broker refused the last one: wait a step
                return await send_exit(o.get("close_reason") or "exit")
            st = await order_state(h, o["close_order_id"])
            if st is None and _earlier_session(o.get("close_sent_at"), now_et):
                held = await held_contracts(h)             # gone from the list: the account decides
                if _short_leg(o) in held:
                    st = {"status": "expired", "fill": None}   # a DAY order: it didn't fill
                else:
                    _, fill = await user_close(h, o)
                    await _update(o, {"status": "closed", "closed_at": now.isoformat(), **_booked(o, fill)})
                    if fill is None:
                        await _alert_once(o, "an exit from an earlier session filled; its price wasn't read")
                    return 1
            if st and st["status"] == "filled":
                fill = st["fill"] if st["fill"] is not None else o.get("close_limit")
                pnl = live_pnl(o, o.get("open_fill"), fill)
                await _update(o, {"status": "closed", "close_fill": fill, "closed_at": now.isoformat(),
                                  "pnl": pnl, "error": None})
                return 1
            if st and st["status"] in ("cancelled", "rejected", "expired"):
                gone = {"close_order_id": None, "close_steps": int(o.get("close_steps") or 0) + 1}
                if st["status"] == "cancelled" and not manual and \
                        _cancelled_by_user(o, o.get("close_sent_at")):
                    await _take_manual(o, now, gone)
                    return 1
                if st["status"] == "rejected":             # like a refused send: wait a step, count it
                    fails = int(o.get("send_failures") or 0) + 1
                    await _update(o, {**gone, "send_failures": fails, "error": "the broker rejected the exit"})
                    if fails >= CLOSE_TRIES_ALERT:
                        await _alert_once(o, f"the broker rejected the exit {fails} times")
                    return 1
                if await _update(o, gone):                 # our own cancel: again, at the mid now
                    await send_exit(o.get("close_reason") or "exit")
                return 1
            if not manual and _edited(st, o.get("close_limit")):
                await _take_manual(o, now)
                return 1
            if st is None or past_close or (manual and not closing):
                return 0
            if manual and _cancelled_by_user(o, o.get("close_sent_at")):
                await _cancel(o, h, o["close_order_id"], now)   # 5 min to go: their order → ours
                return 0
            if at_market:
                if o.get("close_limit") is not None:
                    await _cancel(o, h, o["close_order_id"], now)
                return 0
            if _age(o.get("close_sent_at"), now) >= CLOSE_STEP_SEC:
                px = await _exit_price(o, provider)        # the mid moved → move the order with it
                if px is not None and exit_limit(o, px) != round(float(o.get("close_limit") or 0), 2):
                    await _cancel(o, h, o["close_order_id"], now)
            return 0
        return 0
    finally:
        await h.close()


_lock = asyncio.Lock()        # the overnight loop and the live loop never act on one order at once


class _Closed(Exception):
    """A market holiday: nothing is sent (an order left over waits for the next session)."""


async def _window(provider, session: str, now_et: datetime) -> tuple[bool, tuple[int, int]]:
    """(in the closing window, when exits go at market) — from the real session close (half days)."""
    from .simmer_paper import CLOSE_BEFORE_MIN, session_close
    ch, cm = await session_close(provider, session)
    if (ch, cm) == (0, 0):
        raise _Closed()
    close_min = ch * 60 + cm
    mf = close_min - MARKET_EXIT_BEFORE_MIN
    return now_et.hour * 60 + now_et.minute >= close_min - CLOSE_BEFORE_MIN, (mf // 60, mf % 60)


async def run(provider, session: str, now_et: datetime, open_: bool) -> int:
    """One live pass, right after the paper pass: waiting tests, working orders, new entries."""
    if not open_:
        return 0
    async with _lock:
        try:
            closing, market_from = await _window(provider, session, now_et)
        except _Closed:
            return 0
        done = await _advance_all(provider, now_et, closing, market_from)
        await _retest(provider, now_et)
        if done is None:
            return 0
        return done + await _enter(session, closing, now_et, market_from)


async def advance(provider, session: str, now_et: datetime) -> int | None:
    """Working orders only (the live loop, every LIVE_TICK_SEC). None = nothing working."""
    async with _lock:
        try:
            closing, market_from = await _window(provider, session, now_et)
        except _Closed:
            return None
        done = await _advance_all(provider, now_et, closing, market_from, quiet=True)
    # after the exits, and outside the lock: closed rows never hold up an open position
    global _priced_at
    now = _now()
    if closing and (_priced_at is None or (now - _priced_at).total_seconds() >= CLOSE_STEP_SEC):
        _priced_at = now
        try:
            await _price_user_closes(session)
        except Exception as e:                             # noqa: BLE001 — the next minute tries again
            log.warning("[live] closing prices not looked up: %s", type(e).__name__)
    return done


_priced_at: Optional[datetime] = None
PRICE_LOOKUP_SEC = 15           # one position's look-up, so a slow broker never holds the loop


async def _price_user_closes(session: str) -> None:
    """End of day: a position the user closed whose fill the broker hadn't listed yet is looked
    up again, once a minute until the live loop stops (16:05)."""
    rows = await supabase_admin.select_many("simmer_live_orders", "*", {
        "session_date": f"eq.{session}", "status": "eq.closed", "pnl": "is.null",
        "open_fill": "not.is.null"}) or []

    async def one(o: dict) -> None:
        h = await handle_for(str(o["user_id"]), o, existing=True)
        try:
            _, fill = await user_close(h, o)
            if fill is not None:
                await _update(o, _booked(o, fill))
        finally:
            await h.close()
    # side by side, each with its own limit: one slow or broken link never costs another its price
    got = await asyncio.gather(*(asyncio.wait_for(one(o), PRICE_LOOKUP_SEC) for o in rows),
                               return_exceptions=True)
    for o, r in zip(rows, got):
        if isinstance(r, Exception):
            log.warning("[live] closing price of %s not looked up: %s", o.get("symbol"), type(r).__name__)


async def _retest(provider, now_et: datetime) -> None:
    """A test that found the market closed re-runs while it is open (the overnight loop
    only calls this on an open session), at most every RETEST_EVERY_SEC."""
    if (now_et.hour, now_et.minute) < (9, 31):
        return
    waiting = await supabase_admin.select_many("simmer_live_accounts", "user_id,tested_at",
                                               {"test_status": "eq.waiting"}) or []
    for sel in waiting:
        if _age(sel.get("tested_at"), _now()) >= RETEST_EVERY_SEC:
            try:
                await test(str(sel["user_id"]), provider, now_et)
            except Exception:                              # noqa: BLE001 — one user never stops the pass
                log.exception("[live] re-test failed for %s", str(sel["user_id"])[:8])


async def _advance_all(provider, now_et: datetime, closing: bool, market_from: tuple[int, int],
                       quiet: bool = False) -> int | None:
    active = await supabase_admin.select_many("simmer_live_orders", "*",
                                              {"status": "in.(opening,open,closing)"}, order="created_at.asc")
    if active is None:
        log.warning("[live] live order read failed — skipping this tick")
        return None
    if quiet and not active:
        return None
    done = 0
    ids = [str(o["paper_trade_id"]) for o in active if o.get("paper_trade_id")]
    papers = {}
    if ids:
        got = await supabase_admin.select_many("simmer_paper_trades", "id,status,exit_debit,exit_reason",
                                               {"id": f"in.({','.join(ids)})"})
        if got is None:
            return None
        papers = {str(p["id"]): p for p in got}
    for o in active:
        try:
            done += await _advance(o, papers.get(str(o.get("paper_trade_id"))), provider, now_et,
                                   closing, market_from)
        except Exception:                                  # noqa: BLE001
            log.exception("[live] step failed for live order %s", o.get("id"))
    return done


def _copies(t: dict, sel: Optional[dict]) -> bool:
    """Does this user's live setup copy this paper trade? A list of what IS copied
    (docs/simmer_path_a_spec.md §18.35): RQ — the credit spread only (the debit twin
    stays paper); watchlist — credit or debit, unless "RQ tickers only". Nothing else:
    not `move` (a confirmed move with no strong news is paper-only until real money is
    separately approved), not an origin added later, and not a row with no origin (the
    column is `not null default 'rq'`, so no real row is without one)."""
    if not sel:
        return False
    origin = t.get("origin")
    if origin == "rq":
        return (t.get("kind") or kind_of(t["structure"])) == "credit"
    if origin == "watchlist":
        return sel.get("rq_only") is False
    return False


async def _enter(session: str, closing: bool, now_et: datetime, market_from: tuple[int, int]) -> int:
    """New entries from the user's one paper account (spec §10.6): RQ trades as their credit
    spread in the view the user's settings choose (never the debit twin); with "RQ tickers
    only" off, also the watchlist trades, credit or debit. No other origin (`_copies`)."""
    done = 0
    if not get_settings().simmer_live_orders or closing:
        return done
    sels = await supabase_admin.select_many("simmer_live_accounts", "*",
                                            {"target": "not.is.null", "test_status": "eq.ok"}) or []
    green = {str(s["user_id"]): s for s in sels
             if s.get("target") in ("house", "tradier", "snaptrade")
             and (s["target"] != "house" or is_admin(str(s["user_id"])))
             and (s["target"] != "tradier" or s.get("broker_config_id"))
             and (s["target"] != "snaptrade" or s.get("snaptrade_account_id"))}
    if not green:
        return done
    users = ",".join(sorted(green))
    trades = await supabase_admin.select_many(
        "simmer_paper_trades", "*",
        {"user_id": f"in.({users})", "session_date": f"eq.{session}", "status": "eq.open",
         "source": "eq.live"}, order="entry_at.asc")
    trades = [t for t in trades or [] if _copies(t, green.get(str(t["user_id"])))]
    if not trades:
        return done
    bias_on: Optional[set] = None
    if any((t.get("origin") or "rq") == "rq" for t in trades):
        from .simmer_watcher import market_biases  # the same reading the paper engine trades on
        biases = await market_biases(session, set(green))
        bias_on = set(biases) if biases is not None else None
    have = await supabase_admin.select_many(
        "simmer_live_orders", "paper_trade_id", {"paper_trade_id": f"in.({','.join(str(t['id']) for t in trades)})"})
    if have is None:
        return done
    placed = {str(x["paper_trade_id"]) for x in have}
    rows = await supabase_admin.select_many(
        "simmer_live_orders", "user_id,symbol,status,closed_at,updated_at,session_date,origin",
        {"user_id": f"in.({users})", "or": f"(status.in.(opening,open,closing),session_date.eq.{session})"})
    if rows is None:
        return done
    busy, freed = set(), {}                         # one live spread per name; when a name freed up
    for w in rows:
        key = (str(w["user_id"]), str(w["symbol"]).upper())
        if w.get("status") in ("opening", "open", "closing"):
            busy.add(key)
        else:                                       # per origin: only an own flip re-anchors
            fk = (*key, w.get("origin") or "rq")
            at = _parse(w.get("closed_at") or w.get("updated_at"))
            if at and (fk not in freed or at > freed[fk]):
                freed[fk] = at
    now = _now()
    for t in trades:
        uid = str(t["user_id"])
        if str(t["id"]) in placed or t["structure"] not in _SIDE:
            continue
        if _too_late(t, now_et, market_from):
            continue
        if (t.get("origin") or "rq") == "rq":
            if bias_on is None:                    # the view can't be read: RQ waits a tick
                continue
            if (t.get("variant") or "base") != ("bias" if uid in bias_on else "base"):
                continue
        key = (uid, str(t["symbol"]).upper())
        if key in busy:
            continue
        # fresh, or it waited on the name's previous live position of the same origin (a
        # flip): the window runs from when that one closed. Waiting behind another origin's
        # position never restarts it — that price would be stale.
        entry_at, f = _parse(t.get("entry_at")), freed.get((*key, t.get("origin") or "rq"))
        start = f if (f and entry_at and f > entry_at) else entry_at
        if start is None or (now - start).total_seconds() > MIRROR_WINDOW_SEC:
            continue
        if await _open(t, green[uid]):
            busy.add(key)
            done += 1
    return done


LIVE_TICK_SEC = 20


async def live_loop(provider, tz_name: str) -> None:
    """Every LIVE_TICK_SEC while the market is open: fills, cancels, exit re-pricing. Entries
    come from the overnight loop (right after the paper pass opens them)."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(tz_name or "America/New_York")
    while True:
        try:
            now = datetime.now(tz)
            left = simmer_hours.minutes_to_close(now)
            # 5 minutes past the close: the broker's last fills (no market data is read then)
            if simmer_hours.status(now)[0] or (left is not None and -5 < left <= 0):
                with simmer_quotes.reads(provider, priority="trade"):
                    await advance(provider, now.date().isoformat(), now)
        except asyncio.CancelledError:
            raise
        except Exception:                                  # noqa: BLE001
            log.exception("[live] live loop tick failed")
        await asyncio.sleep(LIVE_TICK_SEC)
