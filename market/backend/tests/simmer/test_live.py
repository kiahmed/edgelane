"""Simmer live trading (spec §10): paper credit spreads copied to ONE tested live account."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app import simmer_live as live
from app import simmer_snaptrade as snap

ET = ZoneInfo("America/New_York")
SESSION = "2026-12-21"


def _at(h: int, m: int) -> datetime:
    return datetime(2026, 12, 21, h, m, tzinfo=ET)


def _iso(sec_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=sec_ago)).isoformat()


class Provider:
    async def quote(self, sym):
        return {"last": 600.0}

    async def expirations(self, sym):
        # always coming: the test order reads the real clock and needs an expiry after today
        day = datetime.now(ET).date()
        return [(day + timedelta(days=n)).isoformat() for n in (1, 3, 10)]

    async def chain(self, sym, exp):
        return [{"strike": k, "side": "put", "bid": 0.1, "ask": 0.2}          # the provider's real shape
                for k in range(540, 601, 5)]

    mid: float | None = 0.20                   # any $1-wide spread's live mid (None: no live quotes)

    async def live_chain(self, sym, exp):
        """What the live exits read. Puts gain `mid` per $1 of strike, calls lose it."""
        m = Provider.mid
        return [] if m is None else [
            {"strike": float(k), "side": side, "bid": round(v - 0.02, 4), "ask": round(v + 0.02, 4)}
            for k in range(170, 201) for side, v in (("put", (k - 160) * m), ("call", (210 - k) * m))]


class Broker:
    """Records every order call; answers with the scripted order states."""
    def __init__(self):
        self.sent: list[dict] = []
        self.cancelled: list[str] = []
        self.states: dict[str, dict] = {}
        self.refuse: str | None = None
        self.uncertain = False

    async def submit(self, h, symbol, legs, limit, closing, send_id="", preview=False, kind="credit"):
        if self.refuse:
            raise live.LiveError(self.refuse, uncertain=self.uncertain)
        oid = "" if preview else f"o{len(self.sent) + 1}"
        self.sent.append({"symbol": symbol, "legs": legs, "limit": limit, "closing": closing,
                          "preview": preview, "target": h.target, "id": oid, "send_id": send_id, "kind": kind})
        return oid

    async def order_state(self, h, oid):
        return self.states.get(oid, {"status": "working", "fill": None})

    async def cancel(self, h, oid):
        self.cancelled.append(oid)


@pytest.fixture
def env(monkeypatch):
    Provider.mid = 0.20
    st = {"accounts": [], "orders": [], "paper": [], "bias": [], "fail": set(), "emails": []}
    sa = live.supabase_admin

    def split_top(x):
        out, depth, cur = [], 0, ""
        for ch in x:
            if ch == "," and depth == 0:
                out.append(cur)
                cur = ""
                continue
            depth += ch == "("
            depth -= ch == ")"
            cur += ch
        return out + [cur]

    def match(row, filters):
        for k, v in (filters or {}).items():
            if k == "or":                       # PostgREST or=(col.op.val,…)
                parts = [p.split(".", 1) for p in split_top(v[1:-1])]
                if not any(match(row, {c: rest}) for c, rest in parts):
                    return False
                continue
            op, _, val = v.partition(".")
            cur = row.get(k)
            if op == "eq" and str(cur) != val and not (val in ("true", "false") and str(cur).lower() == val):
                return False
            if op == "in" and str(cur) not in val.strip("()").split(","):
                return False
            if op == "not" and val == "is.null" and cur is None:
                return False
            if op == "is" and val == "null" and cur is not None:
                return False
        return True

    async def select_many(table, select="*", filters=None, order=None, limit=None, offset=None):
        if table in st["fail"]:
            return None
        src = {"simmer_live_accounts": st["accounts"], "simmer_live_orders": st["orders"],
               "simmer_paper_trades": st["paper"], "simmer_market_bias": st["bias"],
               "broker_configs": st.get("configs", [{"id": "bc1", "user_id": "u1", "broker": "tradier",
                                                    "tradier_env": "production", "token_last4": "abcd"}])
               }.get(table, [])
        return [dict(r) for r in src if match(r, filters)]

    async def insert_unique(table, row):
        if any(o["paper_trade_id"] == row["paper_trade_id"] for o in st["orders"]):
            return False
        st["orders"].append({"id": f"L{len(st['orders']) + 1}", "created_at": _iso(), "close_steps": 0, **row})
        return True

    async def update_rows(table, filters, values):
        src = st["accounts"] if table == "simmer_live_accounts" else st["orders"]
        for r in src:
            if match(r, filters):
                r.update(values)
        return True

    async def upsert_row(table, row, on_conflict):
        st["accounts"] = [a for a in st["accounts"] if a["user_id"] != row["user_id"]] + [dict(row)]
        return True

    async def get_broker_config(uid, cid=None):
        return {"id": "bc1", "broker": "tradier", "tradier_token": "user-token", "tradier_env": "production"}

    async def session_close(provider, day):
        return st.get("close", (16, 0))

    broker = Broker()

    async def handle_for(uid, sel, existing=False):
        if st.get("no_handle"):
            raise live.LiveError(st["no_handle"])
        if sel.get("target") == "house" and not existing and not live.is_admin(uid):
            raise live.LiveError("The house account is for admins only.")
        if sel.get("target") == "webull":
            raise live.LiveError("Live orders on Webull aren't supported in Simmer yet.")
        return live.Handle(sel["target"], sel.get("label") or "", account="6YA09610", tradier=st.get("tradier"))

    async def notify(subject, detail):
        st["emails"].append(subject)

    monkeypatch.setattr(sa, "select_many", select_many)
    monkeypatch.setattr(sa, "insert_unique", insert_unique)
    monkeypatch.setattr(sa, "update_rows", update_rows)
    monkeypatch.setattr(sa, "upsert_row", upsert_row)
    monkeypatch.setattr(sa, "get_broker_config", get_broker_config)
    monkeypatch.setattr("app.simmer_paper.session_close", session_close)
    monkeypatch.setattr(live, "handle_for", handle_for)
    monkeypatch.setattr(live, "submit", broker.submit)
    monkeypatch.setattr(live, "order_state", broker.order_state)
    monkeypatch.setattr(live, "cancel", broker.cancel)

    async def find_sent(h, o):
        got, send_id = st.get("found", {}), o["send_id"]
        if got == "unknown":
            return "unknown", None
        return ("found", got[send_id]) if send_id in got else ("absent", None)
    monkeypatch.setattr(live, "find_sent", find_sent)
    from app import simmer_runner
    monkeypatch.setattr(simmer_runner, "may_act", lambda: not st.get("no_lease"))

    class NoNetworkTradier:                   # the backend's Tradier feed: never real in tests
        def __init__(self, *a, **k):
            pass

        def __getattr__(self, name):
            async def fail(*a, **k):
                raise RuntimeError("no network in tests")
            return fail

        async def close(self):
            pass
    monkeypatch.setattr(live, "TradierClient", NoNetworkTradier)

    async def held_contracts(h):
        if st.get("positions") == "error":
            raise live.LiveError("Couldn't read the account's positions")
        return set(st.get("positions", ()))
    monkeypatch.setattr(live, "held_contracts", held_contracts)
    monkeypatch.setattr(live, "_notify", notify)
    monkeypatch.setattr(snap, "configured", lambda: False)
    base = live.get_settings()

    def settings(**kw):
        s = base.model_copy(update={"simmer_admin_user_ids": "admin1", "simmer_live_orders": True, **kw})
        monkeypatch.setattr(live, "get_settings", lambda: s)
    settings()
    st["settings"] = settings
    st["broker"] = broker
    return st


def account(st, uid="u1", target="tradier", status="ok"):
    st["accounts"].append({"user_id": uid, "target": target, "broker_config_id": "bc1",
                           "snaptrade_account_id": None, "label": "Tradier", "test_status": status})


def paper(st, uid="u1", variant="base", sym="NVDA", age=30, credit=0.43, structure="sell_bull_put", **kw):
    t = {"id": f"p{len(st['paper']) + 1}", "user_id": uid, "symbol": sym, "session_date": SESSION,
         "structure": structure, "kind": "credit", "variant": variant, "source": "live",
         "expiration": "2026-12-24", "short_strike": 180.0, "long_strike": 179.0, "qty": 1,
         "entry_credit": credit, "entry_at": _iso(age), "status": "open",
         "origin": "rq",                        # as the table: not null default 'rq'
         **kw}
    st["paper"].append(t)
    return t


async def tick(st, h=10, m=5):
    return await live.run(Provider(), SESSION, _at(h, m), True)


# ---- entries ---------------------------------------------------------------------------------
async def test_a_fresh_paper_credit_spread_goes_live_one_contract_at_the_credit_less_a_cent(env):
    account(env)
    paper(env, credit=0.43)
    assert await tick(env) == 1
    o = env["orders"][0]
    assert o["status"] == "opening" and o["qty"] == 1 and o["open_order_id"] == "o1"
    sent = env["broker"].sent[0]
    assert sent["limit"] == 0.42 and not sent["closing"]
    assert [a for _, a in sent["legs"]] == ["SELL_TO_OPEN", "BUY_TO_OPEN"]
    assert sent["legs"][0][0] == "NVDA261224P00180000"
    assert await tick(env) == 0 and len(env["broker"].sent) == 1          # never sent twice


async def test_live_follows_the_view_the_settings_choose(env):
    account(env)
    paper(env, variant="base")
    b = paper(env, variant="bias")
    env["bias"] = [{"user_id": "u1", "session_date": SESSION, "enabled": True, "bias": "bullish"}]
    await tick(env)
    assert [o["paper_trade_id"] for o in env["orders"]] == [b["id"]]       # bias on → the bias view only


async def test_bias_off_follows_the_base_view(env):
    account(env)
    base = paper(env, variant="base")
    paper(env, variant="bias")
    env["bias"] = [{"user_id": "u1", "session_date": SESSION, "enabled": False}]
    await tick(env)
    assert [o["paper_trade_id"] for o in env["orders"]] == [base["id"]]


@pytest.mark.parametrize("status", ["untested", "failed"])
async def test_nothing_goes_live_until_the_test_is_green(env, status):
    account(env, status=status)
    paper(env)
    await tick(env)
    assert env["orders"] == [] and env["broker"].sent == []


async def test_a_waiting_test_that_still_cannot_check_places_nothing(env):
    account(env, status="waiting")
    paper(env)
    env["broker"].refuse = "The market is closed."
    await tick(env)
    assert env["orders"] == [] and env["accounts"][0]["test_status"] == "waiting"


async def test_no_live_account_means_paper_only(env):
    paper(env)
    await tick(env)
    assert env["orders"] == []


async def test_the_house_account_trades_only_for_an_admin(env):
    account(env, uid="u1", target="house")
    account(env, uid="admin1", target="house")
    paper(env, uid="u1")
    a = paper(env, uid="admin1")
    await tick(env)
    assert [o["paper_trade_id"] for o in env["orders"]] == [a["id"]]


async def test_a_late_paper_trade_is_not_chased(env):
    account(env)
    paper(env, age=live.MIRROR_WINDOW_SEC + 60)
    await tick(env)
    assert env["orders"] == []


async def test_the_master_switch_stops_new_entries(env):
    env["settings"](simmer_live_orders=False)
    account(env)
    paper(env)
    await tick(env)
    assert env["orders"] == []


async def test_no_new_entries_in_the_closing_window(env):
    account(env)
    paper(env)
    await tick(env, 15, 56)
    assert env["orders"] == []


async def test_no_same_day_expiry_is_entered_in_the_last_30_minutes(env):
    account(env)
    paper(env, expiration=SESSION)                  # booked just before the cut-off
    await tick(env, 15, 30)
    assert env["orders"] == []
    paper(env, sym="AMD")                           # a later expiry still goes
    await tick(env, 15, 31)
    assert [o["symbol"] for o in env["orders"]] == ["AMD"]


async def test_a_half_day_moves_the_same_day_cutoff(env):
    env["close"] = (13, 0)
    account(env)
    paper(env, expiration=SESSION)
    await tick(env, 12, 30)
    assert env["orders"] == []
    await tick(env, 12, 29)
    assert len(env["orders"]) == 1


async def test_an_unfilled_same_day_entry_is_cancelled_at_the_cutoff(env):
    account(env)
    paper(env, expiration=SESSION)
    await tick(env, 15, 29)
    assert env["orders"][0]["status"] == "opening" and env["broker"].cancelled == []
    await tick(env, 15, 30)
    assert env["broker"].cancelled == ["o1"]


async def test_a_same_day_position_already_open_is_kept_after_the_cutoff(env):
    account(env)
    paper(env, expiration=SESSION)
    await tick(env, 15, 0)
    env["broker"].states["o1"] = {"status": "filled", "fill": 0.42}
    await tick(env, 15, 1)
    await tick(env, 15, 35)
    assert env["orders"][0]["status"] == "open" and len(env["broker"].sent) == 1


async def test_a_refused_entry_is_recorded_and_not_retried(env):
    account(env)
    paper(env)
    env["broker"].refuse = "Tradier: not approved for spreads"
    await tick(env)
    o = env["orders"][0]
    assert o["status"] == "failed" and "spreads" in o["error"]
    env["broker"].refuse = None
    await tick(env)
    assert env["broker"].sent == []


# ---- fills, exits ------------------------------------------------------------------------------
async def _opened(env, credit=0.43):
    account(env)
    t = paper(env, credit=credit)
    await tick(env)
    env["broker"].states["o1"] = {"status": "filled", "fill": 0.42}
    await tick(env)
    o = env["orders"][0]
    assert o["status"] == "open" and o["open_fill"] == 0.42
    return t, o


async def test_an_unfilled_entry_is_cancelled_then_marked_not_filled(env):
    account(env)
    paper(env)
    await tick(env)
    env["orders"][0]["open_sent_at"] = _iso(live.ENTRY_WAIT_SEC + 5)
    await tick(env)
    assert env["broker"].cancelled == ["o1"]
    env["broker"].states["o1"] = {"status": "cancelled", "fill": None}
    await tick(env)
    assert env["orders"][0]["status"] == "not_filled"


async def test_the_paper_close_buys_the_spread_back_and_books_the_pnl(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    await tick(env, 11, 0)
    x = env["broker"].sent[-1]
    assert x["closing"] and x["limit"] == 0.20                         # the live mid
    assert [a for _, a in x["legs"]] == ["BUY_TO_CLOSE", "SELL_TO_CLOSE"]
    assert o["status"] == "closing" and o["close_reason"] == "exit"
    env["broker"].states[o["close_order_id"]] = {"status": "filled", "fill": 0.21}
    await tick(env, 11, 1)
    assert o["status"] == "closed" and o["pnl"] == 21.0                 # (0.42 − 0.21) × 100


async def _reprice(env, o, mid, hh=11, mm=5):
    """The mid moves; the working exit is a step old: Simmer cancels it and the broker confirms."""
    Provider.mid = mid
    o["close_sent_at"] = o["cancel_at"] = _iso(live.CLOSE_STEP_SEC + 1)
    old = o["close_order_id"]
    await tick(env, hh, mm)
    assert env["broker"].cancelled[-1] == old
    env["broker"].states[old] = {"status": "cancelled", "fill": None}
    await tick(env, hh, mm)
    return env["broker"].sent[-1]["limit"]


async def test_an_unfilled_exit_follows_the_live_mid_and_never_goes_at_market_early(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.90, exit_reason="exit")     # the paper price is not used
    await tick(env, 11, 0)
    limits = [env["broker"].sent[-1]["limit"]]
    for mid in (0.31, 0.27, 0.24, 0.22, 0.25):
        limits.append(await _reprice(env, o, mid))
    assert limits == [0.20, 0.31, 0.27, 0.24, 0.22, 0.25]
    sent = len(env["broker"].cancelled)
    o["close_sent_at"] = o["cancel_at"] = _iso(live.CLOSE_STEP_SEC + 1)
    await tick(env, 11, 9)                                             # same mid: keeps its place
    assert len(env["broker"].cancelled) == sent and not o.get("manual_at")


async def test_no_live_quote_means_no_exit_order_until_the_last_minutes(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    Provider.mid = None
    n = len(env["broker"].sent)
    await tick(env, 11, 0)
    assert len(env["broker"].sent) == n and o["status"] == "open"
    await tick(env, 15, 57)
    assert env["broker"].sent[-1]["limit"] is None


# ---- manual control ----------------------------------------------------------------------------
async def _exiting(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    await tick(env, 11, 0)
    env["positions"] = {occ for occ, _ in live.spread_legs(o, False)}
    return o


@pytest.mark.parametrize("state", [{"status": "cancelled", "fill": None},
                                   {"status": "working", "fill": None, "limit": 0.12}])
async def test_an_exit_the_user_cancels_or_edits_is_left_alone_until_the_close(env, state):
    o = await _exiting(env)
    first = o["close_order_id"]
    env["broker"].states[first] = state
    n = len(env["broker"].sent)
    for m in range(1, 40):
        o["close_sent_at"] = _iso(live.CLOSE_STEP_SEC * m)
        Provider.mid = 0.20 + m / 100
        await tick(env, 11, m)
    assert o["manual_at"] and len(env["broker"].sent) == n and not env["broker"].cancelled
    assert o["status"] == "closing" and not env["emails"]
    Provider.mid = 0.33
    await tick(env, 15, 55)                                            # still held: Simmer closes it
    if state["status"] == "working":
        assert env["broker"].cancelled == [first]
        env["broker"].states[first] = {"status": "cancelled", "fill": None}
        await tick(env, 15, 55)
    assert len(env["broker"].sent) == n + 1 and env["broker"].sent[-1]["limit"] == 0.33
    await tick(env, 15, 56)
    assert len(env["broker"].sent) == n + 1                            # its own order, not re-cancelled


async def test_an_edited_exit_that_fills_is_booked_at_its_fill(env):
    o = await _exiting(env)
    env["broker"].states[o["close_order_id"]] = {"status": "working", "fill": None, "limit": 0.12}
    await tick(env, 11, 1)
    env["broker"].states[o["close_order_id"]] = {"status": "filled", "fill": 0.12}
    await tick(env, 11, 2)
    assert o["status"] == "closed" and o["pnl"] == 30.0


async def test_a_position_the_user_closed_is_never_closed_twice(env):
    o = await _exiting(env)
    env["broker"].states[o["close_order_id"]] = {"status": "cancelled", "fill": None}
    await tick(env, 11, 1)
    n, env["positions"] = len(env["broker"].sent), set()               # they closed it themselves
    await tick(env, 15, 55)
    assert o["status"] == "closed" and o["pnl"] is None and len(env["broker"].sent) == n


class Orders:
    """The broker's own order list (Tradier's shape)."""
    def __init__(self, *orders):
        self.orders = list(orders)

    async def get_orders(self, account):
        return self.orders

    async def close(self):
        pass


def _spread_order(o, px1, px2, net=None, when=0, **kw):
    """A filled order of the user's own, closing both legs of `o`."""
    (first, act1), (second, act2) = live.spread_legs(o, True)
    return {"id": 9, "status": "filled", "create_date": _iso(when), "avg_fill_price": net, "leg": [
        {"option_symbol": first, "side": act1.lower(), "exec_quantity": 1, "avg_fill_price": px1},
        {"option_symbol": second, "side": act2.lower(), "exec_quantity": 1, "avg_fill_price": px2}], **kw}


async def test_a_position_the_user_closed_is_booked_at_their_fill(env):
    o = await _exiting(env)
    env["broker"].states[o["close_order_id"]] = {"status": "cancelled", "fill": None}
    await tick(env, 11, 1)
    n, env["positions"] = len(env["broker"].sent), set()
    env["tradier"] = Orders(_spread_order(o, 0.50, 0.38))
    await tick(env, 15, 55)
    assert o["status"] == "closed" and o["close_fill"] == 0.12 and o["pnl"] == 30.0     # 0.42 − 0.12
    assert o["error"] == live.CLOSED_BY_USER and len(env["broker"].sent) == n


async def test_closing_it_without_touching_a_simmer_order_sends_no_second_exit(env):
    t, o = await _opened(env)
    env["positions"], env["tradier"] = set(), Orders(_spread_order(o, 0.50, 0.38))
    n = len(env["broker"].sent)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    await tick(env, 11, 0)
    assert o["status"] == "closed" and o["pnl"] == 30.0 and len(env["broker"].sent) == n


async def test_a_closing_order_is_enough_whatever_the_positions_or_prices_say(env):
    t, o = await _opened(env)
    env["positions"] = "error"                                       # the positions can't be read
    env["tradier"] = Orders(_spread_order(o, None, None))            # and no price is listed
    n = len(env["broker"].sent)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    await tick(env, 11, 0)
    assert o["status"] == "closed" and o["pnl"] is None and o["error"] == live.PRICE_PENDING
    assert len(env["broker"].sent) == n


async def test_no_closing_order_means_simmer_exits_even_if_no_position_shows(env):
    t, o = await _opened(env)                                        # a positions list can lag
    env["positions"], env["tradier"] = set(), Orders()
    n = len(env["broker"].sent)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    await tick(env, 11, 0)
    assert o["status"] == "closing" and len(env["broker"].sent) == n + 1


async def test_the_price_lookup_runs_after_the_exits(env, monkeypatch):
    monkeypatch.setattr(live, "_priced_at", None)
    t, o = await _opened(env)
    n, seen = len(env["broker"].sent), []

    async def lookup(session):
        seen.append((len(env["broker"].sent), live._lock.locked()))
        raise RuntimeError("never stops the loop")
    monkeypatch.setattr(live, "_price_user_closes", lookup)
    await live.advance(Provider(), SESSION, _at(15, 56))
    assert seen == [(n + 1, False)]                                  # the exit was already out


async def test_one_slow_broker_never_costs_another_its_price(env, monkeypatch):
    monkeypatch.setattr(live, "PRICE_LOOKUP_SEC", 0.05)
    row = {"session_date": SESSION, "status": "closed", "pnl": None, "open_fill": 0.42, "user_id": "u1",
           "target": "tradier", "structure": "sell_bull_put", "expiration": "2026-12-24", "short_strike": 180,
           "long_strike": 179, "qty": 1}
    env["orders"] += [{**row, "id": "A", "symbol": "SLOW"}, {**row, "id": "B", "symbol": "NVDA"}]

    async def user_close(h, o):
        if o["symbol"] == "SLOW":
            await live.asyncio.sleep(5)
        return True, 0.12
    monkeypatch.setattr(live, "user_close", user_close)
    await live._price_user_closes(SESSION)
    assert [x["pnl"] for x in env["orders"]] == [None, 30.0]


async def test_an_extra_lot_the_user_closes_leaves_simmers_own_exit_on(env):
    t, o = await _opened(env)
    more = _spread_order(o, 0.60, 0.20, when=0, id=7)
    for lg, side in zip(more["leg"], ("sell_to_open", "buy_to_open")):
        lg["side"] = side
    env["tradier"] = Orders(more, _spread_order(o, 0.50, 0.38))      # opened one more, closed one
    n = len(env["broker"].sent)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    await tick(env, 11, 0)
    assert o["status"] == "closing" and len(env["broker"].sent) == n + 1


async def test_a_fill_the_broker_lists_late_is_booked_at_the_end_of_the_day(env, monkeypatch):
    monkeypatch.setattr(live, "_priced_at", None)
    o = await _exiting(env)
    env["broker"].states[o["close_order_id"]] = {"status": "cancelled", "fill": None}
    await tick(env, 11, 1)
    env["positions"], env["tradier"] = set(), Orders()
    await tick(env, 15, 55)
    assert o["status"] == "closed" and o["pnl"] is None and o["error"] == live.PRICE_PENDING
    env["tradier"] = Orders(_spread_order(o, 0.50, 0.38))
    await live.advance(Provider(), SESSION, _at(15, 57))
    assert o["pnl"] == 30.0 and o["error"] == live.CLOSED_BY_USER


def test_the_users_closing_price_by_order_shape():
    o = {"symbol": "NVDA", "structure": "sell_bull_put", "expiration": "2026-12-24", "short_strike": 180,
         "long_strike": 179, "qty": 1, "open_sent_at": _iso(3600)}
    (short, _), (long_, _) = live.spread_legs(o, True)

    def price(*orders, pos=o):
        return live.close_price(pos, live._tradier_fills(list(orders)))[1]
    whole = _spread_order(o, 0.50, 0.38)
    assert price(whole) == 0.12
    # each leg on its own, in two single-option orders
    one = {"status": "filled", "create_date": _iso(60), "option_symbol": short, "side": "buy_to_close",
           "exec_quantity": 1, "avg_fill_price": 0.55}
    two = {**one, "option_symbol": long_, "side": "sell_to_close", "avg_fill_price": 0.30}
    assert price(one, two) == 0.25
    assert price(one) is None                                        # half closed is not closed
    assert price(_spread_order(o, None, None, net=0.14)) == 0.14      # only the net is listed
    assert price(_spread_order(o, 0.50, 0.38, when=7200)) is None     # an earlier position's exit
    never = _spread_order(o, 0.50, 0.38, status="canceled")
    for lg in never["leg"]:
        lg["exec_quantity"] = 0
    assert price(never) is None
    opened = _spread_order(o, 0.50, 0.38)
    for lg, side in zip(opened["leg"], ("buy_to_open", "sell_to_open")):
        lg["side"] = side
    assert price(opened) is None                                     # opening orders never count
    # what they trade on the same contracts afterwards doesn't count
    again = _spread_order(o, 0.80, 0.40)
    for lg in again["leg"]:
        lg["exec_quantity"] = 5
    assert price(again, _spread_order(o, 0.50, 0.38, when=600)) == 0.12
    four = _spread_order(o, None, None, net=0.90)
    four["leg"] += [{"option_symbol": "X", "side": "sell_to_close", "exec_quantity": 1}] * 2
    assert live.close_price(o, live._tradier_fills([four])) == (True, None)     # closed, price unknown
    # our own entry in the list is not "more of it"; a lot opened after ours was closed isn't ours
    ours = {**o, "open_order_id": "1"}
    entry = {**opened, "id": 1, "create_date": _iso(3500)}
    assert price(entry, _spread_order(o, 0.50, 0.38, when=600), {**opened, "id": 2}, pos=ours) == 0.12
    assert price(entry, {**opened, "id": 2, "create_date": _iso(900)},
                 _spread_order(o, 0.50, 0.38, when=600), pos=ours) is None
    # one leg closed alone, reopened, then both closed at a net only: the price can't be told
    again_short = {**one, "id": 3, "side": "sell_to_open", "create_date": _iso(50)}
    net_only = _spread_order(o, None, None, net=0.12)
    assert live.close_price(ours, live._tradier_fills([entry, one, again_short, net_only])) == (True, None)
    debit = {**o, "structure": "buy_bull_call", "short_strike": 181, "long_strike": 180}
    assert price(_spread_order(debit, 0.90, 0.40), pos=debit) == 0.50    # sold the long, bought the short


async def _answer(x):
    return x


async def test_snaptrade_fills_are_read_the_same_way(monkeypatch):
    o = {"symbol": "NVDA", "structure": "sell_bull_put", "expiration": "2026-12-24", "short_strike": 180,
         "long_strike": 179, "qty": 1, "open_sent_at": "2026-12-21T15:00:00+00:00"}
    legs = live.spread_legs(o, True)
    row = {**_st_order(legs, "2026-12-21T16:00:00Z"), "status": "EXECUTED", "execution_price": "0.12"}

    async def call(what, method, **kw):
        return {"orders": [row]}
    monkeypatch.setattr(snap, "_call", call)
    assert live.close_price(o, await snap.fills("u", "s", "a")) == (True, 0.12)      # the order's net
    for lg in row["legs"]:
        lg["execution_price"] = "0"                                                  # 0 = not given
    assert live.close_price(o, await snap.fills("u", "s", "a")) == (True, 0.12)
    for lg, px, act in zip(row["legs"], ("0.50", "0.35"), ("BUY_CLOSE", "SELL_CLOSE")):
        lg.update(execution_price=px, filled_quantity="1", action=act)
    assert live.close_price(o, await snap.fills("u", "s", "a")) == (True, 0.15)      # its legs
    both, solo = [row], []
    for lg, px in zip(row["legs"], ("0.50", "0.35")):                                # one order per leg
        solo.append({**row, "legs": [{**lg, "execution_price": None}], "execution_price": px})
    monkeypatch.setattr(snap, "_call", lambda *a, **k: _answer({"orders": solo}))
    assert live.close_price(o, await snap.fills("u", "s", "a")) == (True, 0.15)
    monkeypatch.setattr(snap, "_call", lambda *a, **k: _answer({"orders": both}))
    row["status"] = "CANCELED"
    for lg in row["legs"]:
        lg["filled_quantity"] = None
    assert await snap.fills("u", "s", "a") == []


async def test_an_entry_the_user_reprices_is_not_cancelled_and_its_position_stays_theirs(env):
    account(env)
    t = paper(env)
    await tick(env)
    o = env["orders"][0]
    env["broker"].states["o1"] = {"status": "working", "fill": None, "limit": 0.55}
    o["open_sent_at"] = _iso(live.ENTRY_WAIT_SEC + 60)
    await tick(env, 10, 5)
    await tick(env, 10, 6)
    assert o["manual_at"] and env["broker"].cancelled == []
    env["broker"].states["o1"] = {"status": "filled", "fill": 0.55}
    await tick(env, 10, 7)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    n = len(env["broker"].sent)
    await tick(env, 11, 0)
    assert o["status"] == "open" and len(env["broker"].sent) == n


async def test_simmers_own_cancel_is_never_taken_for_the_users(env):
    o = await _exiting(env)
    await _reprice(env, o, 0.28)
    assert not o.get("manual_at") and o["close_order_id"]


async def test_tradier_reports_the_orders_current_limit():
    class T:
        async def get_order(self, acct, oid):
            return {"status": "open", "price": "0.30"}
    st = await live.order_state(live.Handle("tradier", "T", account="A", tradier=T()), "1")
    assert st["status"] == "working" and st["limit"] == 0.30


async def test_the_close_window_exits_even_while_paper_is_open(env):
    t, o = await _opened(env)
    await tick(env, 15, 55)
    assert o["status"] == "closing" and o["close_reason"] == "close"
    assert env["broker"].sent[-1]["closing"]


async def test_exits_go_at_market_from_15_57(env):
    t, o = await _opened(env)
    await tick(env, 15, 57)
    assert env["broker"].sent[-1]["limit"] is None


async def test_a_failed_exit_send_is_retried_and_the_admin_is_told(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    env["broker"].refuse = "broker down"
    for _ in range(live.CLOSE_TRIES_ALERT):
        o["send_at"] = _iso(live.CLOSE_STEP_SEC + 1)          # a refused exit waits a step
        await tick(env, 11, 0)
    assert o["status"] == "closing" and not o.get("close_order_id") and "broker down" in o["error"]
    assert len(env["emails"]) == 1
    env["broker"].refuse = None
    o["send_at"] = _iso(live.CLOSE_STEP_SEC + 1)
    await tick(env, 11, 1)
    assert o["close_order_id"] and env["broker"].sent[-1]["limit"] == 0.20   # back at the mid


async def test_an_entry_filling_after_the_paper_closed_is_bought_straight_back(env):
    account(env)
    t = paper(env)
    await tick(env)
    t.update(status="closed", exit_debit=0.30, exit_reason="flip")
    await tick(env)
    assert env["broker"].cancelled == ["o1"]                            # paper gone → cancel the entry
    env["broker"].states["o1"] = {"status": "filled", "fill": 0.42}     # … but it had filled
    await tick(env)
    await tick(env)
    assert env["orders"][0]["status"] == "closing" and env["broker"].sent[-1]["closing"]


async def test_the_live_loop_has_nothing_to_do_without_working_orders(env):
    assert await live.advance(Provider(), SESSION, _at(11, 0)) is None


# ---- picking and testing an account --------------------------------------------------------------
async def test_a_saved_connection_is_listed_as_a_regular_account_with_its_ending(env):
    live._acct_cache.clear()
    env["settings"](devmode=False, tradier_env="production", tradier_token="house-token")
    for uid in ("u1", "admin1"):
        opts = await live.options(uid)
        assert "house" not in [o["key"] for o in opts]               # no special house entry
    o = (await live.options("u1"))[0]
    assert o["key"] == "bc:bc1" and o["label"] == "Tradier ····9610" and o["detail"] == "production"
    with pytest.raises(live.LiveError):
        await live.select("u1", "house")


async def test_the_test_finds_strikes_in_the_providers_real_chain_shape(env):
    t = await live._test_spread(Provider())
    assert t["short_strike"] > t["long_strike"]


async def test_a_disabled_link_offers_reconnect(monkeypatch, env):
    async def user(uid):
        return ("p", "s")

    async def accounts(pu, secret):
        return [{"id": "a1", "name": "Brokerage", "broker": "E*Trade", "mask": "…gz9A", "trade": True,
                 "disabled": True, "connection": "c1"}]
    monkeypatch.setattr(snap, "configured", lambda: True)
    monkeypatch.setattr(snap, "user", user)
    monkeypatch.setattr(snap, "accounts", accounts)
    o = [x for x in await live.options("u1") if x["target"] == "snaptrade"][0]
    assert o["label"] == "E*Trade ····gz9A" and o["reconnect"] == "c1" and o["can_trade"] is False


async def test_a_new_pick_starts_untested_and_none_turns_live_off(env):
    sel = await live.select("u1", "bc:bc1")
    assert sel["target"] == "tradier" and sel["test_status"] == "untested"
    assert (await live.select("u1", None))["target"] is None


async def test_the_connection_test_goes_green_on_an_accepted_preview(env):
    await live.select("u1", "bc:bc1")
    got = await live.test("u1", Provider())
    assert got["test_status"] == "ok"
    p = env["broker"].sent[-1]
    assert p["preview"] and p["symbol"] == "SPY" and p["limit"] == 0.05


async def test_a_closed_market_leaves_the_test_waiting_then_it_reruns_at_the_open(env):
    await live.select("u1", "bc:bc1")
    env["broker"].refuse = "The market is closed."
    assert (await live.test("u1", Provider()))["test_status"] == "waiting"
    env["broker"].refuse = None
    env["accounts"][0]["tested_at"] = _iso(live.RETEST_EVERY_SEC + 1)
    await tick(env, 9, 31)
    assert env["accounts"][0]["test_status"] == "ok"


async def test_a_refused_preview_fails_the_test(env):
    await live.select("u1", "bc:bc1")
    env["broker"].refuse = "Tradier: account not approved for spreads"
    got = await live.test("u1", Provider())
    assert got["test_status"] == "failed" and "spreads" in got["test_detail"]


# ---- pieces ----------------------------------------------------------------------------------
def test_prices_round_to_the_cent_the_safe_way():
    assert live.cents_down(0.429) == 0.42 and live.cents_down(0.004) == 0.01
    assert live.cents_up(0.201) == 0.21 and live.cents_up(0.21) == 0.21


def test_snaptrade_legs_use_padded_occ_symbols():
    legs = snap._legs([("NVDA261224P00180000", "SELL_TO_OPEN")], 1)
    assert legs[0]["instrument"] == {"symbol": "NVDA  261224P00180000", "instrument_type": "OPTION"}
    with pytest.raises(snap.SnapTradeError):
        snap.occ_padded("garbage")


def test_snaptrade_errors_never_quote_the_request():
    class E(Exception):
        status, body = 400, {"code": "1076", "detail": "Option level too low"}
    e = snap._error("place", E("https://api.snaptrade.com/...?userSecret=SECRET"))
    assert "SECRET" not in e.public and "Option level too low" in e.public


async def test_snaptrade_registers_a_prefixed_user_only_when_there_is_none(monkeypatch):
    calls, saved = [], {}

    async def rpc(fn, payload):
        return [saved] if saved else []

    async def call(what, fn, **kw):
        calls.append((fn, kw))
        return {"userId": kw["user_id"], "userSecret": "s"}

    async def insert(table, row, conflict):
        saved.update(provider_user_id=row["provider_user_id"], user_secret=row["user_secret"])
        return True
    monkeypatch.setattr(snap.supabase_admin, "_rpc", rpc)
    monkeypatch.setattr(snap, "_call", call)
    monkeypatch.setattr(snap.supabase_admin, "insert_row_ignore_duplicates", insert)
    assert await snap.ensure_user("u1") == ("simmer-u1", "s")
    assert calls == [("authentication.register_snap_trade_user", {"user_id": "simmer-u1"})]
    assert await snap.ensure_user("u1") == ("simmer-u1", "s") and len(calls) == 1   # never again


async def test_a_failed_snaptrade_read_never_registers_over_the_shared_link(monkeypatch):
    async def rpc(fn, payload):
        return None                                          # a database blip

    async def call(*a, **k):
        raise AssertionError("must not register")
    monkeypatch.setattr(snap.supabase_admin, "_rpc", rpc)
    monkeypatch.setattr(snap, "_call", call)
    with pytest.raises(snap.SnapTradeError):
        await snap.ensure_user("u1")


def test_snaptrade_fills_are_always_positive():
    assert snap._status("EXECUTED") == "filled"


def test_snaptrade_never_deletes_users_connections_or_secrets():
    import inspect
    src = inspect.getsource(snap)
    for forbidden in ("delete_snap_trade_user", "delete_connection", "reset_snap_trade_user_secret",
                      "remove_brokerage_authorization"):
        assert forbidden not in src


# ---- routes ----------------------------------------------------------------------------------
async def test_get_live_shows_options_selection_and_orders(env, monkeypatch):
    from app.routes import simmer as r
    monkeypatch.setattr(r.simmer_snaptrade, "configured", lambda: False)
    await live.select("u1", "bc:bc1")
    got = await r.get_live(user={"id": "u1"})
    assert got["admin"] is False and got["live_orders_on"] is r.get_settings().simmer_live_orders
    assert got["selected"]["key"] == "bc:bc1" and got["selected"]["test_status"] == "untested"
    assert [o["key"] for o in got["options"]] == ["bc:bc1"] and got["orders"] == []


@pytest.mark.parametrize("body", [
    {"broker": "tradier"},
    {"broker": "tradier", "tradier_token": "t", "tradier_env": "paper"},
    {"broker": "webull", "webull_app_key": "k"},
    {"broker": "schwab"},
])
async def test_adding_a_broker_needs_its_keys(env, body):
    from fastapi import HTTPException
    from app.routes import simmer as r
    with pytest.raises(HTTPException) as e:
        await r.add_live_broker(r.LiveBroker(**body), user={"id": "u1"})
    assert e.value.status_code == 422


async def test_an_added_broker_is_saved_inactive(env, monkeypatch):
    from app.routes import simmer as r
    saved = []

    async def insert_row(table, row):
        saved.append((table, row))
        return True
    monkeypatch.setattr(r.supabase_admin, "insert_row", insert_row)
    await r.add_live_broker(r.LiveBroker(broker="tradier", tradier_token=" tok "), user={"id": "u1"})
    assert saved == [("broker_configs", {"user_id": "u1", "broker": "tradier", "is_active": False,
                                         "simmer_only": True, "tradier_token": "tok", "tradier_env": "production",
                                         "tradier_account_id": None})]


async def test_connect_needs_snaptrade_set_up(env, monkeypatch):
    from fastapi import HTTPException
    from app.routes import simmer as r
    monkeypatch.setattr(r.simmer_snaptrade, "configured", lambda: False)
    with pytest.raises(HTTPException) as e:
        await r.connect_live(r.LiveConnect(), user={"id": "u1"})
    assert e.value.status_code == 503


# ---- review fixes ------------------------------------------------------------------------------
async def test_an_entry_with_no_clear_answer_stays_tracked_and_is_found_by_its_send_id(env):
    account(env)
    paper(env)
    env["broker"].refuse, env["broker"].uncertain = "Tradier: timed out", True
    await tick(env)
    o = env["orders"][0]
    assert o["status"] == "opening" and not o.get("open_order_id") and o["send_id"] and env["emails"]
    env["broker"].refuse = None
    await tick(env)
    assert env["broker"].sent == [] or all(x["preview"] for x in env["broker"].sent)   # never re-sent
    env["found"] = {o["send_id"]: "o77"}
    await tick(env)
    assert o["open_order_id"] == "o77" and o["send_id"] is None      # adopted: followed like any entry


async def test_an_entry_not_at_the_broker_after_the_wait_is_failed(env):
    account(env)
    paper(env)
    env["broker"].refuse, env["broker"].uncertain = "Tradier: timed out", True
    await tick(env)
    o = env["orders"][0]
    o["send_at"] = _iso(live.ENTRY_WAIT_SEC + 5)
    await tick(env)
    assert o["status"] == "failed" and o["send_id"] is None


async def test_an_unreadable_order_list_never_counts_as_absent(env):
    account(env)
    paper(env)
    env["broker"].refuse, env["broker"].uncertain = "SnapTrade: no answer", True
    await tick(env)
    o = env["orders"][0]
    o["send_at"] = _iso(live.ENTRY_WAIT_SEC + 5)
    env["found"] = "unknown"
    await tick(env)
    assert o["status"] == "opening" and o["send_id"]                  # held, operator told


async def test_an_exit_with_no_clear_answer_is_never_sent_twice(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    env["broker"].refuse, env["broker"].uncertain = "no answer", True
    await tick(env, 11, 0)
    sid = o["send_id"]
    assert sid and o["status"] == "open"
    env["broker"].refuse = None
    before = len(env["broker"].sent)
    for _ in range(3):
        await tick(env, 11, 0)
    assert len(env["broker"].sent) == before                          # waiting for the lookup
    env["found"] = {sid: "o9"}
    await tick(env, 11, 1)
    assert o["status"] == "closing" and o["close_order_id"] == "o9"


async def test_an_exit_not_at_the_broker_is_sent_again_with_a_new_id(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    env["broker"].refuse, env["broker"].uncertain = "no answer", True
    await tick(env, 11, 0)
    first = o["send_id"]
    env["broker"].refuse = None
    o["send_at"] = _iso(live.CLOSE_STEP_SEC + 1)
    await tick(env, 11, 1)                                            # absent → cleared
    await tick(env, 11, 1)                                            # … and re-sent
    assert o["close_order_id"] and env["broker"].sent[-1]["send_id"] not in ("", first)


async def test_every_send_has_its_own_id(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    await tick(env, 11, 0)
    o["close_sent_at"], Provider.mid = _iso(live.CLOSE_STEP_SEC + 1), 0.25
    await tick(env, 11, 2)
    env["broker"].states[o["close_order_id"]] = {"status": "cancelled", "fill": None}
    await tick(env, 11, 3)
    ids = [x["send_id"] for x in env["broker"].sent if not x["preview"]]
    assert len(ids) == len(set(ids)) == 3


async def test_entry_cancels_back_off(env):
    account(env)
    paper(env)
    await tick(env)
    env["orders"][0]["open_sent_at"] = _iso(live.ENTRY_WAIT_SEC + 5)
    for _ in range(4):
        await tick(env)
    assert env["broker"].cancelled == ["o1"]


async def test_a_test_result_lands_on_the_account_that_was_tested(env, monkeypatch):
    await live.select("u1", "bc:bc1")
    real_submit = env["broker"].submit

    async def submit(h, *a, **k):                            # the user picks another key mid-test
        env["accounts"][0]["broker_config_id"] = "bc2"
        return await real_submit(h, *a, **k)
    monkeypatch.setattr(live, "submit", submit)
    await live.test("u1", Provider())
    assert env["accounts"][0]["test_status"] == "untested"


async def test_a_broker_read_failure_is_an_error_not_an_empty_list(env):
    env["fail"].add("broker_configs")
    with pytest.raises(live.LiveError):
        await live.options("u1")


async def test_a_duplicate_broker_key_is_refused(env, monkeypatch):
    from fastapi import HTTPException
    from app.routes import simmer as r
    env["configs"] = [{"id": "bc1", "user_id": "u1", "broker": "tradier", "tradier_env": "production",
                       "token_last4": "abcd"}]

    async def insert_row(table, row):
        raise AssertionError("must not save")
    monkeypatch.setattr(r.supabase_admin, "insert_row", insert_row)
    with pytest.raises(HTTPException) as e:
        await r.add_live_broker(r.LiveBroker(broker="tradier", tradier_token="xxxxabcd"), user={"id": "u1"})
    assert e.value.status_code == 409


async def test_a_house_position_still_closes_after_its_admin_is_removed(env):
    account(env, uid="admin1", target="house")
    t = paper(env, uid="admin1")
    await tick(env)
    env["broker"].states["o1"] = {"status": "filled", "fill": 0.42}
    await tick(env)
    env["settings"](simmer_admin_user_ids="")
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    await tick(env, 11, 0)
    assert env["orders"][0]["status"] == "closing"


async def test_a_position_that_cannot_reach_its_broker_alerts_the_operator(env):
    t, o = await _opened(env)
    env["no_handle"] = "That Tradier connection is gone."
    t.update(status="closed", exit_debit=0.20)
    await tick(env, 11, 0)
    await tick(env, 11, 1)
    assert len(env["emails"]) == 1 and o["status"] == "open" and "gone" in o["error"]


async def test_a_stuck_exit_alerts_once(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20, exit_reason="exit")
    await tick(env, 11, 0)
    o["exit_started_at"] = _iso(live.STUCK_SEC + 1)
    await tick(env, 11, 1)
    await tick(env, 11, 2)
    assert len(env["emails"]) == 1


async def test_half_day_market_exit_time(env):
    env["close"] = (13, 0)
    assert await live._window(Provider(), SESSION, _at(12, 57)) == (True, (12, 57))
    env["close"] = (16, 0)
    assert await live._window(Provider(), SESSION, _at(12, 57)) == (False, (15, 57))


async def test_a_waiting_test_reruns_at_most_every_five_minutes(env):
    await live.select("u1", "bc:bc1")
    env["broker"].refuse = "The market is closed."
    await live.test("u1", Provider())
    env["broker"].refuse = None
    await tick(env, 10, 0)                                   # tested seconds ago → not yet
    assert env["accounts"][0]["test_status"] == "waiting"
    env["accounts"][0]["tested_at"] = _iso(live.RETEST_EVERY_SEC + 1)
    await tick(env, 10, 6)
    assert env["accounts"][0]["test_status"] == "ok"


# ---- third review ------------------------------------------------------------------------------
def test_sdk_booleans_and_nulls_read_as_booleans_and_nulls():
    from snaptrade_client.model.brokerage_authorization import BrokerageAuthorization
    x = BrokerageAuthorization(disabled=False, type="trade", id="11111111-1111-1111-1111-111111111111",
                               name="E")
    assert snap._plain(x)["disabled"] is False
    y = BrokerageAuthorization(disabled=True, type="read", id="11111111-1111-1111-1111-111111111111",
                               name="E")
    assert snap._plain(y)["disabled"] is True


def _st_order(legs, placed, oid="b1"):
    return {"brokerage_order_id": oid, "time_placed": placed,
            "legs": [{"instrument": {"symbol": occ[:-15].ljust(6) + occ[-15:]}, "action": act} for occ, act in legs]}


async def test_a_snaptrade_send_is_matched_by_its_legs_and_time(monkeypatch):
    o = {"symbol": "NVDA", "structure": "sell_bull_put", "expiration": "2026-12-24", "short_strike": 180,
         "long_strike": 179, "send_kind": "close", "send_id": "x", "send_at": "2026-12-21T16:00:00+00:00"}
    legs = live.spread_legs(o, True)
    rows = []

    async def call(what, method, **kw):
        if rows == "boom":
            raise snap.SnapTradeError("no answer")
        return {"orders": rows}
    monkeypatch.setattr(snap, "_call", call)
    h = live.Handle("snaptrade", "E*TRADE", account="A1", pu="p", secret="s")
    rows.extend([_st_order(legs, "2026-12-21T15:58:00Z", "old"),            # an earlier send
                 _st_order(live.spread_legs(o, False), "2026-12-21T16:00:02Z", "entry")])  # other legs
    assert await live.find_sent(h, o) == ("absent", None)
    rows.append(_st_order(legs, "2026-12-21T16:00:01Z", "new"))
    assert await live.find_sent(h, o) == ("found", "new")
    rows = "boom"
    monkeypatch.setattr(snap, "_call", call)
    assert await live.find_sent(h, o) == ("unknown", None)


async def test_a_local_snaptrade_refusal_is_definite(monkeypatch):
    async def place(*a, **k):
        raise snap.SnapTradeError("That option contract isn't valid.", local=True)
    monkeypatch.setattr(snap, "place", place)
    h = live.Handle("snaptrade", "E*TRADE", account="A1", pu="p", secret="s")
    with pytest.raises(live.LiveError) as e:
        await live.submit(h, "NVDA", [("NVDA261224P00180000", "SELL_TO_OPEN")], 0.4, False, send_id="x")
    assert e.value.uncertain is False


async def test_one_live_spread_per_name_even_when_the_view_changes(env):
    account(env)
    paper(env, variant="base", structure="sell_bull_put")
    await tick(env)
    env["bias"] = [{"user_id": "u1", "session_date": SESSION, "enabled": True, "bias": "bullish"}]
    paper(env, variant="bias", structure="sell_bear_call")
    await tick(env)
    assert len(env["orders"]) == 1


async def test_nothing_is_sent_on_a_market_holiday(env):
    t, o = await _opened(env)
    env["close"] = (0, 0)
    t.update(status="closed", exit_debit=0.20)
    sent = len(env["broker"].sent)
    assert await tick(env, 11, 0) == 0
    assert await live.advance(Provider(), SESSION, _at(11, 0)) is None
    assert len(env["broker"].sent) == sent


async def test_the_test_waits_for_the_market_data_provider(env, monkeypatch):
    from fastapi import HTTPException
    from app.routes import simmer as r
    monkeypatch.setattr(r.simmer_state, "provider", None)
    with pytest.raises(HTTPException) as e:
        await r.test_live(request=None, user={"id": "u1"})
    assert e.value.status_code == 503


async def test_an_entry_on_a_contract_the_account_already_holds_is_skipped(env):
    account(env)
    paper(env)
    env["positions"] = {"NVDA261224P00180000"}                # e.g. Reflex holds the short leg
    await tick(env)
    o = env["orders"][0]
    assert o["status"] == "failed" and "already holds" in o["error"] and env["broker"].sent == []


async def test_unreadable_positions_mean_no_entry(env):
    account(env)
    paper(env)
    env["positions"] = "error"
    await tick(env)
    assert env["orders"][0]["status"] == "failed" and env["broker"].sent == []


# ---- fourth review -----------------------------------------------------------------------------
async def test_nothing_is_sent_after_the_close(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20)
    sent = len(env["broker"].sent)
    await tick(env, 16, 1)
    assert len(env["broker"].sent) == sent and o["status"] == "open"


async def test_an_exit_gone_from_the_list_next_session_is_decided_by_the_account(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20)
    await tick(env, 11, 0)
    o["close_sent_at"] = "2026-12-01T20:58:00+00:00"           # an earlier session
    env["broker"].states.pop(o["close_order_id"], None)
    env["broker"].states[o["close_order_id"]] = None
    env["positions"] = set()                                   # short leg no longer held → it filled
    await tick(env, 11, 1)
    assert o["status"] == "closed" and o["pnl"] is None and env["emails"]


async def test_an_exit_gone_from_the_list_with_the_leg_still_held_is_sent_again(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20)
    await tick(env, 11, 0)
    first = o["close_order_id"]
    o["close_sent_at"] = "2026-12-01T20:58:00+00:00"
    env["broker"].states[first] = None
    env["positions"] = {live._short_leg(o)}
    await tick(env, 11, 1)
    await tick(env, 11, 1)
    assert o["status"] == "closing" and o["close_order_id"] not in (None, first) and o["close_steps"] == 1


async def test_a_flipped_trade_goes_live_once_the_old_spread_closes(env):
    t, o = await _opened(env)                                  # NVDA bull put live
    t.update(status="closed", exit_debit=0.20)
    flip = paper(env, structure="sell_bear_call", short_strike=190, long_strike=191)
    await tick(env, 11, 0)                                     # exit sent; the flip waits (busy)
    assert len(env["orders"]) == 1
    flip["entry_at"] = _iso(live.MIRROR_WINDOW_SEC + 120)     # the exit took longer than the window
    env["broker"].states[o["close_order_id"]] = {"status": "filled", "fill": 0.20}
    await tick(env, 11, 6)
    assert o["status"] == "closed"
    await tick(env, 11, 6)
    assert len(env["orders"]) == 2 and env["orders"][1]["structure"] == "sell_bear_call"


async def test_manual_bias_with_nothing_picked_mirrors_the_base_view(env):
    account(env)
    env["bias"] = [{"user_id": "u1", "session_date": SESSION, "enabled": True}]   # nothing picked
    paper(env, variant="base")
    await tick(env)
    assert len(env["orders"]) == 1


async def test_snaptrade_accounts_are_listed_per_connection(monkeypatch):
    calls = []

    async def call(what, method, **kw):
        calls.append(method)
        if method == "connections.list_brokerage_authorizations":
            return [{"id": "c1", "type": "trade", "disabled": False, "brokerage": {"display_name": "E*Trade"}}]
        if method == "connections.list_connection_accounts":
            assert kw["connection_id"] == "c1"
            return {"results": [{"id": "a1", "display_name": "Brokerage", "kind": "investment",
                                 "masked_account_number": "****1234"},
                                {"id": "a2", "display_name": "Savings", "kind": "deposit"}]}
        raise AssertionError(f"retired call used: {method}")
    monkeypatch.setattr(snap, "_call", call)
    got = await snap.accounts("p", "s")
    assert [(a["id"], a["broker"], a["trade"], a["disabled"]) for a in got] == [("a1", "E*Trade", True, False)]
    assert "account_information.list_user_accounts" not in calls


def test_the_master_switch_is_off_unless_the_config_says_on():
    from app.config import Settings
    assert Settings.model_fields["simmer_live_orders"].default is False


async def test_manual_tests_are_rate_limited(monkeypatch):
    live._last_test.clear()
    assert live.test_cooldown("u9") == 0
    assert 0 < live.test_cooldown("u9") <= live.TEST_COOLDOWN_SEC
    assert live.test_cooldown("u8") == 0                       # per user


async def test_the_snaptrade_account_list_is_cached_briefly(monkeypatch):
    calls = []

    async def raw(pu, secret):
        calls.append(pu)
        return [{"id": "a1"}]
    monkeypatch.setattr(snap, "_accounts", raw)
    snap._accounts_cache.clear()
    await snap.accounts("p", "s")
    await snap.accounts("p", "s")
    assert calls == ["p"]
    await snap.accounts("p", "s", fresh=True)
    snap.forget_accounts("p")
    await snap.accounts("p", "s")
    assert calls == ["p", "p", "p"]


async def test_a_process_without_the_lease_sends_nothing(env):
    account(env)
    paper(env)
    env["no_lease"] = True
    await tick(env)
    assert [x for x in env["broker"].sent if not x["preview"]] == []
    o = env["orders"][0]
    assert not o.get("send_id") and not o.get("open_order_id")       # nothing in flight
    o["created_at"] = _iso(live.ENTRY_WAIT_SEC + 5)
    env["no_lease"] = False
    await tick(env)
    assert o["status"] == "failed" and o["error"] == "entry never sent"   # skipped, never sent late


async def test_an_exit_waits_for_the_lease(env):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20)
    env["no_lease"] = True
    sent = len(env["broker"].sent)
    await tick(env, 11, 0)
    assert len(env["broker"].sent) == sent and o["status"] == "open"
    env["no_lease"] = False
    await tick(env, 11, 0)
    assert o["status"] == "closing" and o["close_order_id"]


async def test_a_lease_lost_during_the_save_sends_nothing(env, monkeypatch):
    t, o = await _opened(env)
    t.update(status="closed", exit_debit=0.20)
    real = live._update

    async def update(row, values):                 # the lease is lost while the send id is saved
        ok = await real(row, values)
        if values.get("send_id"):
            env["no_lease"] = True
        return ok
    monkeypatch.setattr(live, "_update", update)
    sent = len(env["broker"].sent)
    await tick(env, 11, 0)
    assert len(env["broker"].sent) == sent and o["send_id"]            # saved, not sent
    monkeypatch.setattr(live, "_update", real)
    env["no_lease"] = False
    o["send_at"] = _iso(live.CLOSE_STEP_SEC + 1)
    await tick(env, 11, 1)                                             # next holder: absent → cleared
    await tick(env, 11, 1)                                             # … and sent once
    assert o["close_order_id"] and len(env["broker"].sent) == sent + 1


async def test_a_tradier_test_is_priced_from_the_accounts_own_connection(env, monkeypatch):
    """The sweep provider (Yahoo in production) returning nothing must not fail a
    Tradier account's test: its strikes come from the account's own Tradier client."""
    class Empty(Provider):
        async def chain(self, symbol, exp):
            return []
    seen = []

    def as_provider(client):
        seen.append(client)
        return Provider()
    monkeypatch.setattr("app.simmer_data_provider.as_provider", as_provider)
    h = live.Handle("tradier", "Tradier ····9610", tradier=object(), account="6YA09610")
    t = await live._test_spread_for(h, Empty())
    assert seen == [h.tradier] and t["short_strike"] > t["long_strike"]


async def test_the_sweep_provider_is_only_the_fallback(env, monkeypatch):
    class Broken(Provider):
        async def chain(self, symbol, exp):
            raise RuntimeError("tradier down")
    monkeypatch.setattr("app.simmer_data_provider.as_provider", lambda c: Broken())
    h = live.Handle("tradier", "T", tradier=object(), account="A")
    t = await live._test_spread_for(h, Provider())
    assert t["symbol"] == "SPY"


# ---- one account: origins, RQ-only, debit (spec §10.6) ----------------------------------------
async def test_the_rq_debit_twin_never_goes_live(env):
    account(env)
    paper(env, structure="buy_bull_call", kind="debit")
    c = paper(env, sym="AMD")
    await tick(env)
    assert [o["paper_trade_id"] for o in env["orders"]] == [c["id"]]


async def test_rq_only_is_the_default_and_skips_other_origins(env):
    account(env)                                    # rq_only not set → on
    paper(env, origin="watchlist", structure="buy_call", kind="debit", short_strike=None)
    paper(env, origin="watchlist", sym="AMD")
    await tick(env)
    assert env["orders"] == []


async def test_rq_only_off_copies_every_origin_credit_and_debit(env):
    account(env)
    env["accounts"][0]["rq_only"] = False
    m = paper(env, origin="watchlist", structure="buy_call", kind="debit", short_strike=None, long_strike=181.0,
              credit=1.20)
    w = paper(env, origin="watchlist", sym="AMD")
    await tick(env)
    assert sorted(o["paper_trade_id"] for o in env["orders"]) == sorted([m["id"], w["id"]])
    sent = {s["symbol"]: s for s in env["broker"].sent}
    assert sent["NVDA"]["legs"] == [("NVDA261224C00181000", "BUY_TO_OPEN")]
    assert sent["NVDA"]["limit"] == 1.21 and sent["NVDA"]["kind"] == "debit"   # bids 1¢ over paper
    assert {o["origin"] for o in env["orders"]} == {"watchlist"}


# ---- what is copied is a LIST (spec §18.35 b): rq and watchlist, nothing else ----------------
_NVDA_CALL = dict(structure="buy_call", kind="debit", short_strike=None, long_strike=181.0, credit=1.20)


def test_copies_is_a_list_of_origins_and_what_was_copied_before_is_unchanged():
    on, off, unset = {"rq_only": True}, {"rq_only": False}, {"target": "tradier"}   # unset = on
    credit = {"structure": "sell_bull_put", "kind": "credit"}
    debit = {"structure": "buy_call", "kind": "debit"}
    # rq: the credit spread only, whatever "RQ tickers only" says — as before
    for sel in (on, off, unset):
        assert live._copies({**credit, "origin": "rq"}, sel) is True
        assert live._copies({**debit, "origin": "rq"}, sel) is False
        assert live._copies({"structure": "sell_bear_call", "origin": "rq"}, sel) is True    # kind from the structure
    # watchlist: credit or debit, only with "RQ tickers only" switched off — as before
    for row in (credit, debit):
        assert live._copies({**row, "origin": "watchlist"}, off) is True
        assert live._copies({**row, "origin": "watchlist"}, on) is False
        assert live._copies({**row, "origin": "watchlist"}, unset) is False
    # every other origin: never — the paper-only one, one added later, a wrong spelling, none
    for origin in ("move", "pending", "RQ", "Watchlist", " rq", "", None, 0, True):
        for row in (credit, debit):
            for sel in (on, off, unset):
                assert live._copies({**row, "origin": origin}, sel) is False, (origin, row, sel)
    for row in (credit, debit):                                  # the key missing altogether
        for sel in (on, off, unset):
            assert live._copies(dict(row), sel) is False
    # no live setup: nothing, as before
    for origin in ("rq", "watchlist", "move"):
        assert live._copies({**credit, "origin": origin}, None) is False
        assert live._copies({**credit, "origin": origin}, {}) is False


async def test_a_confirmed_move_paper_trade_is_never_sent_to_the_broker(env):
    """Paper only (owner, 2026-12-29): with live orders on, the account tested and "RQ
    tickers only" OFF — the setup that copies every news trade — a `move` row places
    no order, credit or debit; the news trade beside it still goes."""
    account(env)
    env["accounts"][0]["rq_only"] = False
    paper(env, origin="move", **_NVDA_CALL)
    paper(env, origin="move", sym="AMD")                         # a credit spread, origin move
    paper(env, origin="move", sym="TSLA", structure="buy_bull_call", kind="debit",
          short_strike=182.0, long_strike=181.0, credit=0.50)
    await tick(env)
    assert env["orders"] == [] and env["broker"].sent == []
    w = paper(env, origin="watchlist", sym="MSFT", **_NVDA_CALL)
    await tick(env)
    assert [o["paper_trade_id"] for o in env["orders"]] == [w["id"]]
    assert {o["origin"] for o in env["orders"]} == {"watchlist"}
    await tick(env)
    await tick(env)
    assert [o["paper_trade_id"] for o in env["orders"]] == [w["id"]]   # still only that one


async def test_a_paper_row_with_an_unknown_or_missing_origin_places_no_order(env):
    account(env)
    env["accounts"][0]["rq_only"] = False
    paper(env, origin="something_new")
    t = paper(env, sym="AMD")
    del t["origin"]                                              # cannot happen in the table
    paper(env, sym="TSLA", origin=None)
    await tick(env)
    assert env["orders"] == [] and env["broker"].sent == []


async def test_one_live_position_per_name_across_origins(env):
    account(env)
    env["accounts"][0]["rq_only"] = False
    paper(env)
    paper(env, origin="watchlist", structure="buy_put", kind="debit", short_strike=None)
    await tick(env)
    assert len(env["orders"]) == 1


async def test_a_debit_vertical_opens_long_leg_first_and_sells_at_the_live_mid(env):
    account(env)
    env["accounts"][0]["rq_only"] = False
    t = paper(env, origin="watchlist", structure="buy_bull_call", kind="debit", short_strike=182.0,
              long_strike=181.0, credit=0.50)
    await tick(env)
    sent = env["broker"].sent[0]
    assert sent["legs"] == [("NVDA261224C00181000", "BUY_TO_OPEN"), ("NVDA261224C00182000", "SELL_TO_OPEN")]
    assert sent["limit"] == 0.51
    env["broker"].states["o1"] = {"status": "filled", "fill": 0.51}
    await tick(env)
    o = env["orders"][0]
    t.update(status="closed", exit_debit=0.80, exit_reason="target")
    Provider.mid = 0.80
    await tick(env, 11, 0)
    x = env["broker"].sent[-1]
    assert x["legs"] == [("NVDA261224C00181000", "SELL_TO_CLOSE"), ("NVDA261224C00182000", "BUY_TO_CLOSE")]
    assert x["limit"] == 0.80
    assert [await _reprice(env, o, m) for m in (0.74, 0.77)] == [0.74, 0.77]
    env["broker"].states["o9"] = {"status": "filled", "fill": 0.70}
    o["close_order_id"] = "o9"
    await tick(env, 11, 6)
    assert o["status"] == "closed" and o["pnl"] == 19.0                # (0.70 − 0.51) × 100


def test_order_legs_and_prices_for_every_structure():
    t = {"symbol": "SPY", "expiration": "2026-12-24", "short_strike": None, "long_strike": 600.0,
         "structure": "buy_put", "kind": "debit"}
    assert live.spread_legs(t, False) == [("SPY261224P00600000", "BUY_TO_OPEN")]
    assert live.spread_legs(t, True) == [("SPY261224P00600000", "SELL_TO_CLOSE")]
    assert live.pays("debit", False) and not live.pays("debit", True)
    assert live.pays("credit", True) and not live.pays("credit", False)
    assert live.exit_limit(t, 0.004) == 0.01                         # never under a cent
    h = live.Handle("tradier", "T", account="A")
    p = live._tradier_payload(h, "SPY", live.spread_legs(t, False), 1.25, True, False, "simabc")
    assert p["class"] == "option" and p["side"] == "buy_to_open" and p["price"] == "1.25"
    assert p["option_symbol"] == "SPY261224P00600000" and p["tag"] == "simabc"


async def test_waiting_behind_another_origins_position_never_restarts_the_clock(env):
    account(env)
    env["accounts"][0]["rq_only"] = False
    paper(env)                                                # RQ spread: goes live
    m = paper(env, origin="watchlist", structure="buy_call", kind="debit", short_strike=None, long_strike=181.0,
              age=live.MIRROR_WINDOW_SEC + 60)                # booked while the RQ one held the name
    await tick(env)
    o = env["orders"][0]
    o.update(status="closed", closed_at=_iso(5), origin="rq")
    await tick(env)
    assert [x["paper_trade_id"] for x in env["orders"]] != [o["paper_trade_id"], m["id"]]
    assert len(env["orders"]) == 1                            # stale: not chased


async def test_snaptrade_finds_a_single_option_by_a_plain_buy(monkeypatch):
    rec = {"brokerage_order_id": "B1", "status": "OPEN", "action": "BUY", "time_placed": _iso(1),
           "option_symbol": {"ticker": "NVDA  261224C00181000"}}

    async def call(what, fn, **kw):
        return [rec]
    monkeypatch.setattr(snap, "_call", call)
    got = await snap.find_by_legs("pu", "sec", "acc", [("NVDA261224C00181000", "BUY_TO_OPEN")],
                                  live._now() - __import__("datetime").timedelta(minutes=5))
    assert got == "B1"


async def test_the_trade_pass_reads_the_clock_for_each_pass(monkeypatch):
    """A slow tick must not trade on the time it started (the 15:30 / 15:55 cut-offs)."""
    from app import simmer_watcher as w
    times = iter([_at(15, 29), _at(15, 30)])
    seen = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(times)

    async def paper_run(provider, day, now_et, open_):
        seen.append(("paper", now_et))
        raise RuntimeError("paper failed")                  # never stops the live pass

    async def live_run(provider, day, now_et, open_):
        seen.append(("live", now_et))
    monkeypatch.setattr(w, "datetime", Clock)
    monkeypatch.setattr(w.simmer_paper, "run", paper_run)
    monkeypatch.setattr(w.simmer_live, "run", live_run)
    await w._trade_pass(None, SESSION, ET, True)
    assert seen == [("paper", _at(15, 29)), ("live", _at(15, 30))]
