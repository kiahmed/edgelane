"""In-memory stand-in for the shared Simmer paper account (`app.simmer_paper`'s
open_trade / close_trade), with the same rules that matter to Path A: one open
row per (user, symbol, kind, variant, origin), paper off → None, prices to the
cent, P&L computed on close, PaperRefused (a ValueError) on bad input."""
from __future__ import annotations

from typing import Optional

STRUCTURES = ("sell_bull_put", "sell_bear_call", "buy_bull_call", "buy_bear_put",
              "buy_call", "buy_put")
REASONS = ("exit", "flip", "close", "stop", "target", "expired")


class Refused(ValueError):
    pass


class FakeBook:
    def __init__(self, paper_off=(), fail_open=(), fail_close=False):
        self.rows: dict[str, dict] = {}
        self.paper_off = set(paper_off)
        self.fail_open = set(fail_open)
        self.fail_close = fail_close
        self.opens: list[dict] = []
        self.closes: list[dict] = []
        self._n = 0

    async def open_trade(self, user_id, symbol, *, origin, structure, expiration, entry_price,
                         short_strike=None, long_strike=None, spot=None, confidence=None,
                         session_date=None, variant="base") -> Optional[dict]:
        self.opens.append(dict(user_id=user_id, symbol=symbol, origin=origin,
                               structure=structure, expiration=expiration,
                               entry_price=entry_price, short_strike=short_strike,
                               long_strike=long_strike, spot=spot, confidence=confidence,
                               session_date=session_date, variant=variant))
        if origin != "watchlist" or structure not in STRUCTURES or not entry_price > 0:
            raise Refused(f"bad input {origin} {structure} {entry_price}")
        if structure in ("buy_call", "buy_put") and short_strike is not None:
            raise Refused("single takes long_strike only")
        if structure == "buy_bull_call" and not long_strike < short_strike:
            raise Refused("strikes in the wrong order")
        if structure == "buy_bear_put" and not long_strike > short_strike:
            raise Refused("strikes in the wrong order")
        if user_id in self.fail_open:
            raise RuntimeError("write failed")
        if user_id in self.paper_off:
            return None
        kind = "debit" if structure.startswith("buy_") else "credit"
        if any(r["status"] == "open" and (r["user_id"], r["symbol"], r["kind"], r["variant"],
                                          r["origin"]) == (user_id, symbol, kind, variant, origin)
               for r in self.rows.values()):
            return None
        self._n += 1
        rid = f"s{self._n}"
        self.rows[rid] = {"id": rid, "user_id": user_id, "symbol": symbol, "origin": origin,
                          "structure": structure, "kind": kind, "variant": variant,
                          "expiration": expiration, "short_strike": short_strike,
                          "long_strike": long_strike, "qty": 1,
                          "entry_credit": round(float(entry_price), 2), "status": "open"}
        return dict(self.rows[rid])

    async def close_trade(self, trade_id, exit_price, *, reason="exit", spot=None) -> bool:
        self.closes.append(dict(trade_id=trade_id, exit_price=exit_price, reason=reason))
        if reason not in REASONS or exit_price < 0:
            raise Refused(f"bad close {reason} {exit_price}")
        if self.fail_close:
            return False
        r = self.rows.get(trade_id)
        if not r or r["status"] != "open":
            return False
        price = round(float(exit_price), 2)
        per = (price - r["entry_credit"]) if r["kind"] == "debit" else (r["entry_credit"] - price)
        r.update(status="closed", exit_debit=price, exit_reason=reason,
                 pnl=round(per * 100 * r["qty"], 2))
        return True


def users(*ids):
    async def users_for(ticker):
        return list(ids)
    return users_for
