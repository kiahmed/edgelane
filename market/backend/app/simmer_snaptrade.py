"""SnapTrade for Simmer live trading (docs/simmer_path_b_spec.md §10).

Same SnapTrade app as Reflex (SNAPTRADE_CLIENT_ID / SNAPTRADE_CONSUMER_KEY), and for a
user who connected a broker in Reflex the SAME SnapTrade user — copied once into
public.snaptrade_users (secret encrypted at rest) — so that broker shows up here with no
new connection.

Never called from here, on purpose: delete the SnapTrade user, remove a connection,
reset the user secret. Reflex trades through the same user; any of those breaks it.

Secrets: the user secret travels only inside SDK calls. Errors are reduced to SnapTrade's
code and detail from the response body — never str(e), which can carry the request URL
with the secret in its query string.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from collections.abc import Mapping, Sequence
from typing import Any, Optional

from . import supabase_admin
from .config import get_settings

log = logging.getLogger("edgelane.market.simmer_snaptrade")
_TIMEOUT = 20

# SnapTrade order statuses → ours (Reflex's mapping, measured on E*TRADE).
_FILLED = {"EXECUTED", "FILLED"}
_PARTIAL = {"PARTIAL", "PARTIALLY_EXECUTED", "PARTIALLY_FILLED"}
_CANCELLED = {"CANCELED", "CANCELLED", "PARTIAL_CANCELED", "REPLACED"}
_REJECTED = {"REJECTED", "FAILED"}


class SnapTradeError(Exception):
    """local=True: refused on our side before any request went out (nothing was sent)."""
    def __init__(self, public: str, status: int | None = None, code: str = "", detail: str = "",
                 local: bool = False):
        super().__init__(public)
        self.public, self.status, self.code, self.detail, self.local = public, status, code, detail, local


def configured() -> bool:
    s = get_settings()
    return bool(s.snaptrade_client_id and s.snaptrade_consumer_key)


_client = None


def _sdk():
    global _client
    if _client is None:
        from snaptrade_client import SnapTrade
        from snaptrade_client.auth import SnapTradeAuth
        s = get_settings()
        _client = SnapTrade(auth=SnapTradeAuth.commercial_api_key(
            consumer_key=s.snaptrade_consumer_key, client_id=s.snaptrade_client_id))
    return _client


def _plain(x):
    # SDK schema values first: BoolClass/NoneClass are neither bool nor None, and str()
    # of them gives 'False' / '<DynamicSchema: None>' (a truthy string — read as "disabled").
    try:
        if hasattr(x, "is_none_oapg") and x.is_none_oapg():
            return None
        if hasattr(x, "is_true_oapg") and not isinstance(x, bool):
            return bool(x.is_true_oapg())
    except Exception:                                      # noqa: BLE001
        pass
    if isinstance(x, Mapping):
        return {str(k): _plain(v) for k, v in x.items()}
    if isinstance(x, Sequence) and not isinstance(x, (str, bytes)):
        return [_plain(v) for v in x]
    if isinstance(x, (bool, int, float)) or x is None:
        return x
    try:
        return float(x) if type(x).__name__ in ("Decimal", "DecimalSchema") else str(x)
    except Exception:                                      # noqa: BLE001
        return str(x)


def _clean(text, limit: int = 200) -> str:
    return " ".join(str(text or "").split())[:limit]


def _error(what: str, e: Exception) -> SnapTradeError:
    status = getattr(e, "status", None)
    body = getattr(e, "body", None)
    body = _plain(body) if body is not None else None
    code = detail = ""
    if isinstance(body, dict):
        code = _clean(body.get("code"), 16)
        detail = _clean(body.get("detail") or body.get("message"))
    elif body:
        detail = _clean(body.decode("utf-8", "replace") if isinstance(body, bytes) else body)
    if not status:
        detail = detail or type(e).__name__
    log.warning("[snaptrade] %s failed: status=%s code=%s detail=%s", what, status, code or "-", detail)
    if code == "3007":
        return SnapTradeError("This broker connection is view only: orders can't go through it.", status, code, detail)
    if code == "1019" and "not open" in detail.lower():
        return SnapTradeError("The market is closed.", status, code, detail)
    if status in (401, 403):
        return SnapTradeError("The broker connection needs to be renewed.", status, code, detail)
    if status and 400 <= status < 500:
        return SnapTradeError(f"The broker didn't accept that: {detail or 'no reason given'}", status, code, detail)
    return SnapTradeError("The broker service didn't answer. Try again shortly.", status, code, detail)


def _sync(what: str, fn, **kw):
    try:
        return _plain(fn(timeout=_TIMEOUT, **kw).body)
    except SnapTradeError:
        raise
    except Exception as e:                                 # noqa: BLE001
        raise _error(what, e) from None


async def _call(what: str, fn_name: str, **kw):
    group, name = fn_name.split(".")
    fn = getattr(getattr(_sdk(), group), name)
    return await asyncio.to_thread(_sync, what, fn, **kw)


# ---- users -------------------------------------------------------------------------------
async def user(uid: str) -> Optional[tuple[str, str]]:
    """(SnapTrade user id, secret) for a Simmer user, or None if they truly have none.
    A failed read raises — never "none", or a blip could replace the shared Reflex link."""
    rows = await supabase_admin._rpc("get_snaptrade_user", {"p_user_id": uid})
    if rows is None:
        raise SnapTradeError("Couldn't read your broker link. Try again shortly.")
    if rows and rows[0].get("provider_user_id") and rows[0].get("user_secret"):
        return rows[0]["provider_user_id"], rows[0]["user_secret"]
    return None


async def ensure_user(uid: str) -> tuple[str, str]:
    """The user's SnapTrade user; registers one (id "simmer-<uid>") only if they have none.
    The prefix keeps it apart from Reflex's ids — Reflex re-registers (deleting the old
    user) when its own id already exists, which would break a Simmer-made user."""
    got = await user(uid)
    if got:
        return got
    try:
        body = await _call("register", "authentication.register_snap_trade_user", user_id=f"simmer-{uid}")
    except SnapTradeError as e:
        if e.status in (400, 409):     # registered before, secret never saved: needs the operator
            raise SnapTradeError("Your broker link needs a reset by support (it exists but wasn't saved).",
                                 e.status, e.code, e.detail) from None
        raise
    pu, secret = body["userId"], body["userSecret"]
    row = {"user_id": uid, "provider_user_id": pu, "user_secret": secret, "source": "simmer"}
    for _ in range(3):                 # the secret exists only in this response: try hard to keep it
        # insert only: an existing (e.g. Reflex-copied) row is never overwritten
        if await supabase_admin.insert_row_ignore_duplicates("snaptrade_users", row, "user_id"):
            got = await user(uid)
            if got:
                return got
        await asyncio.sleep(1)
    log.error("[snaptrade] registered simmer-%s but could not save its secret", uid[:8])
    raise SnapTradeError("Couldn't save the broker link. Contact support.")


async def connect_link(pu: str, secret: str, redirect: str, reconnect: str = "") -> str:
    """SnapTrade's sign-in page. reconnect=<connection id> repairs a disabled connection in
    place (same connection and account ids after) instead of adding a new one."""
    kw = dict(user_id=pu, user_secret=secret, custom_redirect=redirect, connection_type="trade",
              immediate_redirect=False)
    if reconnect:
        kw["reconnect"] = reconnect
    body = await _call("login", "authentication.login_snap_trade_user", **kw)
    url = (body or {}).get("redirectURI") or ""
    if not url.startswith("https://"):
        raise SnapTradeError("Couldn't open the broker sign-in. Try again.")
    return url


# ---- accounts -----------------------------------------------------------------------------
def _mask(number: Any) -> str:
    digits = "".join(ch for ch in str(number or "") if ch.isalnum())
    return ("…" + digits[-4:]) if digits else ""


async def connection_ids(pu: str, secret: str) -> set[str]:
    conns = await _call("connections", "connections.list_brokerage_authorizations",
                        user_id=pu, user_secret=secret) or []
    return {str(c.get("id")) for c in conns}


_accounts_cache: dict[str, tuple[float, list[dict]]] = {}
ACCOUNTS_CACHE_SEC = 30        # the Brokerage tab polls; SnapTrade's rate limit is shared with Reflex


def forget_accounts(pu: str) -> None:
    _accounts_cache.pop(pu, None)


async def accounts(pu: str, secret: str, fresh: bool = False) -> list[dict]:
    """Every account the user's SnapTrade connections hold, with whether it can trade
    (cached 30 s; fresh=True reads SnapTrade now)."""
    import time
    hit = _accounts_cache.get(pu)
    if hit and not fresh and time.time() - hit[0] < ACCOUNTS_CACHE_SEC:
        return [dict(a) for a in hit[1]]
    got = await _accounts(pu, secret)
    _accounts_cache[pu] = (time.time(), got)
    return [dict(a) for a in got]


async def _accounts(pu: str, secret: str) -> list[dict]:
    conns = await _call("connections", "connections.list_brokerage_authorizations",
                        user_id=pu, user_secret=secret) or []
    by_conn = {}
    for c in conns:
        b = c.get("brokerage") or {}
        by_conn[str(c.get("id"))] = {
            "broker": b.get("display_name") or b.get("name") or (b.get("slug") or "").title(),
            "trade": str(c.get("type", "")).lower() == "trade", "disabled": bool(c.get("disabled"))}
    out = []
    # GET /connections/{id}/accounts — the all-accounts call answers 410 Gone for this app
    # (as Reflex found). Only investment accounts can take orders.
    for cid, c in by_conn.items():
        body = await _call("accounts", "connections.list_connection_accounts",
                           connection_id=cid, user_id=pu, user_secret=secret) or {}
        for a in ((body.get("results") or []) if isinstance(body, dict) else []):
            if a.get("kind") not in (None, "investment"):
                continue
            out.append({"id": str(a.get("id")), "name": a.get("display_name") or a.get("name") or "",
                        "broker": c.get("broker") or "Broker",
                        "mask": _mask(a.get("masked_account_number") or a.get("number")),
                        "trade": bool(c.get("trade")), "disabled": bool(c.get("disabled")),
                        "connection": cid})
    return out


# ---- orders -------------------------------------------------------------------------------
def occ_padded(occ: str) -> str:
    """'SPY261210C00600000' → 'SPY   261210C00600000' (root padded to 6), the form brokers take."""
    occ = occ.replace(" ", "")
    root = occ[:-15]
    if not (1 <= len(root) <= 6 and root.isalpha() and occ[-15:-9].isdigit()
            and occ[-9] in "CP" and occ[-8:].isdigit()):
        raise SnapTradeError("That option contract isn't valid.", local=True)
    return f"{root:<6}{occ[-15:]}"


def _legs(legs: list[tuple[str, str]], qty: int) -> list[dict]:
    """[(occ, action)] with action SELL_TO_OPEN / BUY_TO_OPEN / BUY_TO_CLOSE / SELL_TO_CLOSE."""
    return [{"instrument": {"symbol": occ_padded(o), "instrument_type": "OPTION"},
             "action": act, "units": int(qty)} for o, act in legs]


def _order_args(account_id, legs, qty, limit, effect, pu, secret):
    kw = dict(account_id=account_id, order_type="LIMIT" if limit is not None else "MARKET",
              time_in_force="Day", legs=_legs(legs, qty), user_id=pu, user_secret=secret)
    if limit is not None:
        kw["limit_price"] = f"{float(limit):.2f}"
        kw["price_effect"] = effect
    return kw


async def impact(pu, secret, account_id, legs, qty, limit, effect) -> dict:
    """The broker checks the spread order; nothing is placed."""
    return await _call("impact", "trading.get_option_impact",
                       **_order_args(account_id, legs, qty, limit, effect, pu, secret)) or {}


async def place(pu, secret, account_id, legs, qty, limit, effect, client_order_id="") -> str:
    kw = _order_args(account_id, legs, qty, limit, effect, pu, secret)
    if client_order_id:
        kw["client_order_id"] = client_order_id
    body = await _call("place", "trading.place_mleg_order", **kw) or {}
    oid = str(body.get("brokerage_order_id") or (body.get("orders") or [{}])[0].get("brokerage_order_id") or "")
    if not oid or oid == "None":
        # placed, but no id to follow it by: not a refusal — the caller holds and alerts
        raise SnapTradeError("The broker didn't return an order id.")
    return oid


async def place_option(pu, secret, account_id, occ: str, action: str, qty: int,
                       limit: Optional[float], client_order_id: str = "") -> str:
    """One option (a long call/put): BUY_TO_OPEN or SELL_TO_CLOSE, LIMIT or MARKET. The
    same SnapTrade call Reflex uses for its single contracts (place_force_order)."""
    if action not in ("BUY_TO_OPEN", "SELL_TO_CLOSE"):
        raise SnapTradeError("That order isn't allowed.", local=True)
    kw = dict(account_id=account_id, action=action, order_type="Limit" if limit is not None else "Market",
              time_in_force="Day", symbol=occ_padded(occ), units=float(qty), user_id=pu, user_secret=secret)
    if limit is not None:
        kw["price"] = float(limit)
    if client_order_id:
        kw["client_order_id"] = client_order_id
    body = await _call("place", "trading.place_force_order", **kw) or {}
    oid = str(body.get("brokerage_order_id") or "")
    if not oid or oid == "None":
        raise SnapTradeError("The broker didn't return an order id.")
    return oid


def _status(raw) -> str:
    r = str(raw or "").upper()
    if r in _FILLED:
        return "filled"
    if r in _PARTIAL:
        return "partial"
    if r in _CANCELLED:
        return "cancelled"
    if r in _REJECTED:
        return "rejected"
    if r == "EXPIRED":
        return "expired"
    return "working"


async def order(pu, secret, account_id, order_id: str) -> Optional[dict]:
    """{status, fill} for an order (today's list — E*TRADE's by-id lookup answers not found)."""
    body = await _call("recent_orders", "account_information.get_user_account_recent_orders",
                       account_id=account_id, only_executed=False, user_id=pu, user_secret=secret) or {}
    rows = body.get("orders") if isinstance(body, dict) else body
    for r in rows or []:
        if str(r.get("brokerage_order_id") or "") == str(order_id):
            try:
                # net price of the spread; sign conventions vary by broker → always positive
                fill = abs(float(r["execution_price"])) if r.get("execution_price") is not None else None
            except (TypeError, ValueError):
                fill = None
            return {"status": _status(r.get("status")), "raw": _clean(r.get("status"), 24), "fill": fill}
    return None


def _when(v) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


# E*TRADE's order list spells actions BUY_OPEN / SELL_CLOSE (as Reflex saw, 2026-12-15)
_ACTION_ALIASES = {"BUY_OPEN": "BUY_TO_OPEN", "SELL_CLOSE": "SELL_TO_CLOSE",
                   "SELL_OPEN": "SELL_TO_OPEN", "BUY_CLOSE": "BUY_TO_CLOSE"}


async def find_by_legs(pu, secret, account_id, legs, since: datetime) -> Optional[str]:
    """The broker order id of an order with exactly these legs (OCC, action) placed at or
    after `since` (the newest), or None if the list (last 24 h) has none. SnapTrade's order
    records carry no client_order_id, so a send is matched by what it was. Raises
    SnapTradeError when the list can't be read (unknown ≠ absent)."""
    want = {(o.replace(" ", "").upper(), a.upper()) for o, a in legs}
    body = await _call("recent_orders", "account_information.get_user_account_recent_orders",
                       account_id=account_id, only_executed=False, user_id=pu, user_secret=secret) or {}
    rows = body.get("orders") if isinstance(body, dict) else body
    best, best_at = None, None
    for r in rows or []:
        got = {(str(((lg or {}).get("instrument") or {}).get("symbol") or "").replace(" ", "").upper(),
                _ACTION_ALIASES.get(str((lg or {}).get("action") or "").upper(),
                                    str((lg or {}).get("action") or "").upper()))
               for lg in (r.get("legs") or [])}
        if not got and r.get("option_symbol") and len(want) == 1:   # a single-option order record
            os_ = r.get("option_symbol") or {}
            act = str(r.get("action") or "").upper()
            # option records may say plain BUY / SELL: Simmer only buys to open, sells to close
            act = {"BUY": "BUY_TO_OPEN", "SELL": "SELL_TO_CLOSE"}.get(act, _ACTION_ALIASES.get(act, act))
            got = {(str(os_.get("ticker") or os_.get("symbol") or "").replace(" ", "").upper(), act)}
        at = _when(r.get("time_placed"))
        if got == want and at is not None and at >= since and (best_at is None or at > best_at):
            best, best_at = str(r.get("brokerage_order_id") or "") or None, at
    return best


def _num(v) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


async def fills(pu, secret, account_id) -> list[dict]:
    """The account's filled option orders of the last 24 h, whoever placed them:
    [{id, placed, net, legs: [(occ, action, qty, price or None)]}]. Raises when unreadable."""
    body = await _call("recent_orders", "account_information.get_user_account_recent_orders",
                       account_id=account_id, only_executed=False, user_id=pu, user_secret=secret) or {}
    rows = body.get("orders") if isinstance(body, dict) else body
    out = []
    for r in rows or []:
        done = _status(r.get("status")) == "filled"

        def qty(x: dict) -> float:
            n = _num(x.get("filled_quantity"))
            return n if n is not None else (_num(x.get("total_quantity")) or 1.0) if done else 0.0
        net = _num(r.get("execution_price")) or None
        legs = [(str(((lg or {}).get("instrument") or {}).get("symbol") or ""), str(lg.get("action") or ""),
                 qty(lg), _num(lg.get("execution_price")) or None) for lg in (r.get("legs") or []) if lg]
        if not legs and r.get("option_symbol"):                       # a single-option order record
            os_ = r.get("option_symbol") or {}
            legs = [(str(os_.get("ticker") or os_.get("symbol") or ""), str(r.get("action") or ""), qty(r), net)]
        legs = [(o.replace(" ", "").upper(), a.upper(), q, p) for o, a, q, p in legs if q > 0]
        if legs:
            out.append({"id": str(r.get("brokerage_order_id") or ""), "placed": _when(r.get("time_placed")), "net": net, "legs": legs})
    return out


async def option_positions(pu, secret, account_id) -> set[str]:
    """OCC symbols (no spaces) of every option the account holds. Raises if unreadable."""
    body = await _call("positions", "account_information.get_all_account_positions",
                       account_id=account_id, user_id=pu, user_secret=secret) or {}
    out = set()
    for p in ((body.get("results") if isinstance(body, dict) else None) or []):
        ins = p.get("instrument") if isinstance(p, dict) else None
        if isinstance(ins, dict) and ins.get("kind") == "option":
            occ = str(ins.get("symbol") or "").replace(" ", "").upper()
            if not occ:
                raise SnapTradeError("Your broker's positions couldn't be read.")
            out.add(occ)
    return out


async def cancel(pu, secret, account_id, order_id: str) -> None:
    await _call("cancel", "trading.cancel_order", account_id=account_id,
                brokerage_order_id=order_id, user_id=pu, user_secret=secret)
