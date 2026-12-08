"""Bracket (OTOCO) handling in tp. Run: python3 tools/test_tp_brackets.py"""
from urllib.parse import parse_qs

from tradier_positions import (build_modify_order_body, compute_intraday_realized,
                               flatten_brackets)


def _child(oid, side, typ, status, fill=0.0, **kw):
    return {"id": oid, "class": "option", "symbol": "XLE", "option_symbol": "XLE261209C00063000",
            "side": side, "type": typ, "status": status, "quantity": 1.0, "duration": "day",
            "avg_fill_price": fill, "transaction_date": "2026-12-08T15:00:00Z", **kw}


ORDERS = flatten_brackets([{"id": 1, "class": "otoco", "status": "filled", "leg": [
    _child(2, "buy_to_open", "limit", "filled", 0.25),
    _child(3, "sell_to_close", "limit", "filled", 0.23),
    _child(4, "sell_to_close", "stop_limit", "canceled", price=0.14, stop_price=0.17),
]}])
STOP = ORDERS[2]


def body(**kw):
    a = {"new_limit": None, "new_qty": None, "market_flag": False, **kw}
    return {k: v[0] for k, v in parse_qs(build_modify_order_body(STOP, **a)).items()}


def refused(**kw):
    try:
        body(**kw)
    except ValueError:
        return True
    return False


rows = compute_intraday_realized(ORDERS, "2026-12-08", "2026-12-08")
assert len(rows) == 1 and round(rows[0]["gain_loss"], 2) == -2.0, rows
assert body(new_limit=0.15) == {"price": "0.15", "stop": "0.17", "duration": "day"}
assert body(new_stop=0.19) == {"price": "0.14", "stop": "0.19", "duration": "day"}
assert refused(new_limit=0.20)   # sell limit above its trigger
assert refused(new_qty=2)
print("ok")

# the CLI flag itself (a crash here once slipped past the body tests)
from tradier_positions import parse_args
assert parse_args(["-O", "1", "--stop", "0.4", "-L", "0.35"])["stop"] == 0.4
print("ok cli")

# fees: per-root rates on every fill of the day
from tradier_positions import estimate_fees
_fills = [{**ORDERS[0], "exec_quantity": 1}, {**ORDERS[1], "exec_quantity": 1}]
assert round(estimate_fees(_fills, "2026-12-08", {("XLE", "buy"): 0.5}), 2) == 0.62
print("ok fees")

# days /gainloss hasn't settled are rebuilt from history
from tradier_positions import realized_from_events


def _ev(day, sym, qty, amount, kind="trade"):
    return {"type": kind, "date": day, "amount": amount, kind: {"symbol": sym, "quantity": qty}}


_rows, _open = realized_from_events([
    _ev("2026-12-04", "A", 2, -200.0),                       # carried long
    _ev("2026-12-07", "A", -1, 150.0), _ev("2026-12-07", "B", -1, 90.0),
    _ev("2026-12-07", "B", 1, -40.0), _ev("2026-12-07", "A", -1, 0, "option"),
])
assert sum(r["gain_loss"] for r in _rows) == 50 - 100 + 50 and not _open, (_rows, _open)
print("ok history")

# a stop already through the market would fire immediately
from tradier_positions import stop_through_market
_q = {"bid": 8.0, "ask": 8.1}
assert stop_through_market({"side": "sell_to_close"}, 8.0, _q)
assert not stop_through_market({"side": "sell_to_close"}, 5.0, _q)
assert stop_through_market({"side": "buy_to_close"}, 8.1, _q)
assert not stop_through_market({"side": "buy_to_close"}, 9.0, _q)
assert stop_through_market({"side": "sell_to_close"}, 5.0, {})
assert parse_args(["-O", "1", "--stop", "1", "--force"])["force"]
print("ok stop vs market")
