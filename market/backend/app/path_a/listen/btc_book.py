"""Bitcoin's test trades (spec FL-3, part 2): is a signal worth anything?

Every BUY / SELL is booked as if $1,000 of Bitcoin had been bought or sold short at the
live price, and closed by plain rules: the stop, the end of its time, or the opposite
signal. What a real trade would cost is taken off. No order is sent anywhere.

One row per trade in ``pa_paper_trades``, account ``listen_trial_btc``; one trade at a time. An
open trade survives a restart. While the open trades cannot be read, none is opened.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from app.path_a.listen.models import BTC
from app.path_a.listen.settings import BtcSettings
from app.path_a.prompts import to_et

log = logging.getLogger("edgelane.path_a.listen.btc_book")

#: ``listen_trial_…`` is a test ledger, which the clean-up of old rows keeps (0066).
ACCOUNT = "listen_trial_btc"
STAKE = 1000.0
#: Fewer closed trades than this say nothing yet.
ENOUGH = 30
GAP = timedelta(minutes=10)


#: How often what an open trade has seen is saved.
NOTE_EVERY = timedelta(minutes=4)


def _dt(v: Any) -> datetime:
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


class BtcBook:
    def __init__(self, store: Any, settings: Callable[[], BtcSettings]):
        self._store, self._s = store, settings
        self.open: Optional[dict] = None
        self.loaded = False
        self.closed: list[float] = []            # net % of every closed trade
        self.fault: Optional[str] = None
        self._dirty: dict[str, dict] = {}
        self.seen_at: Optional[datetime] = None  # when an open trade's price was last seen

    def restart(self) -> None:
        """A new start: another engine may have traded meanwhile, so the trades are read
        again once everything of this run is saved."""
        if not self._dirty:
            self.loaded, self.open, self.seen_at = False, None, None

    async def load(self) -> bool:
        if self.loaded:
            return True
        rows = await self._store.open_paper_trades(ACCOUNT)
        done = await self._store.paper_trades_of(ACCOUNT) if rows is not None else None
        if self.loaded:
            return True                            # read by another call meanwhile: newer
        if rows is None or done is None:
            self.fault = "The test trades could not be read: none is booked until they are."
            return False
        self.open = dict(rows[-1]) if rows else None
        self.closed = [float(r["realised_pct"]) for r in done
                       if r.get("status") == "closed" and r.get("realised_pct") is not None]
        seen = ((self.open or {}).get("detail") or {}).get("seen_at")
        self.seen_at = _dt(seen) if seen else None
        self.loaded, self.fault = True, None
        return True

    def signal(self, side: str, price: float, now: datetime, why: str, item_id: str,
               case: Optional[dict] = None) -> Optional[dict]:
        """A BUY / SELL was given. → the trade opened, None when there is none."""
        if not self.loaded:
            return None
        want = "spot_long" if side == "buy" else "spot_short"
        if self.open is not None:
            if self.open["play_type"] == want:
                return None                      # already in it
            self._close(price, now, "opposite signal")
        t = {"trade_id": f"btc-{uuid.uuid4().hex}", "account_key": ACCOUNT, "ticker": BTC,
             "status": "open", "play_type": want, "contracts": 1, "entry_premium": price,
             "entry_mid": price, "opened_at": now.isoformat(), "shadow": True,
             "trading_day": to_et(now).date().isoformat(),
             "detail": {"stake": STAKE, "why": why[:300], "item_id": item_id, "case": case or {},
                        "seen_at": now.isoformat(), "best_pct": 0.0,
                        "worst_pct": 0.0}}
        self.open = self._dirty[t["trade_id"]] = t
        self.seen_at = now
        return t

    def _pct(self, price: float) -> float:
        e = float(self.open["entry_premium"])
        return (price / e - 1) * 100 * (1 if self.open["play_type"] == "spot_long" else -1)

    def _close(self, price: float, now: datetime, why: str) -> dict:
        t = dict(self.open)
        net = round(self._pct(price) - self._s().trade_cost_pct, 3)
        t.update(status="closed", closed_at=now.isoformat(), exit_reason=why,
                 realised_pct=net, realised_usd=round(STAKE * net / 100, 2),
                 detail={**(t.get("detail") or {}), "exit": price})
        self.closed.append(net)
        self.open = None
        self._dirty[t["trade_id"]] = t
        return t

    def tick(self, price: Optional[float], now: datetime) -> Optional[dict]:
        """Ask the exits. → the trade just closed."""
        if not self.loaded or self.open is None or price is None:
            return None
        s, p = self._s(), self._pct(price)
        at = _dt(self.open["opened_at"])
        d = self.open.setdefault("detail", {}) or {}
        d["best_pct"] = round(max(float(d.get("best_pct") or 0), p), 3)
        d["worst_pct"] = round(min(float(d.get("worst_pct") or 0), p), 3)
        self.open["detail"] = d
        if now - (self.seen_at or at) > GAP:
            d["unwatched"] = True                # its stop may have been passed unseen
        self.seen_at = now
        if now - _dt(d.get("seen_at") or at.isoformat()) >= NOTE_EVERY:
            d["seen_at"] = now.isoformat()
            self._dirty[self.open["trade_id"]] = self.open
        if p <= -s.stop_pct:
            return self._close(price, now, "stop")
        if now - at >= timedelta(hours=s.hold_h):
            return self._close(price, now, "time")
        return None

    async def save(self) -> None:
        for k in list(self._dirty):
            t = self._dirty.pop(k, None)           # as it is now; marked again meanwhile: saved again
            if t is None:
                continue
            ok = False
            try:
                ok = bool(await self._store.upsert_paper_trade({**t, "detail": dict(t.get("detail") or {})}))
            finally:
                if not ok:
                    self._dirty.setdefault(k, t)
            if ok:
                self.fault = None
            else:
                self.fault = "A test trade could not be saved; it is tried again."
                return

    def public(self, price: Optional[float]) -> dict:
        n = len(self.closed)
        return {"read": self.loaded, "n": n, "wins": sum(x > 0 for x in self.closed), "enough": ENOUGH,
                "avg_pct": round(sum(self.closed) / n, 2) if n else None, "fault": self.fault,
                "open": None if self.open is None else {
                    "side": "buy" if self.open["play_type"] == "spot_long" else "sell",
                    "entry": float(self.open["entry_premium"]), "at": str(self.open["opened_at"]),
                    "now_pct": round(self._pct(price), 2) if price else None}}
